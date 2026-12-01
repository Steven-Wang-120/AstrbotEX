"""Generated-service-shaped SDK doubles; real grant issuer and request builder."""
import importlib.util
import sys
import unittest
from concurrent.futures import Future
from types import SimpleNamespace, ModuleType
from unittest.mock import patch
from tests import test_recovery_grants as fixtures


class UUID:
    def __init__(self,uuid): self.uuid=uuid


class CancelRequest:
    def __init__(self):
        self.goal_info=SimpleNamespace(goal_id=None,stamp=SimpleNamespace(sec=19,nanosec=23))


class ResultRequest:
    def __init__(self): self.goal_id=None


class Client:
    def __init__(self): self.sent=[]; self.futures=[]; self.ready=True
    def service_is_ready(self): return self.ready
    def call_async(self,request):
        self.sent.append(request)
        future=Future(); self.futures.append(future)
        return future


class ExistingNode:
    def __init__(self): self.clients={}; self.destroyed=[]
    def create_client(self,cls,name):
        client=Client(); self.clients[name]=client; return client
    def destroy_client(self,client): self.destroyed.append(client)


class NativeRecoveryTransportTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('astrbot_ex.core.environments.ros2.recovery_transport'),
                             'original-UUID services must use the existing EX node')
        from astrbot_ex.core.environments.ros2.recovery_transport import NativeRecoveryTransport
        self.base=fixtures.RecoveryGrantTest(); self.base.setUp(); self.addCleanup(self.base.doCleanups)
        modules={}
        for name in ('action_msgs','action_msgs.srv','unique_identifier_msgs','unique_identifier_msgs.msg'):
            modules[name]=ModuleType(name)
        modules['action_msgs.srv'].CancelGoal=SimpleNamespace(Request=CancelRequest)
        modules['unique_identifier_msgs.msg'].UUID=UUID
        self.sdk=patch.dict(sys.modules,modules); self.sdk.start(); self.addCleanup(self.sdk.stop)
        self.node=ExistingNode()
        action=SimpleNamespace(Impl=SimpleNamespace(GetResultService=SimpleNamespace(Request=ResultRequest)))
        self.transport=NativeRecoveryTransport(self.node,action,self.base.transport.view)
        self.addCleanup(self.transport.close)
        self.base.transport=self.transport

    def test_single_original_uuid_cancel_has_zero_timestamp_and_no_send_goal_service(self):
        grant=self.base.issue('cancel_goal')
        self.transport.cancel_goal(grant,self.base.service)
        request=self.node.clients[self.base.segment.record.endpoint_topic+'/_action/cancel_goal'].sent[0]
        self.assertEqual(bytes(request.goal_info.goal_id.uuid).hex(),grant.goal_id)
        self.assertNotEqual(bytes(request.goal_info.goal_id.uuid),bytes(16))
        self.assertEqual((request.goal_info.stamp.sec,request.goal_info.stamp.nanosec),(0,0))
        self.assertEqual(len(self.node.clients),2)
        self.assertFalse(any('send_goal' in name for name in self.node.clients))

    def test_query_uses_original_uuid_and_closing_invalidates_grant(self):
        grant=self.base.issue('query_result')
        self.transport.query_result(grant,self.base.service)
        request=self.node.clients[self.base.segment.record.endpoint_topic+'/_action/get_result'].sent[0]
        self.assertEqual(bytes(request.goal_id.uuid).hex(),grant.goal_id)
        self.transport.close()
        with self.assertRaises(PermissionError): self.transport.query_result(grant,self.base.service)
        self.assertEqual(len(self.node.destroyed),2)


if __name__=='__main__': unittest.main()
