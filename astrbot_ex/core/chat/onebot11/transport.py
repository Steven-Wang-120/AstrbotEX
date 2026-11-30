"""OneBot11 socket sessions, with independent delivery checkpoints per endpoint."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import time
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from .actions import ActionDispatcher

logger = logging.getLogger(__name__)
MAX_PACKET = 12 * 1024 * 1024


async def socket_session(socket, service, bot_id, *, heartbeat=15, cursor=None, acknowledge=None,
                         metrics=None, events=True, actions=True):
    dispatcher = ActionDispatcher(service, bot_id)
    lock = asyncio.Lock()
    metrics = metrics if metrics is not None else {}

    async def send(value):
        async with lock:
            await asyncio.wait_for(socket.send(json.dumps(value, ensure_ascii=False)), 5)
        metrics['last_activity'] = time.time()

    async def receive():
        async for raw in socket:
            if not actions:
                continue
            try:
                request = json.loads(raw)
            except (ValueError, UnicodeError):
                await send({'status': 'failed', 'retcode': 1400, 'data': None, 'message': 'Invalid JSON'})
                continue
            await send(await asyncio.to_thread(dispatcher.dispatch, request))
            metrics['actions'] = metrics.get('actions', 0) + 1

    async def publish():
        after = await asyncio.to_thread(cursor or (lambda: service.bot_offset(bot_id)))
        while True:
            batch = await asyncio.to_thread(service.sync, bot_id, after)
            for event in batch['events']:
                outgoing = await asyncio.to_thread(dispatcher.event, event)
                if outgoing:
                    await send(outgoing)
                    metrics['events'] = metrics.get('events', 0) + 1
                if acknowledge:
                    await asyncio.to_thread(acknowledge, event)
                else:
                    await asyncio.to_thread(service.acknowledge_bot_event, bot_id, int(event['seq']))
            after = batch['next_cursor']
            await asyncio.sleep(.05 if batch['has_more'] else .25)

    async def heartbeat_loop():
        while True:
            await asyncio.sleep(heartbeat)
            await send({'time': int(time.time()), 'self_id': bot_id, 'post_type': 'meta_event',
                        'meta_event_type': 'heartbeat', 'status': {'online': True, 'good': True},
                        'interval': int(heartbeat * 1000)})

    if events:
        await send({'time': int(time.time()), 'self_id': bot_id, 'post_type': 'meta_event',
                    'meta_event_type': 'lifecycle', 'sub_type': 'connect'})
    tasks = [asyncio.create_task(receive())]
    if events:
        tasks.append(asyncio.create_task(publish()))
        if heartbeat > 0:
            tasks.append(asyncio.create_task(heartbeat_loop()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task


class ReverseConnector:
    def __init__(self, service, bot_id: int, url: str, access_token: str, *, heartbeat_interval=15,
                 reconnect_interval=.5, cursor=None, acknowledge=None, metrics=None):
        parsed = urlsplit(url)
        if parsed.scheme not in {'ws', 'wss'} or not parsed.hostname or parsed.username or parsed.password or not access_token:
            raise ValueError('Invalid OneBot reverse connection')
        self.service, self.bot_id, self.url, self._token = service, bot_id, url, access_token
        self.dispatcher = ActionDispatcher(service, bot_id)
        self.connected = False
        self.heartbeat, self.reconnect = heartbeat_interval, reconnect_interval
        self.cursor, self.acknowledge = cursor, acknowledge
        self.metrics = metrics if metrics is not None else {}

    async def run(self):
        delay = self.reconnect
        while True:
            self.metrics['state'] = 'connecting'
            try:
                async with connect(self.url, additional_headers={'X-Self-ID': str(self.bot_id), 'X-Client-Role': 'Universal',
                                   'Authorization': 'Bearer ' + self._token}, open_timeout=10,
                                   max_size=MAX_PACKET, max_queue=8, proxy=None) as socket:
                    self.connected = True
                    self.metrics.update(state='connected', error='', connected_at=time.time())
                    delay = self.reconnect
                    await socket_session(socket, self.service, self.bot_id, heartbeat=self.heartbeat,
                                         cursor=self.cursor, acknowledge=self.acknowledge, metrics=self.metrics)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Exception strings may include a URL or a peer-supplied body.
                self.metrics.update(state='reconnecting', error=type(exc).__name__)
                logger.warning('OneBot reverse connection unavailable; retrying')
            finally:
                self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, max(15, self.reconnect))
