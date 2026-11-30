"""Connection-page integration uses real OneBot sockets and one persisted owner."""
import asyncio
import json
import socket
import time
from uuid import uuid4
from unittest.mock import patch

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from astrbot_ex.core.chat.lifecycle import ChatLifecycle
from astrbot_ex.core.chat.onebot11.connections import CommunicationConnections
from astrbot_ex.core.connection_manager import ConnectionManager
from astrbot_ex.core.event_bus import EventBus
from astrbot_ex.core.topic_bus import TopicBus


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture
def integrated(tmp_path):
    listener = ChatLifecycle(tmp_path, port=0, demo=True)
    listener.start()
    raw = ConnectionManager(tmp_path/'connections.json', event_bus=EventBus(), topic_bus=TopicBus())
    manager = CommunicationConnections(raw, listener.connector)
    try:
        yield manager, raw, listener
    finally:
        raw.close()
        listener.close()


def config(**changes):
    return {'channel': 'communication', 'host': '127.0.0.1', 'port': free_port(),
            'path': '/onebot', 'token': 'synthetic-connection-token', 'ping_interval_sec': 0,
            **changes}


def payload(**changes):
    return {'name': 'AstrBot connection', 'type': 'websocket_server', 'enabled': True,
            'config': config(), **changes}


async def until(ws, predicate):
    async with asyncio.timeout(5):
        while True:
            value = json.loads(await ws.recv())
            if predicate(value):
                return value


def test_connection_form_conversion_routes_onebot_actions_events_and_custom_path(integrated):
    manager, raw, listener = integrated
    draft = raw.create(payload(id='draft', enabled=False, config=config(channel='raw')))
    saved = manager.update(draft['id'], payload(config=draft['config'] | {'channel': 'communication'}))
    assert saved['id'].startswith('onebot:') and not raw.list()
    assert len(manager.list()) == 1
    assert saved['config']['token'] == '' and saved['token_configured']
    url = f"ws://127.0.0.1:{saved['config']['port']}/onebot"
    async def scenario():
        async with connect(url, additional_headers={'Authorization': 'Bearer synthetic-connection-token'}) as ws:
            assert (await until(ws, lambda x: x.get('meta_event_type') == 'lifecycle'))['self_id'] == listener.bot_id
            await ws.send(json.dumps({'action': 'get_login_info', 'echo': {'connection': [False, 1]}}))
            response = await until(ws, lambda x: 'retcode' in x)
            assert response['retcode'] == 0 and response['echo'] == {'connection': [False, 1]}
            conversation = listener.service.conversations(1)[0]['conversation_id']
            await asyncio.to_thread(listener.service.send, 1, conversation, str(uuid4()),
                                    [{'type': 'text', 'data': {'text': 'synthetic routed event'}}])
            assert (await until(ws, lambda x: x.get('post_type') == 'message'))['raw_message'] == 'synthetic routed event'
        async with connect(url + '/api', additional_headers={'Authorization': 'Bearer synthetic-connection-token'}) as api:
            await api.send(json.dumps({'action': 'get_status', 'echo': 'api-only'}))
            assert (await until(api, lambda x: 'retcode' in x))['echo'] == 'api-only'
    asyncio.run(scenario())
    assert manager.get(saved['id'])['runtime']['received'] == 2
    with pytest.raises(RuntimeError, match='自动收发'):
        manager.send(saved['id'], 'arbitrary raw data')


def test_blank_token_edit_toggle_delete_and_saved_owner(integrated, tmp_path):
    manager, raw, listener = integrated
    saved = manager.create(payload())
    edited = manager.update(saved['id'], {**saved, 'name': 'renamed'})
    assert edited['token_configured'] and 'synthetic-connection-token' not in json.dumps(manager.list())
    assert not manager.stop(saved['id'])['enabled']
    assert manager.start(saved['id'])['runtime']['state'] == 'running'
    disk = json.loads(listener.connector.path.read_text())
    assert disk['endpoints'][0]['token'] == 'synthetic-connection-token'
    assert not raw.list()
    manager.delete(saved['id'])
    assert manager.list() == []
    from astrbot_ex.core.chat.onebot11.network import OneBotNetwork
    restored = OneBotNetwork(listener.service, tmp_path, lambda: listener.bot_id,
                             reverse_url='ws://unused:1234/ws', token='unused')
    assert restored.status()['items'] == []


def test_validation_does_not_stop_or_mutate_existing_raw_connection(integrated):
    manager, raw, listener = integrated
    old = raw.create(payload(id='raw-draft', enabled=False, config=config(channel='raw')))
    with pytest.raises(ValueError, match='访问令牌'):
        manager.update(old['id'], payload(config=config(token='')))
    assert manager.get(old['id'])['config']['channel'] == 'raw'
    assert not listener.connector.status()['items']
    for bad in ('zmq_client', 'zmq_server'):
        with pytest.raises(ValueError, match='仅支持 WebSocket'):
            manager.create(payload(type=bad))


def test_failed_listener_conversion_restores_raw_connection(integrated):
    manager, raw, listener = integrated
    old = raw.create(payload(id='raw-online', config=config(channel='raw')))
    deadline = time.monotonic() + 5
    while raw.get(old['id'])['runtime']['state'] != 'running':
        assert time.monotonic() < deadline
        time.sleep(.02)
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0)); occupied.listen()
        with pytest.raises(ValueError, match='启动或保存失败'):
            manager.update(old['id'], payload(config=config(port=occupied.getsockname()[1])))
    assert raw.get(old['id'])['enabled']
    assert listener.connector.status()['items'] == []


