"""Real Humble + generated 0.3.0 types; EX framework/SQLite, memory-only server.

Run separately from the software baseline, on domain 89 and localhost only.
The EX adapter owns all client nodes and executors. No hardware backend is used.
"""
from __future__ import annotations
import copy
import dataclasses
from concurrent.futures import Future
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
import unittest
import uuid
from unittest.mock import patch

ROOT=Path('/home/jetmax/b03-fullflow-20261201')
sys.path.insert(0,str(ROOT/'work/repo'))
assert os.environ.get('ROS_DOMAIN_ID')=='89'
assert os.environ.get('ROS_LOCALHOST_ONLY')=='1'

import rclpy
import jetmax_joint_interfaces
import jetmax_joint_nodes
from rclpy.action import ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.context import Context
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from jetmax_joint_interfaces.action import MoveServoRaw
from tests import test_b02_controlled_compose as framework
from astrbot_ex.core.actions.segments import SQLiteSegmentStore
from astrbot_ex.core.environments.command_contract import CommandContractError,ControlledGoalRequest,Deadline
from astrbot_ex.core.environments.ros2.adapter import Ros2EnvironmentAdapter
from astrbot_ex.core.environments.recovery import RecoveryAuthorizationService,RecoveryTransportView
from astrbot_ex.core.environments.ros2.recovery_transport import NativeRecoveryTransport

for module in (jetmax_joint_interfaces,jetmax_joint_nodes):
    assert Path(module.__file__).resolve().is_relative_to((ROOT/'work/controller_ws/install').resolve()),module.__file__
print(json.dumps({'python':sys.version.split()[0],'rclpy':rclpy.__file__,
    'interfaces':jetmax_joint_interfaces.__file__,'controller':jetmax_joint_nodes.__file__,
    'domain':89,'hardware_backend':False}),flush=True)


def until(predicate,timeout=8,description='condition'):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        value=predicate()
        if value:return value
        time.sleep(.01)
    raise AssertionError('Timed out: '+description)


class MemoryServer:
    def __init__(self):
        self.context=Context()
        rclpy.init(args=[],context=self.context,domain_id=89)
        self.ns='/b03_g05_'+uuid.uuid4().hex[:12]
        self.node=Node('fake_server',namespace=self.ns,context=self.context,enable_rosout=False)
        # Discovery is read-only. Any foreign participant prevents this run.
        time.sleep(.25)
        foreign=[(n,ns) for n,ns in self.node.get_node_names_and_namespaces() if ns!=self.ns]
        if foreign:
            self.node.destroy_node();rclpy.shutdown(context=self.context)
            raise RuntimeError('Chosen test domain occupied: '+repr(foreign))
        self.executor=MultiThreadedExecutor(num_threads=4,context=self.context)
        self.executor.add_node(self.node)
        self.stop=threading.Event()
        self.mode='normal'
        self.requests=[];self.accepted=[];self.cancels=[];self.audit=[]
        self.wire_cancels=[];self.wire_queries=[]
        self.observe=None;self.observe_cancel=None
        self.servers=[]
        group=ReentrantCallbackGroup()
        for suffix in ('move','move_b'):
            server=ActionServer(self.node,MoveServoRaw,self.ns+'/'+suffix,self.execute,
                goal_callback=self.goal,cancel_callback=self.cancel,handle_accepted_callback=self.accept,
                callback_group=group,result_timeout=2.0)
            self.observe_services(server)
            self.servers.append(server)
        self.thread=threading.Thread(target=self.executor.spin,name='b03-memory-server',daemon=True)
        self.thread.start()

    def observe_services(self,server):
        # Instrument only the fake server, after real DDS deserialization.
        # The exact Humble callback shape was checked in installed server.py.
        original_cancel=server._execute_cancel_request
        original_query=server._execute_get_result_request
        async def cancel(data):
            _,request=data
            info=request.goal_info
            self.wire_cancels.append({'uuid':bytes(info.goal_id.uuid).hex(),
                'stamp_sec':info.stamp.sec,'stamp_nanosec':info.stamp.nanosec})
            return await original_cancel(data)
        async def query(data):
            _,request=data
            self.wire_queries.append(bytes(request.goal_id.uuid).hex())
            return await original_query(data)
        server._execute_cancel_request=cancel
        server._execute_get_result_request=query

    def goal(self,request):
        mode=self.mode
        self.requests.append((request.target_raw,request.duration_ms,mode))
        if mode=='late_ack':time.sleep(.8)
        return GoalResponse.REJECT if mode=='reject' else GoalResponse.ACCEPT

    def accept(self,handle):
        key=bytes(handle.goal_id.uuid).hex()
        self.accepted.append(key)
        if self.observe:self.audit.append(self.observe(handle))
        handle.execute()

    def cancel(self,handle):
        key=bytes(handle.goal_id.uuid).hex()
        self.cancels.append(key)
        if self.observe_cancel:self.audit.append(self.observe_cancel(handle))
        return CancelResponse.REJECT if self.mode=='cancel_reject' else CancelResponse.ACCEPT

    def execute(self,handle):
        key=bytes(handle.goal_id.uuid).hex()
        mode=self.mode
        start=time.monotonic()
        while time.monotonic()-start<5 and not self.stop.is_set():
            feedback=MoveServoRaw.Feedback()
            feedback.state.goal_id=key;feedback.state.session_id='a'*32
            feedback.state.backend='fake';feedback.state.feedback_valid=True
            feedback.state.position_raw=handle.request.target_raw
            handle.publish_feedback(feedback)
            if handle.is_cancel_requested:break
            if mode in ('normal','late_ack') and time.monotonic()-start>.2:break
            time.sleep(.025)
        result=MoveServoRaw.Result()
        result.final_state.goal_id=key;result.final_state.session_id='a'*32
        result.final_state.backend='fake';result.final_state.feedback_valid=True
        result.final_state.position_raw=handle.request.target_raw
        result.final_state.measured_angle_deg=float('nan')
        result.final_state.target_deg=float('nan')
        result.final_state.last_written_deg=float('nan')
        if handle.is_cancel_requested:
            handle.canceled();result.outcome='cancelled'
        elif self.stop.is_set() or mode in ('hold','cancel_reject'):
            handle.abort();result.outcome='shutdown'
        else:
            handle.succeed();result.outcome='target_observed'
        return result

    def close(self):
        self.stop.set()
        self.executor.shutdown(timeout_sec=3)
        self.thread.join(3)
        for server in self.servers:server.destroy()
        self.node.destroy_node()
        if self.context.ok():rclpy.shutdown(context=self.context)
        assert not self.thread.is_alive()


