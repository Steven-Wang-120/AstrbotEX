"""Real sockets: operator CRUD, independent events, authentication and rollback."""
import asyncio
from contextlib import suppress
import json
import socket
from uuid import uuid4

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from astrbot_ex.core.chat.lifecycle import ChatLifecycle
from astrbot_ex.core.chat.models import ChatError


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def endpoint(kind='ws_server', **fields):
    return {'name': 'test-' + str(uuid4())[:8], 'type': kind, 'enabled': True,
            'host': '127.0.0.1', 'port': port(), 'token': 'synthetic-network-secret', **fields}


def save(network, value):
    return network.change({'operation': 'save', 'revision': network.revision, 'endpoint': value})


async def until(socket, predicate):
    async with asyncio.timeout(7):
        while True:
            item = json.loads(await socket.recv())
            if predicate(item):
                return item


@pytest.fixture
def listener(tmp_path):
    value = ChatLifecycle(tmp_path, port=0, demo=True)
    value.start()
    try:
        yield value
    finally:
        value.close()


def test_http_auth_actions_restart_persistence_and_redaction(listener, tmp_path):
    network = listener.connector
    config = endpoint('http_server')
    result = save(network, config)
    item = result['items'][0]
    assert item['runtime']['state'] == 'listening'
    assert 'synthetic-network-secret' not in json.dumps(result)
    url = f"http://127.0.0.1:{config['port']}"
    with httpx.Client(trust_env=False) as client:
        assert client.get(url+'/get_login_info').status_code == 401
        headers = {'Authorization': 'Bearer ' + config['token']}
        assert client.get(url+'/get_login_info', headers=headers).json()['data']['user_id'] == listener.bot_id
        response = client.post(url+'/', headers=headers, json={'action': 'can_send_image', 'echo': {'x': [False, 2]}}).json()
        assert response['data'] == {'yes': True} and response['echo'] == {'x': [False, 2]}
        assert client.post(url+'/', headers=headers, content=b'[').json()['retcode'] == 1400
        assert client.get(url+'/no_such_action', headers=headers).json()['retcode'] == 1404
        save(network, {'id': item['id'], 'name': 'renamed', 'token': ''})
        assert client.get(url+'/get_status', headers=headers).json()['status'] == 'ok'
    saved = json.loads(network.path.read_text())
    assert saved['endpoints'][0]['token'] == config['token']
    listener.close()
    restored = ChatLifecycle(tmp_path, port=0, demo=True)
    try:
        restored.start()
        status = restored.connector.status()
        assert status['items'][0]['name'] == 'renamed'
        with httpx.Client(trust_env=False) as client:
            assert client.get(url+'/get_status', headers=headers).json()['status'] == 'ok'
    finally:
        restored.close()


def test_real_forward_ws_auth_echo_multiclient_and_independent_endpoint_events(listener):
    network = listener.connector
    one, two = endpoint(heartbeat_interval=1), endpoint()
    save(network, one)
    save(network, two)
    async def scenario():
        uri = f"ws://127.0.0.1:{one['port']}"
        with pytest.raises(InvalidStatus):
            async with connect(uri):
                pass
        auth = {'Authorization': 'Bearer '+one['token']}
        async with connect(uri, additional_headers=auth) as a, connect(uri+'/?access_token='+one['token']) as b, connect(f"ws://127.0.0.1:{two['port']}/", additional_headers=auth) as c:
            for conn in (a, b, c):
                assert (await until(conn, lambda item: item.get('meta_event_type') == 'lifecycle'))['self_id'] == listener.bot_id
            echo = {'forward': [0, False, None]}
            await a.send(json.dumps({'action': 'get_login_info', 'echo': echo}))
            assert (await until(a, lambda item: 'retcode' in item))['echo'] == echo
            await a.send('{invalid')
            assert (await until(a, lambda item: 'retcode' in item))['retcode'] == 1400
            text = 'synthetic-independent-'+str(uuid4())
            conversation = listener.service.conversations(1)[0]['conversation_id']
            await asyncio.to_thread(listener.service.send, 1, conversation, str(uuid4()), [{'type': 'text', 'data': {'text': text}}])
            for conn in (a, b, c):
                message = await until(conn, lambda item: item.get('post_type') == 'message')
                assert message['raw_message'] == text
            heartbeat = await until(a, lambda item: item.get('meta_event_type') == 'heartbeat')
            assert heartbeat['interval'] == 1000
        async with connect(uri+'/api', additional_headers=auth) as api:
            await api.send(json.dumps({'action': 'get_status', 'echo': False}))
            assert (await until(api, lambda item: 'retcode' in item))['echo'] is False
    asyncio.run(scenario())
    assert len(network.checkpoints.values) == 2


