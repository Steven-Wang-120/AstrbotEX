"""Original-UUID internal services on an EX-owned node; no node/spin/SendGoal.

Construct, refresh, execute and close on that node's existing framework lane.
The view property is immutable cached metadata, safe for grant issuance workers.
"""
from __future__ import annotations
from dataclasses import replace
from ..recovery import RecoveryTransportView
from .interfaces import goal_uuid_message


class NativeRecoveryTransport:
    def __init__(self, node, action_type, view: RecoveryTransportView):
        from action_msgs.srv import CancelGoal
        if not isinstance(view,RecoveryTransportView) or not view.endpoint_topic.startswith('/'):
            raise ValueError('verified original action endpoint required')
        if '/action/' not in view.interface_type:
            raise ValueError('recovery only supports declared Action interfaces')
        self._node=node
        self._result_type=action_type.Impl.GetResultService
        self._cancel_type=CancelGoal
        self._view=view
        self._closed=False
        self._result_client=node.create_client(self._result_type,view.endpoint_topic+'/_action/get_result')
        try:
            self._cancel_client=node.create_client(CancelGoal,view.endpoint_topic+'/_action/cancel_goal')
        except BaseException:
            node.destroy_client(self._result_client)
            raise

    @property
    def view(self): return self._view

    def refresh_ready(self):
        ready=(not self._closed and self._result_client.service_is_ready()
               and self._cancel_client.service_is_ready())
        if ready!=self._view.ready: self._view=replace(self._view,ready=ready)

    @staticmethod
    def _uuid(value):
        if not isinstance(value,str) or len(value)!=32: raise ValueError('original UUID required')
        raw=bytes.fromhex(value)
        if len(raw)!=16 or not any(raw): raise ValueError('zero UUID would authorize broadcast cancellation')
        return goal_uuid_message(value)

    def query_result(self, grant, issuer):
        def call():
            if self._closed or not self._result_client.service_is_ready():
                raise RuntimeError('original result service unavailable')
            request=self._result_type.Request()
            request.goal_id=self._uuid(grant.goal_id)
            return self._result_client.call_async(request)
        return issuer.execute(grant,operation='query_result',transport=self,call=call)

    def cancel_goal(self, grant, issuer):
        def call():
            if self._closed or not self._cancel_client.service_is_ready():
                raise RuntimeError('original cancel service unavailable')
            request=self._cancel_type.Request()
            request.goal_info.goal_id=self._uuid(grant.goal_id)
            # Nonzero original UUID + all-zero Time means exactly this goal.
            request.goal_info.stamp.sec=0
            request.goal_info.stamp.nanosec=0
            return self._cancel_client.call_async(request)
        return issuer.execute(grant,operation='cancel_goal',transport=self,call=call)

    def close(self):
        if self._closed: return
        self._closed=True
        self._view=replace(self._view,ready=False,binding_generation=self._view.binding_generation+1)
        errors=[]
        for client in (self._result_client,self._cancel_client):
            try: self._node.destroy_client(client)
            except Exception as exc: errors.append(str(exc))
        if errors: raise RuntimeError('; '.join(errors))


class ExistingGoalRecoveryTransport:
    """Only a real accepted handle, retained with its still-live source binding."""
    def __init__(self, handle, view, goal_id):
        if not handle.accepted or bytes(handle.goal_id.uuid).hex()!=goal_id:
            raise ValueError('actual matching accepted handle required')
        self.handle,self._view,self.goal_id=handle,view,goal_id

    @property
    def view(self): return self._view

    def _check(self, grant):
        if self.goal_id!=grant.goal_id or bytes(self.handle.goal_id.uuid).hex()!=grant.goal_id:
            raise PermissionError('original accepted handle identity mismatch')

    def query_result(self, grant, issuer):
        def call():
            self._check(grant)
            return self.handle.get_result_async()
        return issuer.execute(grant,operation='query_result',transport=self,call=call)

    def cancel_goal(self, grant, issuer):
        def call():
            self._check(grant)
            return self.handle.cancel_goal_async()
        return issuer.execute(grant,operation='cancel_goal',transport=self,call=call)

    def close(self):
        self._view=replace(self._view,ready=False,binding_generation=self._view.binding_generation+1)