class ActualFourServer:
    """The acquired 0.3.0 JointNode/SharedSession; literal memory FakeBackend."""
    def __init__(self):
        import yaml
        from jetmax_joint_nodes.backends import FakeBackend
        from jetmax_joint_nodes.session import SharedSession,JOINT_IDS
        from jetmax_joint_nodes.nodes import JointNode
        self.context=Context();rclpy.init(args=[],context=self.context,domain_id=89)
        probe=Node('four_node_preflight',context=self.context,enable_rosout=False)
        time.sleep(.25)
        foreign=[(n,ns) for n,ns in probe.get_node_names_and_namespaces() if n!='four_node_preflight']
        probe.destroy_node()
        if foreign:
            rclpy.shutdown(context=self.context)
            raise RuntimeError('Chosen test domain occupied: '+repr(foreign))
        self.ns='/jetmax_hw';self.stop=threading.Event()
        self.requests=[];self.accepted=[];self.cancels=[];self.audit=[]
        self.wire_cancels=[];self.wire_queries=[]
        self.observe=None;self.observe_cancel=None
        self.backend=FakeBackend()
        assert type(self.backend) is FakeBackend and self.backend.kind=='fake'
        config=yaml.safe_load((ROOT/'work/controller_ws/src/jetmax_joint_nodes/config/fake.yaml').read_text())
        assert config['profile_kind']=='fake'
        self.session=SharedSession(self.backend,config,control_enabled=True)
        self.session.start()
        self.executor=MultiThreadedExecutor(num_threads=8,context=self.context)
        self.nodes=[];self.ports=[]
        for port_id,name in zip(('arm','arm_b','elbow','gripper'),JOINT_IDS):
            node=JointNode(name,self.session,context=self.context)
            self.nodes.append(node);self.executor.add_node(node)
            suffix='set_angle' if name=='gripper' else 'move'
            self.ports.append({'id':port_id,'direction':'action',
                'message_types':['jetmax_joint_interfaces/action/'+('SetGripperAngle' if name=='gripper' else 'MoveServoRaw')],
                'default_topic':self.ns+'/'+name+'/'+suffix,
                'queue':{'capacity':4},
                'controlled':{'enabled':True,'actions':[{'action_id':framework.ACTION_ID,'resources':[framework.RESOURCE]}]}})
            self.instrument_node(node)
            MemoryServer.observe_services(self,node.server)
        self.thread=threading.Thread(target=self.executor.spin,name='b03-four-fake-nodes',daemon=True)
        self.thread.start()

    def instrument_node(self,node):
        goal=node.server._goal_callback
        accept=node.server._handle_accepted_callback
        cancel=node.server._cancel_callback
        def on_goal(request):
            self.requests.append(node.joint)
            return goal(request)
        def on_accept(handle):
            self.accepted.append(bytes(handle.goal_id.uuid).hex())
            if self.observe:self.audit.append(self.observe(handle))
            return accept(handle)
        def on_cancel(handle):
            self.cancels.append(bytes(handle.goal_id.uuid).hex())
            if self.observe_cancel:self.audit.append(self.observe_cancel(handle))
            return cancel(handle)
        node.server._goal_callback=on_goal
        node.server._handle_accepted_callback=on_accept
        node.server._cancel_callback=on_cancel

    def close(self):
        assert self.session.close(),'fake I/O worker did not close'
        self.executor.shutdown(timeout_sec=3);self.thread.join(3)
        for node in self.nodes:node.destroy_node()
        if self.context.ok():rclpy.shutdown(context=self.context)
        assert not self.thread.is_alive()