def test_port_conflict_rolls_back_running_endpoint_and_revision(listener):
    network = listener.connector
    config = endpoint()
    item = save(network, config)['items'][0]
    revision = network.revision
    with socket.socket() as occupied:
        occupied.bind(('127.0.0.1', 0))
        occupied.listen()
        with pytest.raises(ChatError, match='启动或保存失败'):
            save(network, {'id': item['id'], 'port': occupied.getsockname()[1]})
    assert network.revision == revision
    assert network.status()['items'][0]['port'] == config['port']
    assert network.status()['items'][0]['runtime']['state'] == 'listening'
    async def check():
        async with connect(f"ws://127.0.0.1:{config['port']}/api", additional_headers={'Authorization':'Bearer '+config['token']}) as conn:
            await conn.send(json.dumps({'action':'get_status'}))
            assert json.loads(await conn.recv())['status'] == 'ok'
    asyncio.run(check())
    with pytest.raises(ChatError) as error:
        network.change({'operation':'remove', 'revision':revision-1, 'id':item['id']})
    assert error.value.status == 409
    network.change({'operation':'toggle', 'revision':network.revision, 'id':item['id'], 'enabled':False})
    assert network.status()['items'][0]['runtime']['state'] == 'disabled'
    network.change({'operation':'remove', 'revision':network.revision, 'id':item['id']})
    assert network.status()['items'] == []


def test_environment_reverse_is_imported_and_saved_configuration_wins(tmp_path):
    listener = ChatLifecycle(tmp_path, port=0, demo=True, reverse_url='ws://127.0.0.1:1/ws', bot_token='environment-secret')
    listener.start()
    try:
        network = listener.connector
        assert network.status()['items'][0]['id'] == 'legacy-reverse'
        network.change({'operation':'toggle', 'revision':0, 'id':'legacy-reverse', 'enabled':False})
        assert 'environment-secret' not in json.dumps(network.status())
    finally:
        listener.close()
    restored = ChatLifecycle(tmp_path, port=0, demo=True, bot_id=3, reverse_url='ws://127.0.0.1:2/ws', bot_token='changed-env-secret')
    try:
        item = restored.connector.status()['items'][0]
        assert not item['enabled'] and item['url'] == 'ws://127.0.0.1:1/ws'
    finally:
        restored.close()


def test_managed_reverse_real_headers_echo_and_large_media_envelope(listener):
    async def scenario():
        complete = asyncio.get_running_loop().create_future()
        async def agent(socket):
            try:
                assert socket.request.headers['X-Self-ID'] == str(listener.bot_id)
                assert socket.request.headers['X-Client-Role'] == 'Universal'
                assert socket.request.headers['Authorization'] == 'Bearer synthetic-network-secret'
                assert (await until(socket, lambda item: item.get('meta_event_type') == 'lifecycle'))['sub_type'] == 'connect'
                await socket.send(json.dumps({'action':'get_status', 'params':{'large-envelope':'x'*(2*1024*1024)},'echo':{'trace':False}}))
                result = await until(socket, lambda item: 'retcode' in item)
                assert result['status'] == 'ok' and result['echo'] == {'trace':False}
                complete.set_result(True)
                await socket.wait_closed()
            except Exception as error:
                if not complete.done():
                    complete.set_exception(error)
        async with serve(agent, '127.0.0.1', 0, max_size=12*1024*1024) as server:
            url = f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws'
            result = await asyncio.to_thread(save, listener.connector, endpoint('ws_reverse',url=url))
            assert await asyncio.wait_for(complete,8)
            assert listener.connector.connected
            await asyncio.to_thread(listener.connector.change, {'operation':'toggle','id':result['items'][0]['id'],
                'revision':listener.connector.revision,'enabled':False})
            assert not listener.connector.connected
    asyncio.run(scenario())


@pytest.mark.parametrize('fields', [
    {'type':'unknown'}, {'enabled':'false'}, {'token':''}, {'port':True}, {'port':65536},
    {'host':'not-an-address'}, {'heartbeat_interval':.5}, {'reconnect_interval':0},
    {'type':'ws_reverse','url':'ws://user:secret@localhost/ws'},
    {'type':'ws_reverse','url':'ws://localhost/ws?access_token=secret'}, {'extra':True},
])
def test_reject_invalid_configuration_without_disrupting_existing(listener, fields):
    with pytest.raises(ChatError):
        save(listener.connector, endpoint(**fields))
    assert listener.connector.revision == 0 and listener.connector.status()['items'] == []


def test_management_api_auth_and_validation(tmp_path, monkeypatch):
    import os
    import threading
    from astrbot_ex.core.api_server import build_server
    monkeypatch.setenv('ASTRBOTEX_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('ASTREX_CHAT_ENABLED', '1')
    monkeypatch.setenv('ASTREX_CHAT_DEMO', '1')
    monkeypatch.setenv('ASTREX_CHAT_HOST', '127.0.0.1')
    monkeypatch.setenv('ASTREX_CHAT_PORT', '0')
    monkeypatch.delenv('ASTREX_CHAT_ONEBOT_REVERSE_URL', raising=False)
    server = build_server('127.0.0.1', 0, 20)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}/api/v1/ex/chat/onebot'
        headers = {'Authorization':'Bearer '+server.decision_management.credential_path.read_text().strip()}
        with httpx.Client(trust_env=False) as client:
            assert client.get(url).status_code == 401
            assert client.post(url, json={}).status_code == 401
            assert client.get(url, headers=headers).json()['items'] == []
            response = client.post(url, headers=headers, json={'operation':'save', 'revision':0, 'endpoint':endpoint()})
            assert response.status_code == 200, response.text
            assert 'synthetic-network-secret' not in response.text
            assert client.post(url, headers=headers, json={'operation':'save', 'revision':1,'endpoint':'not-a-map'}).status_code == 400
            assert client.post(url, headers=headers, content='x'*65537).status_code == 400
    finally:
        server.shutdown();server.server_close();thread.join(timeout=5)