def test_converting_communication_back_to_raw_moves_ownership(integrated):
    manager, raw, listener = integrated
    saved = manager.create(payload(enabled=False))
    converted = manager.update(saved['id'], {**saved, 'config': saved['config'] | {'channel': 'raw'}})
    assert converted['config']['channel'] == 'raw'
    assert converted['config']['token'] == 'synthetic-connection-token'
    assert not listener.connector.status()['items'] and len(raw.list()) == 1


def test_failed_generic_delete_rolls_back_new_protocol_endpoint(integrated):
    manager, raw, listener = integrated
    old = raw.create(payload(id='draft-failure', enabled=False, config=config(channel='raw')))
    with patch.object(raw, 'delete', side_effect=OSError('synthetic persistence failure')):
        with pytest.raises(OSError):
            manager.update(old['id'], payload())
    assert len(raw.list()) == 1 and listener.connector.status()['items'] == []


def test_reverse_websocket_from_connection_form_uses_onebot_headers(integrated):
    manager, raw, listener = integrated
    async def scenario():
        result = asyncio.get_running_loop().create_future()
        async def handler(ws):
            try:
                headers = ws.request.headers
                assert headers['X-Self-ID'] == str(listener.bot_id)
                assert headers['X-Client-Role'] == 'Universal'
                assert headers['Authorization'] == 'Bearer synthetic-connection-token'
                await until(ws, lambda x: x.get('meta_event_type') == 'lifecycle')
                await ws.send(json.dumps({'action': 'get_status', 'echo': 'from-AstrBot'}))
                response = await until(ws, lambda x: 'retcode' in x)
                result.set_result(response)
            except BaseException as exc:
                if not result.done(): result.set_exception(exc)
        async with serve(handler, '127.0.0.1', 0) as server:
            port = server.sockets[0].getsockname()[1]
            saved = await asyncio.to_thread(manager.create, payload(type='websocket_client',
                config=config(url=f'ws://127.0.0.1:{port}/ws')))
            response = await asyncio.wait_for(result, 7)
            assert response['echo'] == 'from-AstrBot'
            await asyncio.to_thread(manager.stop, saved['id'])
    asyncio.run(scenario())


def test_legacy_environment_is_projected_without_duplicate_or_rewriting(integrated, tmp_path):
    manager, raw, listener = integrated
    from astrbot_ex.core.chat.onebot11.network import OneBotNetwork
    network = OneBotNetwork(listener.service, tmp_path/'legacy', lambda: listener.bot_id,
                           reverse_url='ws://astrbot:6198/ws', token='synthetic-legacy-token')
    projected = CommunicationConnections(raw, network)
    item = projected.list()[0]
    assert item['id'] == 'onebot:legacy-reverse'
    assert item['config']['channel'] == 'communication'
    assert not network.path.exists()
    assert projected.list_types()['websocket_server']['fields'][0] == 'channel'
    assert raw.list_types()['websocket_server']['fields'][0] == 'host'


def test_native_manager_rejects_communication_without_chat_provider(integrated):
    _, raw, _ = integrated
    with pytest.raises(ValueError, match='需要启用 EX 聊天服务'):
        raw.create(payload())


def test_authenticated_connection_http_api_uses_same_protocol_owner(tmp_path, monkeypatch):
    import os
    import threading
    import httpx
    from astrbot_ex.core.api_server import build_server
    for key in list(os.environ):
        if key.startswith('ASTREX_CHAT_'):
            monkeypatch.delenv(key)
    for key, value in {'ASTRBOTEX_DATA_DIR': str(tmp_path), 'ASTREX_CHAT_ENABLED': '1',
                       'ASTREX_CHAT_DEMO': '1', 'ASTREX_CHAT_HOST': '127.0.0.1',
                       'ASTREX_CHAT_PORT': '0'}.items():
        monkeypatch.setenv(key, value)
    server = build_server('127.0.0.1', 0, 20)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f'http://127.0.0.1:{server.server_port}'
        with httpx.Client(base_url=base, trust_env=False, timeout=10) as client:
            assert client.get('/api/v1/ex/connections').status_code == 401
            client.headers['Authorization'] = 'Bearer ' + server.decision_management.credential_path.read_text().strip()
            assert client.get('/api/v1/ex/connections/types').json()['types']['websocket_client']['communication_supported']
            draft = client.post('/api/v1/ex/connections', json=payload(id='http-draft',
                enabled=False, config=config(channel='raw'))).json()['connection']
            updated = client.put('/api/v1/ex/connections/'+draft['id'], json=payload())
            assert updated.status_code == 200
            connection = updated.json()['connection']
            key = connection['id']
            assert key.startswith('onebot:')
            public = client.get('/api/v1/ex/connections').json()['connections']
            assert len(public) == 1 and public[0]['token_configured']
            assert 'synthetic-connection-token' not in json.dumps(public)
            assert len(client.get('/api/v1/ex/chat/onebot').json()['items']) == 1
            assert client.post('/api/v1/ex/connections/'+key+'/stop',json={}).json()['connection']['enabled'] is False
            assert client.post('/api/v1/ex/connections/'+key+'/start',json={}).json()['connection']['enabled'] is True
            assert client.post('/api/v1/ex/connections/'+key+'/send',json={'data':'raw'}).status_code == 400
            with socket.socket() as occupied:
                occupied.bind(('127.0.0.1', 0)); occupied.listen()
                invalid = client.put('/api/v1/ex/connections/'+key, json=payload(config=config(port=occupied.getsockname()[1])))
                assert invalid.status_code == 400 and '启动或保存失败' in invalid.json()['error']
            assert client.get('/api/v1/ex/connections/'+key).json()['connection']['runtime']['state'] == 'running'
            assert client.delete('/api/v1/ex/connections/'+key).status_code == 200
            assert not client.get('/api/v1/ex/connections').json()['connections']
    finally:
        server.shutdown();thread.join(timeout=5);server.server_close()