class FrameworkNativeFixture(unittest.TestCase):
    server_factory=MemoryServer
    def setUp(self):
        self.server=self.server_factory()
        self.f=framework.ControlledCompositionFixture()
        self.store=None;self.transports=[];self.patches=[];self.lane_jobs=queue.Queue()
        self.addCleanup(self.cleanup_all)
        ports=copy.deepcopy(getattr(self.server,'ports',framework.ACTION_PORTS))
        if not hasattr(self.server,'ports'):
            for port,suffix in zip(ports,('move','move_b')):
                port['message_types']=['jetmax_joint_interfaces/action/MoveServoRaw']
                port['default_topic']=self.server.ns+'/'+suffix
        self.patches=[patch.object(framework,'ACTION_PORTS',ports),
            patch.object(framework,'CommandAdapter',lambda:Ros2EnvironmentAdapter({
                'domain_id':89,'namespace':self.server.ns,'node_name':'ex_native',
                'discovery_interval_sec':.2,'statistics_interval_sec':.2}))]
        for p in self.patches:p.start()
        self.f.setUp()
        if hasattr(self.server,'ports'):
            # The reused two-port fixture enables only arm/arm_b. Configure all
            # four declared ports through the real manager before admitting a parent.
            self.f.environment.runtime_running=lambda:False
            self.f.manager.update_ros2(framework.PLUGIN_ID,
                {p['id']:{'enabled':True} for p in ports},expected_revision=0)
            self.f.environment.runtime_running=lambda:True
            self.f.record=self.f.manager.records[framework.PLUGIN_ID]
            self.f.binding=self.f.record.action_binding
            self.f.facade=self.f.record.ros
            self.f.plugin=self.f.record.plugin
            self.f.actions=self.f.plugin.context.actions
            self.f.handle=self.f.facade.action_client('arm')
            self.f.other_handle=self.f.facade.action_client('arm_b')
            self.f.port=self.f.handle._port;self.f.other_port=self.f.other_handle._port
            self.f.service.update_versions(config_revision=1,environment_revision=1,runtime_state='ready')
            self.f.dispatcher.set_gate(True)
            self.f.dispatcher.update_context(ex_session='biz-session',goal_id='goal-1',goal_revision=1,
                task_id='task-1',allowed_actions=[framework.ACTION_ID],bound_params={framework.ACTION_ID:{}},
                runtime_state='ready',catalog_revision=self.f.catalog.snapshot().revision,
                config_revision=1,environment_revision=1,ttl_ms=120_000)
        self.f.uuid_patch.stop()  # Use the actual generated UUID message.
        self.store=SQLiteSegmentStore(self.f.root/'segments.sqlite3')
        self.f.store=self.store
        self.f.enable_test_segment_store()
        self.f.environment.configure_controlled_recovery(self.store,self.f.ledger,self.f.dispatcher)
        adapter=self.f.environment._adapter
        self.assertIsInstance(adapter,Ros2EnvironmentAdapter)
        self.assertEqual(adapter.config['domain_id'],89)
        sensor=adapter._lanes['sensor'];old=sensor.recovery_tick
        def tick():
            if old:old()
            try:fn,future=self.lane_jobs.get_nowait()
            except queue.Empty:return
            try:future.set_result(fn())
            except BaseException as exc:future.set_exception(exc)
        sensor.recovery_tick=tick
        until(lambda:self.f.port.state=='ready',description='real ActionServer discovery: '+self.f.port.state)
        self.f.start_parent()
        self.auth=self.f.issue()
        self.server.observe=lambda h:dict(kind='send',uuid=bytes(h.goal_id.uuid).hex(),
            persisted=self.persisted(h).record.goal_id,payload=json.loads(self.persisted(h).record.canonical_payload_json))
        self.server.observe_cancel=lambda h:dict(kind='cancel',uuid=bytes(h.goal_id.uuid).hex(),
            attempt=self.persisted(h).last_attempt,sequence=self.persisted(h).attempt_seq)

    def persisted(self,handle):
        key=bytes(handle.goal_id.uuid).hex()
        return next(item for item in self.store.list_all().result(3).items if item.record.goal_id==key)

    def tearDown(self):
        facts={'test':self._testMethodName,'accepted':self.server.accepted,
            'wire_queries':self.server.wire_queries,'wire_cancels':self.server.wire_cancels,
            'requests':self.server.requests,'audit':self.server.audit}
        try:facts['segments']=[dataclasses.asdict(s) for s in self.store.list_all().result(2).items]
        except Exception as exc:facts['store_read_error']=str(exc)
        facts['targets']=[dataclasses.asdict(s) for s in self.f.environment.target_registry.snapshots()]
        recovery=self.f.environment.recovery
        with recovery._tick_lock:
            facts['recovery_requests']=[{'operation':key[1],'attempt':value['attempt'],
                'grant_pending':value['grant'] is not None,'future_pending':value['future'] is not None}
                for key,value in recovery._requests.items()]
        folder=ROOT/'evidence/native-case-facts';folder.mkdir(exist_ok=True)
        (folder/(str(time.time_ns())+'-'+self._testMethodName+'.json')).write_text(json.dumps(facts,indent=2))

    def cleanup_all(self):
        self.server.stop.set()
        for transport in self.transports:
            try:self.on_lane(transport.close)
            except Exception:pass
        try:self.assertTrue(self.f.doCleanups(),'framework cleanup failed')
        finally:
            if self.store:self.store.close()
            self.server.close()
            for p in reversed(self.patches):p.stop()

    def on_lane(self,fn):
        future=Future();self.lane_jobs.put((fn,future))
        return future.result(4)

    def saved(self):
        return self.store.get_segment(parent_command_id='parent-1',segment_id='seg-1').result(3)

    def request(self):
        request=self.f.request(self.auth)
        request.goal.target_raw=550;request.goal.duration_ms=100
        return request

    def send(self,mode='normal'):
        self.server.mode=mode
        request=self.request()
        ref=self.f.submit(request)
        return ref,request

