"""Process-level crash injection. Native transport is the deterministic test adapter."""
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from tests.test_b02_controlled_compose import ControlledCompositionFixture
from tests.test_ros2_command_clients import NativeGoal
from astrbot_ex.core.actions.segments import SQLiteSegmentStore


def main(root, stage):
    root=Path(root)
    root.mkdir(parents=True,exist_ok=True)
    fixed_temp=SimpleNamespace(name=str(root),cleanup=lambda:None)
    with patch('tests.test_b02_controlled_compose.tempfile.TemporaryDirectory',return_value=fixed_temp):
        fixture=ControlledCompositionFixture()
        fixture.setUp()
    fixture.start_parent()
    crash_armed=threading.Event()
    if stage=='before_commit':
        original=sqlite3.connect
        class CrashConnection(sqlite3.Connection):
            def commit(self):
                # Older sqlite3 invokes commit() before executescript(). Schema
                # creation is not the intent-COMMIT crash window under test.
                if crash_armed.is_set(): os._exit(71)
                return super().commit()
        def crash_connect(*args,**kwargs):
            kwargs['factory']=CrashConnection
            return original(*args,**kwargs)
        sqlite3.connect=crash_connect
    store=SQLiteSegmentStore(root/'execution/ros_action_goals.sqlite3')
    crash_armed.set()
    fixture.store=store
    fixture.enable_test_segment_store()
    request=fixture.request(fixture.issue())
    reference=fixture.submit(request)
    if stage=='committed_not_sent': os._exit(71)
    fixture.port.flush_one()
    sent=fixture.native_sent()[0]
    if stage=='result_before_save':
        # Group2 now journals results asynchronously. Hold the real SQL writer so
        # this remains specifically the result-received/before-result-COMMIT window.
        entered=threading.Event()
        def hold(conn): entered.set(); threading.Event().wait(10)
        store._submit(hold)
        assert entered.wait(2)
        handle=NativeGoal(sent.goal_id)
        sent.future.set_result(handle)
        handle.result_future.set_result(SimpleNamespace(status=4,result=SimpleNamespace(ok=True)))
        assert reference.operation.state=='succeeded'
    with (root/'native_trace.json').open('w',encoding='utf-8') as handle:
        json.dump({'goal_id':reference.goal_id,'count':len(fixture.native_sent()),
                   'operation_state':reference.operation.state},handle)
        handle.flush(); os.fsync(handle.fileno())
    os._exit(71)


if __name__=='__main__': main(sys.argv[1],sys.argv[2])
