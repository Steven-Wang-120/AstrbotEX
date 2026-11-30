"""Runtime-managed OneBot11 endpoints; management stays on the EX authenticated API."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from ..models import ChatError
from .actions import ActionDispatcher
from .transport import MAX_PACKET, ReverseConnector, socket_session

TYPES = ('ws_reverse', 'ws_server', 'http_server')


def write_private(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


class Checkpoints:
    def __init__(self, path):
        self.path, self.lock = path, threading.RLock()
        self.values = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}

    def read(self, key, initial):
        with self.lock:
            if key not in self.values:
                values = {**self.values, key: {'cursor': initial(), 'seq': -1}}
                write_private(self.path, values)
                self.values = values
            return self.values[key]['cursor']

    def acknowledge(self, key, event):
        with self.lock:
            if int(event['seq']) > self.values.get(key, {}).get('seq', -1):
                values = {**self.values, key: {'cursor': event['cursor'], 'seq': int(event['seq'])}}
                write_private(self.path, values)
                self.values = values


class Endpoint:
    def __init__(self, manager, config):
        self.manager, self.config = manager, config
        self.service, self.bot_id = manager.service, manager.bot_id()
        self.metrics = {'state': 'disabled', 'error': '', 'actions': 0, 'events': 0}
        self.clients = set()
        self.server = self.task = self.connector = self.sock = None

    def initial_cursor(self):
        if self.config['id'] == 'legacy-reverse':
            return self.service.bot_offset(self.bot_id)
        with self.service.repository.transaction() as db:
            seq = db.execute('SELECT COALESCE(MAX(seq),0) FROM events WHERE user_id=?', (self.bot_id,)).fetchone()[0]
        return self.service._cursor(self.bot_id, seq)

    def cursor(self):
        return self.manager.checkpoints.read(self.config['id'], self.initial_cursor)

    def acknowledge(self, event):
        self.manager.checkpoints.acknowledge(self.config['id'], event)

    def authorized(self, authorization, query):
        supplied = authorization[7:] if authorization and authorization.startswith('Bearer ') else query.get('access_token', [''])[0]
        return hmac.compare_digest(supplied.encode(), self.config['token'].encode())

    async def start(self):
        if not self.config['enabled']:
            return
        if self.bot_id is None:
            raise ChatError('bot_required', '请先在机器人身份中创建账号', 409)
        ActionDispatcher(self.service, self.bot_id)
        await asyncio.to_thread(self.cursor)
        if self.config['type'] == 'ws_reverse':
            self.connector = ReverseConnector(self.service, self.bot_id, self.config['url'], self.config['token'],
                heartbeat_interval=self.config['heartbeat_interval'], reconnect_interval=self.config['reconnect_interval'],
                cursor=self.cursor, acknowledge=self.acknowledge, metrics=self.metrics)
            self.task = asyncio.create_task(self.connector.run())
            self.metrics['state'] = 'connecting'
        elif self.config['type'] == 'ws_server':
            await self.start_websocket()
        else:
            await self.start_http()

    async def start_websocket(self):
        from websockets.asyncio.server import serve
        base = self.config.get('path', '/').rstrip('/')
        paths = {base or '/': 'universal', base + '/api': 'api', base + '/event': 'event'}
        async def authenticate(connection, request):
            parsed = urlsplit(request.path)
            if parsed.path not in paths:
                return connection.respond(404, 'Not found')
            if not self.authorized(request.headers.get('Authorization'), parse_qs(parsed.query)):
                return connection.respond(401, 'Unauthorized')

        async def handle(connection):
            self.clients.add(connection)
            self.metrics.update(state='connected', error='', connected_at=time.time())
            try:
                path = urlsplit(connection.request.path).path
                await socket_session(connection, self.service, self.bot_id, heartbeat=self.config['heartbeat_interval'],
                    cursor=self.cursor, acknowledge=self.acknowledge, metrics=self.metrics,
                    events=paths[path] != 'api', actions=paths[path] != 'event')
            except Exception:
                pass  # A closed client does not fault a listening endpoint.
            finally:
                self.clients.discard(connection)
                self.metrics['state'] = 'connected' if self.clients else 'listening'

        self.server = await serve(handle, self.config['host'], self.config['port'], process_request=authenticate,
                                  max_size=MAX_PACKET, max_queue=8, close_timeout=2)
        self.metrics['state'] = 'listening'

    async def start_http(self):
        import uvicorn
        from fastapi import FastAPI, Request
        from fastapi.responses import JSONResponse
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        dispatcher = ActionDispatcher(self.service, self.bot_id)

        async def invoke(request: Request):
            if not self.authorized(request.headers.get('authorization'), parse_qs(request.url.query)):
                return JSONResponse({'status': 'failed', 'retcode': 1401, 'data': None}, status_code=401)
            data = bytearray()
            async for part in request.stream():
                data.extend(part)
                if len(data) > MAX_PACKET:
                    return JSONResponse({'error': 'request_too_large'}, status_code=413)
            try:
                payload = json.loads(data) if data else {}
                if not isinstance(payload, dict):
                    raise ValueError()
            except (ValueError, UnicodeError):
                return JSONResponse({'status': 'failed', 'retcode': 1400, 'data': None, 'message': 'Invalid JSON'})
            action = request.path_params.get('action')
            if action:
                params = dict(request.query_params) if request.method == 'GET' else payload
                params.pop('access_token', None)
                payload = {'action': action, 'params': params}
            result = await asyncio.to_thread(dispatcher.dispatch, payload)
            self.metrics['actions'] += 1
            self.metrics['last_activity'] = time.time()
            return JSONResponse(result, headers={'Cache-Control': 'no-store'})

        # Request annotations must resolve in this module with postponed annotations.
        invoke.__annotations__['request'] = Request
        app.add_api_route('/', invoke, methods=['POST'])
        app.add_api_route('/{action}', invoke, methods=['GET', 'POST'])
        self.sock = socket.socket(socket.AF_INET6 if ':' in self.config['host'] else socket.AF_INET, socket.SOCK_STREAM)
        if os.name != 'nt':
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.config['host'], self.config['port']))
        self.sock.listen(128)
        self.server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, log_level='warning', timeout_graceful_shutdown=2))
        self.task = asyncio.create_task(self.server.serve(sockets=[self.sock]))
        for _ in range(150):
            if self.task.done():
                self.task.result()
                raise RuntimeError('HTTP endpoint stopped during startup')
            if self.server.started:
                self.metrics['state'] = 'listening'
                return
            await asyncio.sleep(.02)
        raise RuntimeError('HTTP endpoint startup timed out')

    async def close(self):
        if self.config['type'] == 'ws_server' and self.server:
            self.server.close()
            await self.server.wait_closed()
        elif self.config['type'] == 'http_server' and self.server:
            self.server.should_exit = True
            if self.task:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(self.task), 4)
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.task
        if self.sock:
            self.sock.close()
        self.metrics['state'] = 'disabled'

    def snapshot(self):
        return {**self.metrics, 'clients': len(self.clients) if self.config['type'] == 'ws_server'
                else int(bool(self.connector and self.connector.connected))}


class OneBotNetwork:
    def __init__(self, service, data_root: Path, bot_id, *, reverse_url=None, token=None):
        self.service, self.bot_id = service, bot_id
        self.path = data_root / 'chat/onebot-network.json'
        self.checkpoints = Checkpoints(data_root / 'chat/onebot-cursors.json')
        self.revision, self.configs = 0, []
        self.runtimes, self.loop, self.change_lock = {}, None, None
        self.guard = threading.RLock()
        self.source = 'saved' if self.path.exists() else 'environment'
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding='utf-8'))
            self.revision = saved['revision']
            self.configs = [self.validate(value) for value in saved['endpoints']]
        elif reverse_url:
            self.configs = [self.validate({'id': 'legacy-reverse', 'name': 'AstrBot', 'type': 'ws_reverse',
                'enabled': True, 'url': reverse_url, 'token': token, 'heartbeat_interval': 15, 'reconnect_interval': .5})]

    @staticmethod
    def validate(value, previous=None):
        fields = {'id', 'name', 'type', 'enabled', 'host', 'port', 'path', 'url', 'token', 'heartbeat_interval', 'reconnect_interval'}
        if not isinstance(value, dict) or set(value) - fields:
            raise ChatError('invalid_endpoint', '协议端字段无效')
        result = {'id': str(uuid4()), 'name': '', 'type': 'ws_reverse', 'enabled': True,
                  'host': '127.0.0.1', 'port': 3001, 'path': '/', 'url': '', 'token': '', 'heartbeat_interval': 15, 'reconnect_interval': 5}
        result.update(previous or {})
        result.update(value)
        if previous and not value.get('token'):
            result['token'] = previous['token']
        if not isinstance(result['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', result['id']):
            raise ChatError('invalid_endpoint', '协议端 ID 无效')
        if not isinstance(result['name'], str) or not 1 <= len(result['name'].strip()) <= 40:
            raise ChatError('invalid_endpoint', '名称须为 1 至 40 个字符')
        result['name'] = result['name'].strip()
        if result['type'] not in TYPES or type(result['enabled']) is not bool:
            raise ChatError('invalid_endpoint', '协议类型或启用状态无效')
        if not isinstance(result['token'], str) or not 1 <= len(result['token']) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in result['token']):
            raise ChatError('invalid_endpoint', '请设置 1 至 256 字符的访问令牌（不含空格）')
        for field, low, high in [('heartbeat_interval', 0, 3600), ('reconnect_interval', .2, 3600)]:
            number = result[field]
            if type(number) not in (int, float) or not low <= number <= high or (field == 'heartbeat_interval' and 0 < number < 1):
                raise ChatError('invalid_endpoint', '心跳或重连间隔无效')
        if result['type'] == 'ws_reverse':
            if not isinstance(result['url'], str) or len(result['url']) > 2048:
                raise ChatError('invalid_endpoint', '请输入 WebSocket 地址')
            try:
                parsed = urlsplit(result['url'])
                valid = parsed.scheme in {'ws', 'wss'} and parsed.hostname and not parsed.username and not parsed.password and not parsed.fragment and not parsed.query
                parsed.port
            except ValueError:
                valid = False
            if not valid:
                raise ChatError('invalid_endpoint', '地址须为 ws:// 或 wss://，令牌填写在独立字段')
        else:
            try:
                ipaddress.ip_address(result['host'])
            except (ValueError, TypeError):
                raise ChatError('invalid_endpoint', '监听地址须为 IPv4 或 IPv6 地址') from None
            if type(result['port']) is not int or not 1 <= result['port'] <= 65535:
                raise ChatError('invalid_endpoint', '端口须为 1 至 65535')
        if not isinstance(result['path'], str) or not re.fullmatch(r'/[A-Za-z0-9/_-]{0,255}', result['path']):
            raise ChatError('invalid_endpoint', '握手路径须以 / 开头，仅使用字母、数字、下划线、短横线和 /')
        result['path'] = result['path'].rstrip('/') or '/'
        return result

    @property
    def connected(self):
        return any(value.snapshot()['clients'] for value in list(self.runtimes.values()))

    def status(self):
        with self.guard:
            items = []
            for value in self.configs:
                public = {key: val for key, val in value.items() if key != 'token'}
                runtime = self.runtimes.get(value['id'])
                public.update(token_configured=bool(value['token']), runtime=runtime.snapshot() if runtime else {'state': 'disabled', 'clients': 0, 'actions': 0, 'events': 0, 'error': ''})
                items.append(public)
            return {'revision': self.revision, 'bot_id': str(self.bot_id()) if self.bot_id() else None,
                    'running': self.loop is not None, 'source': self.source, 'types': list(TYPES), 'items': items}

    async def run(self):
        self.loop, self.change_lock = asyncio.get_running_loop(), asyncio.Lock()
        try:
            for value in self.configs:
                runtime = Endpoint(self, value)
                self.runtimes[value['id']] = runtime
                try:
                    await runtime.start()
                except Exception as exc:
                    await runtime.close()
                    runtime.metrics.update(state='error', error=exc.message if isinstance(exc, ChatError) else type(exc).__name__)
            await asyncio.Future()
        finally:
            self.loop = None
            for runtime in list(self.runtimes.values()):
                await runtime.close()
            self.runtimes.clear()

    def change(self, body):
        if self.loop is None:
            raise ChatError('onebot_unavailable', '协议服务尚未启动', 503)
        return asyncio.run_coroutine_threadsafe(self.apply(body), self.loop).result(timeout=20)

    async def apply(self, body):
        async with self.change_lock:
            if not isinstance(body, dict):
                raise ChatError('invalid_request', '协议端操作无效')
            operation = body.get('operation')
            allowed = {'save': {'operation', 'revision', 'endpoint'}, 'remove': {'operation', 'revision', 'id'},
                       'restart': {'operation', 'revision', 'id'}, 'toggle': {'operation', 'revision', 'id', 'enabled'}}
            if operation not in allowed or set(body) != allowed[operation]:
                raise ChatError('invalid_request', '协议端操作无效')
            if type(body['revision']) is not int or body['revision'] != self.revision:
                raise ChatError('revision_conflict', '配置已更新，请刷新后重试', 409)
            if operation == 'save' and not isinstance(body['endpoint'], dict):
                raise ChatError('invalid_endpoint', '协议端字段无效')
            key = body.get('id') or (body.get('endpoint') or {}).get('id')
            previous = next((item for item in self.configs if item['id'] == key), None)
            if operation != 'save' and previous is None:
                raise ChatError('not_found', '协议端不存在', 404)
            if operation == 'save':
                if key and previous is None:
                    raise ChatError('not_found', '协议端不存在', 404)
                candidate = self.validate(body['endpoint'], previous)
            elif operation == 'toggle':
                candidate = self.validate({'enabled': body['enabled']}, previous)
            elif operation == 'restart':
                candidate = previous.copy()
            else:
                candidate = None
            if candidate:
                key = candidate['id']
                if any(item['id'] != key and item['name'] == candidate['name'] for item in self.configs):
                    raise ChatError('duplicate_name', '协议端名称已存在', 409)
                if not previous and len(self.configs) >= 16:
                    raise ChatError('endpoint_limit', '最多配置 16 个协议端')
                if candidate['enabled'] and self.bot_id() is None:
                    raise ChatError('bot_required', '请先在机器人身份中创建账号', 409)
            old = self.runtimes.get(key)
            if old:
                await old.close()
            runtime = Endpoint(self, candidate) if candidate else None
            configs = [item for item in self.configs if item['id'] != key]
            if candidate:
                # Preserve list order on edit.
                configs = [candidate if item['id'] == key else item for item in self.configs] if previous else [*configs, candidate]
            try:
                if runtime:
                    await runtime.start()
                write_private(self.path, {'revision': self.revision + 1, 'endpoints': configs})
            except Exception as exc:
                if runtime:
                    await runtime.close()
                if previous:
                    restored = Endpoint(self, previous)
                    self.runtimes[key] = restored
                    try:
                        await restored.start()
                    except Exception:
                        restored.metrics.update(state='error', error='恢复协议端失败，请重启')
                if isinstance(exc, ChatError):
                    raise
                raise ChatError('endpoint_start_failed', '协议端启动或保存失败，请检查地址、端口占用与文件权限', 409) from None
            with self.guard:
                self.configs, self.revision, self.source = configs, self.revision + 1, 'saved'
                if runtime:
                    self.runtimes[key] = runtime
                else:
                    self.runtimes.pop(key, None)
            return self.status()