class NativeRosTest(FrameworkNativeFixture):
    def test_generated_goal_uuid_feedback_result_and_commit(self):
        ref,_=self.send()
        until(lambda:self.saved().outcome=='succeeded',description='durable real result')
        self.assertEqual(self.server.accepted,[ref.goal_id])
        self.assertEqual(self.server.audit[0]['persisted'],ref.goal_id)
        self.assertEqual(self.server.audit[0]['payload']['fields'],{'duration_ms':100,'target_raw':550})
        self.assertEqual(self.server.audit[0]['payload']['__type__'],
                         'jetmax_joint_interfaces.action._move_servo_raw.MoveServoRaw_Goal')
        self.assertGreater(ref.operation.feedback_count,0)
        self.assertEqual(ref.result().outcome,'target_observed')
        self.assertFalse(ref.physical_stop_confirmed)
        self.assertIs(self.f.port.native._node,self.f.other_port.native._node)

    def test_duplicate_and_conflict_have_one_native_send(self):
        ref,request=self.send()
        self.assertIs(self.f.submit(request).operation,ref.operation)
        until(lambda:self.saved().outcome=='succeeded')
        request.goal.target_raw=560
        with self.assertRaises(CommandContractError):self.f.submit(request)
        self.assertEqual(len(self.server.requests),1)

    def test_native_rejection_is_saved(self):
        ref,_=self.send('reject')
        until(lambda:self.saved().outcome=='rejected')
        self.assertEqual(ref.operation.state,'rejected')
        self.assertEqual(self.server.accepted,[])

    def test_closed_gate_and_wrong_type_never_reach_native_server(self):
        request=dataclasses.replace(self.request(),goal=object())
        with self.assertRaises(CommandContractError):self.f.submit(request)
        self.f.dispatcher.set_gate(False)
        with self.assertRaises(CommandContractError):self.f.submit(self.request())
        time.sleep(.25)
        self.assertEqual(self.server.requests,[])

    def test_cancel_uses_original_when_motion_gate_is_closed_and_commit_precedes_cancel(self):
        ref,_=self.send('hold')
        until(lambda:ref.accepted_by_server)
        self.f.dispatcher.set_gate(False)
        self.assertTrue(ref.cancel().accepted)
        until(lambda:self.saved().outcome=='canceled')
        self.assertEqual(self.server.cancels,[ref.goal_id])
        self.assertEqual(self.server.wire_cancels,[{'uuid':ref.goal_id,'stamp_sec':0,'stamp_nanosec':0}])
        audit=next(row for row in self.server.audit if row['kind']=='cancel')
        self.assertEqual(audit['attempt'],'cancel');self.assertGreaterEqual(audit['sequence'],1)
        self.assertFalse(ref.physical_stop_confirmed)
        self.assertEqual(self.f.ledger.get('parent-1').result(3).held_resources,('arm_resource',))

    def test_late_ack_result_retains_original_after_public_timeout(self):
        self.f.port.declaration['response_timeout_sec']=.15
        ref,_=self.send('late_ack')
        until(lambda:ref.operation.state=='unknown')
        until(lambda:self.saved().outcome=='succeeded')
        self.assertTrue(ref.accepted_by_server)
        self.assertEqual(ref.operation.state,'unknown')
        self.assertEqual(self.server.accepted,[ref.goal_id])
        self.assertTrue(self.f.environment.target_registry.get('parent-1','seg-1',ref.goal_id).requires_reconciliation)

    def test_closed_port_recovers_original_with_shared_root_services_and_closed_environment(self):
        ref,_=self.send('hold')
        until(lambda:ref.accepted_by_server)
        self.f.handle.close()
        self.f.dispatcher.set_gate(False);self.f.environment.accepting=False
        self.assertTrue(ref.cancel().accepted)
        until(lambda:self.saved().outcome=='canceled',description='root-node original UUID recovery')
        self.assertEqual(self.server.accepted,[ref.goal_id])
        self.assertTrue(self.server.wire_cancels)
        self.assertTrue(all(row=={'uuid':ref.goal_id,'stamp_sec':0,'stamp_nanosec':0}
                            for row in self.server.wire_cancels))
        self.assertEqual(ref.operation.state,'unknown')
        self.assertTrue(self.f.environment._adapter._recovery_transports)
        for transport in self.f.environment._adapter._recovery_transports.values():
            self.assertIs(transport._node,self.f.environment._adapter._node)
        self.assertEqual(self.f.ledger.get('parent-1').result(3).held_resources,('arm_resource',))

    def test_store_failure_has_no_native_send(self):
        self.store.close()
        with self.assertRaises(CommandContractError):self.f.submit(self.request())
        time.sleep(.25)
        self.assertEqual(self.server.requests,[])

    def test_cancel_rejection_has_bounded_original_uuid_retries_and_retains_resources(self):
        self.f.port.declaration['response_timeout_sec']=.2
        self.f.environment.recovery.max_attempts=2
        self.f.environment.recovery.backoff_ns=50_000_000
        ref,_=self.send('cancel_reject')
        until(lambda:ref.accepted_by_server)
        until(lambda:ref.operation.state=='unknown')
        self.f.dispatcher.set_gate(False);self.f.environment.accepting=False
        self.assertTrue(ref.cancel().accepted)
        until(lambda:len(self.server.cancels)==2,description='bounded recovery cancel attempts')
        time.sleep(.2)
        self.assertEqual(self.server.cancels,[ref.goal_id,ref.goal_id])
        self.assertEqual(len(self.server.requests),1)
        self.assertEqual(self.saved().attempt_seq,2)
        self.assertTrue(all(row=={'uuid':ref.goal_id,'stamp_sec':0,'stamp_nanosec':0}
                            for row in self.server.wire_cancels))
        self.assertEqual(self.f.ledger.get('parent-1').result(3).held_resources,('arm_resource',))

    def test_internal_original_uuid_get_result_and_cache_expiry_never_resend(self):
        ref,_=self.send()
        until(lambda:self.saved().outcome=='succeeded')
        record=self.saved().record
        node=self.f.environment._adapter._node
        view=RecoveryTransportView('native-test',record.deadline_session_id,
            record.environment_generation,record.binding_generation,record.endpoint_topic,record.interface_type,False)
        transport=self.on_lane(lambda:NativeRecoveryTransport(node,MoveServoRaw,view))
        self.transports.append(transport)
        until(lambda:self.on_lane(lambda:(transport.refresh_ready(),transport.view.ready)[1]))
        issuer=RecoveryAuthorizationService(self.f.ledger,self.store)
        grant=issuer.issue(segment=self.saved(),transport=transport,operation='query_result')
        future=self.on_lane(lambda:transport.query_result(grant,issuer))
        until(future.done)
        self.assertEqual(future.result().status,4)
        time.sleep(2.5)
        grant=issuer.issue(segment=self.saved(),transport=transport,operation='query_result')
        expired=self.on_lane(lambda:transport.query_result(grant,issuer))
        until(expired.done)
        self.assertEqual(expired.result().status,0)
        self.assertEqual(self.server.accepted,[ref.goal_id])
        self.assertEqual(self.saved().record.goal_id,ref.goal_id)
        self.assertTrue(all(key==ref.goal_id for key in self.server.wire_queries))


