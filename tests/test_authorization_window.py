"""Composition tokens inherit existing leases without silently clipping at 5s."""
import time
import threading
from unittest.mock import patch
from astrbot_ex.core.environments.command_contract import CommandContractError
from tests.test_b02_controlled_compose import ControlledCompositionFixture


class AuthorizationWindowTests(ControlledCompositionFixture):
    def pending_issue(self):
        entered, release, requested, done=(threading.Event() for _ in range(4))
        result=[]
        def pause(conn):
            entered.set()
            if not release.wait(5):raise RuntimeError('writer not released')
        self.ledger._submit(pause)
        self.assertTrue(entered.wait(2))
        original=self.ledger.get
        def get(command_id):
            future=original(command_id)
            requested.set()
            return future
        def issue():
            try:
                with patch.object(self.ledger,'get',side_effect=get):
                    result.append(self.issue())
            except Exception as exc:result.append(exc)
            finally:done.set()
        worker=threading.Thread(target=issue,daemon=True)
        def cleanup():
            release.set();worker.join(5)
            self.assertFalse(worker.is_alive())
        self.addCleanup(cleanup)
        worker.start()
        self.assertTrue(requested.wait(2))
        return release,done,result

    def test_slow_authority_read_can_finish_inside_original_parent_lease(self):
        self.start_parent(lease_ms=15000)
        self.clock.ns=time.monotonic_ns()
        release,done,result=self.pending_issue()
        self.assertFalse(done.wait(2.1),'a two-second observation cutoff retired a live parent')
        release.set()
        self.assertTrue(done.wait(2))
        self.assertFalse(isinstance(result[0],Exception),str(result[0]))
        with self.dispatcher._lock:
            parent=self.dispatcher._live['parent-1']
            self.assertEqual(result[0].expires_monotonic_ns,min(parent.deadline_ns,parent.context.expires_ns))
        self.assert_no_native_goal()

    def test_short_parent_bounds_a_blocked_authority_read(self):
        self.start_parent(lease_ms=500)
        self.clock.ns=time.monotonic_ns()
        release,done,result=self.pending_issue()
        self.assertTrue(done.wait(1.5),'authority read outlived the original short lease')
        self.assertIsInstance(result[0],CommandContractError)
        self.assertEqual(result[0].code,'authorization_parent_not_live')
        release.set()
        self.assert_no_native_goal()

    def test_revocation_during_authority_read_still_refuses_issuance(self):
        self.start_parent(lease_ms=15000)
        self.clock.ns=time.monotonic_ns()
        release,done,result=self.pending_issue()
        self.dispatcher.set_gate(False)
        release.set()
        self.assertTrue(done.wait(2))
        self.assertIsInstance(result[0],CommandContractError)
        self.assertEqual(result[0].code,'authorization_parent_not_live')
        self.assert_no_native_goal()

    def test_fifteen_second_parent_is_not_clipped_and_reissue_does_not_renew_it(self):
        self.start_parent(lease_ms=15000)
        self.clock.ns=time.monotonic_ns()
        first=self.issue()
        with self.dispatcher._lock:
            parent=self.dispatcher._live['parent-1']
            expected=min(parent.deadline_ns,parent.context.expires_ns)
        self.assertEqual(first.expires_monotonic_ns,expected)
        self.assertGreater(first.expires_monotonic_ns-self.clock(),5_000_000_000)
        self.clock.advance_ns(4_000_000_000)
        second=self.issue()
        self.assertEqual(second.expires_monotonic_ns,first.expires_monotonic_ns)
        self.assert_no_native_goal()

    def test_short_parent_remains_short_and_never_receives_extra_authority(self):
        self.start_parent(lease_ms=1000)
        self.clock.ns=time.monotonic_ns()
        authorization=self.issue()
        with self.dispatcher._lock:
            parent=self.dispatcher._live['parent-1']
            self.assertEqual(authorization.expires_monotonic_ns,
                             min(parent.deadline_ns,parent.context.expires_ns))
        self.assertLessEqual(authorization.expires_monotonic_ns-self.clock(),1_000_000_000)
        self.assert_no_native_goal()
