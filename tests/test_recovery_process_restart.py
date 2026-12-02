import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ColdRecoveryProcessTest(unittest.TestCase):
    def test_two_cold_recovery_processes_keep_original_unknown_and_held_resources(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            crash=subprocess.run([sys.executable,'-E','-B','-X','utf8','-m','tests.segment_crash_helper',
                                   str(root),'possible_send_no_ack'],capture_output=True,timeout=15)
            self.assertEqual(crash.returncode,71,crash.stderr.decode('utf-8'))
            original=json.loads((root/'native_trace.json').read_text())
            reports=[]
            for index in range(2):
                report=root/f'recovery-{index}.json'
                child=subprocess.run([sys.executable,'-E','-B','-X','utf8','-m','tests.segment_recovery_helper',
                                      str(root),str(report)],capture_output=True,timeout=15)
                self.assertEqual(child.returncode,72,child.stderr.decode('utf-8'))
                state=json.loads(report.read_text())
                self.assertFalse(state['complete'])
                self.assertTrue(state['requires_reconciliation'])
                self.assertTrue(state['store_blocked'])
                self.assertFalse(state['gate'])
                self.assertEqual(state['active_mode'],'normal')
                self.assertEqual(state['parent_status'],'unknown')
                self.assertEqual(state['held'],['arm_resource'])
                self.assertEqual(state['goal_id'],original['goal_id'])
                self.assertEqual(state['snapshot_id'],state['parent_snapshot_ref'])
                self.assertEqual(state['snapshot_reason'],'restart_recovery')
                self.assertEqual(state['snapshot_event_seq'],state['parent_event_seq'])
                reports.append(state)
            self.assertEqual(reports[0]['parent_event_seq'],reports[1]['parent_event_seq'])
            self.assertEqual(reports[0]['snapshot_id'],reports[1]['snapshot_id'])
            self.assertEqual(json.loads((root/'native_trace.json').read_text())['count'],1)
