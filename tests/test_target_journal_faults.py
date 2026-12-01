import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.target_registry import TargetRegistry
from tests.test_segment_store import intent


class TargetJournalBackpressureTest(unittest.TestCase):
    def test_bounded_fact_queue_retries_retained_fact_after_congestion(self):
        with tempfile.TemporaryDirectory() as folder:
            store=SQLiteSegmentStore(Path(folder)/'segments.sqlite3')
            registry=TargetRegistry(SimpleNamespace(),write_queue_size=1,clock_ns=lambda:0)
            entered=threading.Event(); release=threading.Event()
            try:
                refs=[]
                for index in range(3):
                    record=intent('s'+str(index)); store.record_intent(record).result(2)
                    op=SimpleNamespace(_port=SimpleNamespace(native=object()))
                    refs.append(registry.register(record,op,('arm',),store,'control'))
                def hold(conn): entered.set(); release.wait(2)
                held=store._submit(hold)
                self.assertTrue(entered.wait(1))
                for key,source in refs: registry.finish(key,source,'unknown','connection lost',entered=True)
                release.set(); held.result(2)
                registry.drain(timeout=3)
                for index in range(3):
                    saved=store.get_segment(parent_command_id='parent',segment_id='s'+str(index)).result(2)
                    self.assertEqual(saved.outcome,'unknown')
            finally:
                release.set(); registry.close(); store.close()


if __name__=='__main__': unittest.main()
