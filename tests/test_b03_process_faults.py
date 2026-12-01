import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ControlledProcessFaultTest(unittest.TestCase):
    def run_stage(self, root, stage):
        helper = 'tests.b03_simulation.process_fault_helper'
        child = subprocess.run([sys.executable, '-E', '-B', '-X', 'utf8', '-m', helper,
                                'seed', str(root), stage], capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 73, child.stderr.decode('utf-8'))
        original = json.loads((root / 'trace.json').read_text())
        self.assertEqual(original['sends'], 0 if stage == 'intent_committed' else 1)
        states = []
        for index in range(2):
            report = root / f'restart-{index}.json'
            child = subprocess.run([sys.executable, '-E', '-B', '-X', 'utf8', '-m', helper,
                                    'recover', str(root), str(report)], capture_output=True, timeout=15)
            self.assertEqual(child.returncode, 74, child.stderr.decode('utf-8'))
            state = json.loads(report.read_text())
            self.assertEqual(state['goal_id'], original['goal_id'])
            self.assertFalse(state['complete'])
            self.assertFalse(state['gate'])
            self.assertTrue(state['store_blocked'])
            self.assertTrue(state['requires_reconciliation'])
            self.assertEqual(state['parent_status'], 'unknown')
            self.assertEqual(state['held'], ['arm_resource'])
            self.assertNotEqual(state['outcome'], 'succeeded')
            self.assertTrue(state['queries'])
            self.assertEqual(set(state['queries']), {original['goal_id']})
            self.assertFalse(any('send_goal' in name for name in state['endpoints']))
            if stage in ('cancel_attempt_saved', 'normal_cancel_attempt_saved'):
                self.assertTrue(state['cancels'], 'durable cancel intent must survive process restart')
                self.assertTrue(all(req == dict(goal_id=original['goal_id'], stamp=[0, 0])
                                    for req in state['cancels']))
            states.append(state)
        self.assertEqual(states[0]['parent_event_seq'], states[1]['parent_event_seq'])
        self.assertEqual(json.loads((root / 'trace.json').read_text()), original)

    def test_four_motion_crash_windows_recover_original_without_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            for stage in ('intent_committed', 'send_uncertain', 'accepted_before_ack', 'result_before_commit'):
                with self.subTest(stage=stage): self.run_stage(Path(folder) / stage, stage)

    def test_durable_cancel_is_resumed_after_two_abrupt_restarts(self):
        with tempfile.TemporaryDirectory() as folder:
            for stage in ('cancel_attempt_saved', 'normal_cancel_attempt_saved'):
                with self.subTest(stage=stage): self.run_stage(Path(folder) / stage, stage)
