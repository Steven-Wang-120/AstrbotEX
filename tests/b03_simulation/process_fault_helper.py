"""Abrupt process death on the actual controlled path; SDK wire doubles only."""
import json
import os
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from astrbot_ex.core.actions.dispatcher import ActionDispatcher
from astrbot_ex.core.actions.ledger import ActionLedger
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.manager import EnvironmentManager
from astrbot_ex.core.environments.recovery import RecoveryTransportView
from astrbot_ex.core.environments.ros2.recovery_transport import NativeRecoveryTransport
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.topic_bus import TopicBus
from tests.test_b02_controlled_compose import ControlledCompositionFixture
from tests import test_ros2_recovery_transport as sdk
from tests.b03_simulation import fake_action_server as fake


def write(path, value):
    with path.open('w', encoding='utf-8') as handle:
        json.dump(value, handle)
        handle.flush()
        os.fsync(handle.fileno())


def seed(root, stage):
    root.mkdir(parents=True)
    fixed = SimpleNamespace(name=str(root), cleanup=lambda: None)
    with patch('tests.test_b02_controlled_compose.tempfile.TemporaryDirectory', return_value=fixed):
        fixture = ControlledCompositionFixture()
        fixture.setUp()
    server = fake.FakeActionServer()
    fixture.port.native = server.client()
    fixture.store = SQLiteSegmentStore(root / 'execution/ros_action_goals.sqlite3')
    fixture.enable_test_segment_store()
    fixture.environment.configure_controlled_recovery(fixture.store, fixture.ledger, fixture.dispatcher)
    fixture.start_parent()
    ref = fixture.submit(fixture.request(fixture.issue()))

    def crash():
        saved = fixture.store.get_segment(parent_command_id='parent-1', segment_id='seg-1').result(2)
        write(root / 'trace.json', dict(goal_id=ref.goal_id, sends=len(server.facts.sends),
              cancels=len(server.facts.cancels), stage=stage, outcome=saved.outcome,
              attempt_seq=saved.attempt_seq, operation_state=ref.operation.state))
        os._exit(73)

    if stage == 'intent_committed': crash()
    original_checkpoint = server.injector.checkpoint
    def checkpoint(window, **facts):
        if ((stage == 'send_uncertain' and window == fake.CrashWindow.SEND_UNCERTAIN)
                or (stage == 'accepted_before_ack' and window == fake.CrashWindow.SERVER_ACCEPTED_LOCAL_UNSAVED)):
            crash()
        return original_checkpoint(window, **facts)
    server.injector.checkpoint = checkpoint
    fixture.port.flush_one()
    server.advance()
    if stage == 'result_before_commit':
        entered = threading.Event()
        fixture.store._submit(lambda conn: (entered.set(), threading.Event().wait(10)))
        assert entered.wait(2)
        server.resolve_result(ref.goal_id, status=4, result=SimpleNamespace(ok=True))
        assert ref.operation.state == 'succeeded'
        # The SQL writer is intentionally held; do not wait on it in crash().
        write(root / 'trace.json', dict(goal_id=ref.goal_id, sends=1, cancels=0,
              stage=stage, operation_state=ref.operation.state))
        os._exit(73)
    assert stage in ('cancel_attempt_saved', 'normal_cancel_attempt_saved')
    if stage == 'cancel_attempt_saved':
        fixture.port.declaration['response_timeout_sec'] = 0
        fixture.port.flush_one()
    ref.operation.cancel()
    targets = fixture.environment.target_registry
    targets.drain(timeout=2)
    fixture.port.flush_one()
    for _ in range(3):
        targets.tick()
        fixture.environment.recovery.drain(timeout=2)
    assert len(server.facts.cancels) == 1
    assert fixture.store.get_segment(parent_command_id='parent-1', segment_id='seg-1').result(2).attempt_seq == 1
    crash()


def recover(root, report):
    ledger = ActionLedger(root / 'actions.sqlite3')
    dispatcher = ActionDispatcher(ledger)
    store = SQLiteSegmentStore(root / 'execution/ros_action_goals.sqlite3')
    manager = EnvironmentManager(data_root=root, event_bus=EventBus(), topic_bus=TopicBus())
    coordinator = manager.configure_controlled_recovery(store, ledger, dispatcher)
    saved = store.get_segment(parent_command_id='parent-1', segment_id='seg-1').result(2)
    modules = {name: ModuleType(name) for name in
               ('action_msgs', 'action_msgs.srv', 'unique_identifier_msgs', 'unique_identifier_msgs.msg')}
    modules['action_msgs.srv'].CancelGoal = SimpleNamespace(Request=sdk.CancelRequest)
    modules['unique_identifier_msgs.msg'].UUID = sdk.UUID
    # This explicitly verified test-only transport is not controller identity proof.
    # Production still refuses cross-session ROS recovery without that proof.
    with patch.dict(sys.modules, modules):
        node = sdk.ExistingNode()
        action = SimpleNamespace(Impl=SimpleNamespace(GetResultService=SimpleNamespace(Request=sdk.ResultRequest)))
        transport = NativeRecoveryTransport(node, action, RecoveryTransportView(
            transport_id='simulation-cold-wire', session_id='simulation-new-session',
            environment_generation=9, binding_generation=2,
            endpoint_topic=saved.record.endpoint_topic, interface_type=saved.record.interface_type, ready=True))
        coordinator.transport_provider = lambda record, **kwargs: transport
        status = coordinator.recover_async().result(5)
        for _ in range(3):
            manager.target_registry.tick()
            coordinator.drain(timeout=2)
        target = manager.target_registry.snapshots()[0]
        parent = ledger.get('parent-1').result(2)
        result_client = node.clients[saved.record.endpoint_topic + '/_action/get_result']
        cancel_client = node.clients[saved.record.endpoint_topic + '/_action/cancel_goal']
        cancel_requests = [dict(goal_id=bytes(req.goal_info.goal_id.uuid).hex(),
                               stamp=[req.goal_info.stamp.sec, req.goal_info.stamp.nanosec])
                           for req in cancel_client.sent]
        write(report, dict(complete=status.complete, goal_id=target.goal_id,
              requires_reconciliation=target.requires_reconciliation, held=parent.held_resources,
              parent_status=parent.status, parent_event_seq=parent.event_seq, gate=dispatcher._gate,
              store_blocked=store.health.blocked, outcome=store.get_segment(
                  parent_command_id='parent-1', segment_id='seg-1').result(2).outcome,
              queries=[bytes(req.goal_id.uuid).hex() for req in result_client.sent],
              cancels=cancel_requests, endpoints=list(node.clients)))
    os._exit(74)


if __name__ == '__main__':
    mode, folder, arg = sys.argv[1:]
    (seed if mode == 'seed' else recover)(Path(folder), arg if mode == 'seed' else Path(arg))
