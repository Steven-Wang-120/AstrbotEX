import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from astrbot_ex.core.actions.ledger import ActionLedger
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.command_contract import derive_goal_id


class SegmentCrashWindowTest(unittest.TestCase):
    def test_four_actual_process_crashes_preserve_original_identity_without_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            for stage in ('before_commit','committed_not_sent','possible_send_no_ack','result_before_save'):
                with self.subTest(stage=stage):
                    root=Path(folder)/stage
                    child=subprocess.run([sys.executable,'-E','-B','-X','utf8','-m','tests.segment_crash_helper',
                                          str(root),stage],capture_output=True,timeout=15)
                    self.assertEqual(child.returncode,71,child.stderr.decode('utf-8'))
                    ledger=ActionLedger(root/'actions.sqlite3')
                    try:
                        parent=ledger.get('parent-1').result(2)
                        self.assertIsNotNone(parent)
                        self.assertEqual(parent.held_resources,('arm_resource',))
                        self.assertEqual(ledger.trusted_task_id('parent-1').result(2),'task-1')
                    finally: ledger.close()
                    for restart in range(2):
                        store=SQLiteSegmentStore(root/'execution/ros_action_goals.sqlite3')
                        try:
                            items=store.list_all().result(2).items
                            self.assertEqual(len(items),0 if stage=='before_commit' else 1)
                            if items:
                                record=items[0].record
                                self.assertEqual(record.goal_id,derive_goal_id('parent-1','seg-1'))
                                self.assertEqual(record.task_id,'task-1')
                                self.assertEqual(record.endpoint_topic,'/fixture_arm/move')
                                self.assertEqual(items[0].review_state,'pending')
                        finally: store.close()
                    trace=root/'native_trace.json'
                    if stage in ('possible_send_no_ack','result_before_save'):
                        native=json.loads(trace.read_text(encoding='utf-8'))
                        self.assertEqual(native['count'],1)
                        self.assertEqual(native['goal_id'],derive_goal_id('parent-1','seg-1'))
                        # Reopening/reviewing journals did not invoke another transport.
                        self.assertEqual(json.loads(trace.read_text())['count'],1)
                    else: self.assertFalse(trace.exists())


if __name__=='__main__': unittest.main()
