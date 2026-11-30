"""Expose chat OneBot endpoints through the existing EX connection API.

The network file remains their single source of truth, including legacy env
imports and event cursors. Raw and ZMQ connections keep their original manager.
"""
from __future__ import annotations

from copy import deepcopy
import threading

from ..models import ChatError


PREFIX = 'onebot:'  # ':' cannot occur in the generic manager's normalized IDs.
KINDS = {'websocket_server': 'ws_server', 'websocket_client': 'ws_reverse',
         'onebot_http_server': 'http_server'}


class CommunicationConnections:
    def __init__(self, connections, network):
        self.connections, self.network = connections, network
        self.lock = threading.RLock()

    def __getattr__(self, name):
        return getattr(self.connections, name)

    def list_types(self):
        types = deepcopy(self.connections.list_types())
        for kind in ('websocket_server', 'websocket_client'):
            types[kind]['fields'].insert(0, 'channel')
            types[kind]['defaults']['channel'] = 'raw'
            types[kind]['communication_supported'] = True
        types['onebot_http_server'] = {
            'label': 'OneBot11 HTTP API', 'protocol': 'HTTP',
            'fields': ['channel', 'host', 'port', 'token'],
            'defaults': {'channel': 'communication', 'host': '127.0.0.1', 'port': 3001},
            'communication_supported': True,
        }
        return types

    @staticmethod
    def _view(item):
        kind = next(key for key, value in KINDS.items() if value == item['type'])
        config = {'channel': 'communication', 'host': item['host'], 'port': item['port'],
                  'path': item.get('path', '/'), 'url': item['url'], 'token': '',
                  'ping_interval_sec': item['heartbeat_interval'],
                  'reconnect_interval_sec': item['reconnect_interval']}
        runtime = item['runtime']
        state = {'disabled': 'stopped', 'listening': 'running', 'connected': 'running',
                 'connecting': 'starting'}.get(runtime['state'], runtime['state'])
        return {'id': PREFIX + item['id'], 'name': item['name'], 'type': kind,
                'enabled': item['enabled'], 'config': config,
                'token_configured': item['token_configured'], 'purpose': 'communication',
                'runtime': {'state': state, 'protocol_state': runtime['state'],
                            'error': runtime.get('error'), 'clients': runtime.get('clients', 0),
                            'received': runtime.get('actions', 0), 'sent': runtime.get('events', 0),
                            'last_message_at': runtime.get('last_activity'), 'recent_messages': []}}

    def list(self):
        return [*self.connections.list(), *map(self._view, self.network.status()['items'])]

    def get(self, connection_id):
        if not connection_id.startswith(PREFIX):
            return self.connections.get(connection_id)
        item = next((item for item in self.network.status()['items']
                     if PREFIX + item['id'] == connection_id), None)
        if item is None:
            raise KeyError('通信连接不存在')
        return self._view(item)

    def _change(self, operation, **fields):
        try:
            return self.network.change({'operation': operation, 'revision': self.network.status()['revision'], **fields})
        except ChatError as exc:
            raise ValueError(exc.message) from None
        except TimeoutError:
            raise ValueError('通信操作超时，请刷新连接状态后重试') from None

    def _endpoint(self, payload, previous=None):
        config = payload.get('config') or {}
        kind = payload.get('type')
        if kind not in KINDS:
            raise ValueError('通信模式仅支持 WebSocket 或 OneBot11 HTTP')
        endpoint = {'name': payload.get('name', ''), 'type': KINDS[kind],
                    'enabled': payload.get('enabled', False),
                    'host': config.get('host', '127.0.0.1'), 'port': config.get('port', 3001),
                    'path': config.get('path', '/'), 'url': config.get('url', ''),
                    'token': config.get('token', ''),
                    'heartbeat_interval': config.get('ping_interval_sec', 15),
                    'reconnect_interval': config.get('reconnect_interval_sec', 5)}
        try:
            self.network.validate(endpoint, previous)
        except ChatError as exc:
            raise ValueError(exc.message) from None
        return endpoint

    @staticmethod
    def _communication(payload):
        return (payload.get('config') or {}).get('channel') == 'communication'

    def create(self, payload):
        with self.lock:
            if not self._communication(payload):
                return self.connections.create(payload)
            endpoint = self._endpoint(payload)
            result = self._change('save', endpoint=endpoint)
            return self._view(result['items'][-1])

    def update(self, connection_id, payload):
        with self.lock:
            if connection_id.startswith(PREFIX):
                old = self.get(connection_id)
                merged = {**old, **payload}
                if not self._communication(merged):
                    return self._to_raw(connection_id, merged)
                # The private token stays inside OneBotNetwork; blank preserves it.
                private = next(item for item in self.network.configs if PREFIX + item['id'] == connection_id)
                endpoint = self._endpoint(merged, private)
                endpoint['id'] = connection_id[len(PREFIX):]
                self._change('save', endpoint=endpoint)
                return self.get(connection_id)
            old = self.connections.get(connection_id)
            merged = {**old, **payload}
            if not self._communication(merged):
                return self.connections.update(connection_id, payload)
            endpoint = self._endpoint(merged)
            self.connections.stop(connection_id)  # Release a raw listener before binding OneBot.
            created = None
            try:
                created = self.create(merged)
                self.connections.delete(connection_id)
                return created
            except BaseException:
                if created:
                    self._change('remove', id=created['id'][len(PREFIX):])
                if old['enabled']:
                    self.connections.start(connection_id)
                raise

    def _to_raw(self, connection_id, payload):
        if payload['type'] not in {'websocket_server', 'websocket_client'}:
            raise ValueError('HTTP 协议端仅支持通信模式')
        old = self.get(connection_id)
        key = connection_id[len(PREFIX):]
        private = next(item.copy() for item in self.network.configs if item['id'] == key)
        config = {**payload['config'], 'channel': 'raw'}
        config['token'] = config.get('token') or private['token']
        raw = {**payload, 'id': 'ws-' + key, 'config': config, 'enabled': False}
        self.connections._record_from_payload(raw)  # Validate before stopping a live endpoint.
        self._change('toggle', id=key, enabled=False)
        created = None
        try:
            created = self.connections.create(raw)
            self._change('remove', id=key)
        except BaseException:
            if created:
                self.connections.delete(created['id'])
            self._change('toggle', id=key, enabled=old['enabled'])
            raise
        if payload.get('enabled'):
            return self.connections.start(created['id'])
        return created

    def start(self, connection_id):
        with self.lock:
            if not connection_id.startswith(PREFIX):
                return self.connections.start(connection_id)
            self._change('toggle', id=connection_id[len(PREFIX):], enabled=True)
            return self.get(connection_id)

    def stop(self, connection_id):
        with self.lock:
            if not connection_id.startswith(PREFIX):
                return self.connections.stop(connection_id)
            self._change('toggle', id=connection_id[len(PREFIX):], enabled=False)
            return self.get(connection_id)

    def delete(self, connection_id):
        with self.lock:
            if not connection_id.startswith(PREFIX):
                return self.connections.delete(connection_id)
            self.get(connection_id)
            self._change('remove', id=connection_id[len(PREFIX):])

    def send(self, connection_id, data, *, peer=None):
        if connection_id.startswith(PREFIX):
            raise RuntimeError('通信连接由 OneBot11 自动收发，请在聊天页使用消息调试')
        return self.connections.send(connection_id, data, peer=peer)
