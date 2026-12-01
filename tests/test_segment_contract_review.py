"""Codex counterexamples; execute with the frozen checkpoint on sys.path."""
import sys
import unittest
from concurrent.futures import Future
from pathlib import Path


from tests import test_segment_contract_v2 as fixtures
from astrbot_ex.core.environments import command_contract as cc


class PartialReview(unittest.TestCase):
    def test_existing_positional_send_guard_keeps_its_position(self):
        guard = object()
        seams = cc.CommandContractSeams('session', None, None, lambda: 1, guard)
        self.assertIs(seams.send_guard, guard)

    def test_future_result_is_checked_before_reading_outcome(self):
        class InvalidResultStore:
            def record_intent(self, record):
                future = Future()
                future.set_result(None)
                return future
        case = fixtures.ContractV2Case()
        case.setUp()
        seams = fixtures.make_seams(verifier=case.verifier,
                                    segment_store=InvalidResultStore(),
                                    clock_ns=lambda: fixtures.NOW)
        with self.assertRaises(cc.CommandContractError) as caught:
            case.validated(seams=seams)
        self.assertEqual(caught.exception.code, 'segment_store_invalid_decision')

    def test_wait_timeout_must_be_finite(self):
        for timeout in (float('nan'), float('inf')):
            with self.subTest(timeout=timeout):
                case = fixtures.ContractV2Case()
                case.setUp()
                seams = fixtures.make_seams(verifier=case.verifier,
                                            segment_store=case.store,
                                            clock_ns=lambda: fixtures.NOW,
                                            timeout=timeout)
                with self.assertRaises(cc.CommandContractError) as caught:
                    case.validated(seams=seams)
                self.assertEqual(caught.exception.code, 'invalid_contract_seams')


if __name__ == '__main__':
    unittest.main(verbosity=2)