class Controller03Test(FrameworkNativeFixture):
    server_factory=ActualFourServer

    def submit_joint(self,port_id,segment,target,duration=150):
        handle=self.f.facade.action_client(port_id)
        until(lambda:handle._port.state=='ready')
        auth=self.f.issue(port_id=port_id)
        goal=handle._port.new_message()
        if port_id=='gripper':goal.target_deg=float(target)
        else:goal.target_raw=target;goal.duration_ms=duration
        request=ControlledGoalRequest(auth,segment,goal,Deadline(time.monotonic_ns()+60_000_000_000,self.f.session))
        return handle.send_controlled_goal(request)

    def test_four_real_controller_nodes_types_units_results_and_single_fake_bus(self):
        refs=[self.submit_joint(pid,'seg-'+pid,target) for pid,target in
              [('arm',550),('arm_b',550),('elbow',650),('gripper',75)]]
        until(lambda:len(self.store.list_all().result(3).items)==4 and
              all(item.outcome=='succeeded' for item in self.store.list_all().result(3).items),timeout=10)
        self.assertEqual(len(self.server.accepted),4)
        self.assertEqual(self.server.backend.open_count,1)
        self.assertEqual(len([e for e in self.server.backend.events if e[0]=='move']),3)
        self.assertIn(('pwm',2,75),self.server.backend.events)
        sessions=set()
        for ref in refs:
            result=ref.result();state=result.final_state;sessions.add(state.session_id)
            self.assertFalse(state.physical_stop_confirmed)
            self.assertGreater(state.write_started_ns,0)
            self.assertGreaterEqual(state.write_finished_ns,state.write_started_ns)
        self.assertEqual(len(sessions),1)
        self.assertEqual(refs[-1].result().outcome,'command_written')
        self.assertFalse(refs[-1].result().final_state.measured_angle_valid)
        self.assertTrue(all(ref.result().outcome=='target_observed' for ref in refs[:-1]))

    def test_busy_reject_and_single_joint_cancel_leave_other_joint_running(self):
        first=self.submit_joint('arm','seg-1',600,1500)
        other=self.submit_joint('arm_b','seg-other',600,2500)
        until(lambda:first.accepted_by_server and other.accepted_by_server)
        busy=self.submit_joint('arm','seg-busy',650,500)
        until(lambda:busy.operation.state=='rejected')
        self.f.dispatcher.set_gate(False)
        self.assertTrue(first.cancel().accepted)
        until(lambda:first.operation.state=='canceled')
        until(lambda:other.operation.state=='succeeded',timeout=8)
        self.assertEqual(self.server.cancels,[first.goal_id])
        self.assertEqual([e for e in self.server.backend.events if e[0]=='stop'],[('stop',1)])
        self.assertEqual(other.result().outcome,'target_observed')
        self.assertEqual(self.f.ledger.get('parent-1').result(3).held_resources,('arm_resource',))


if __name__=='__main__':unittest.main(verbosity=2)
