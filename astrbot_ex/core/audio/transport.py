"""EX half of duplex v1. One session per socket, no audio replay after disconnect."""
import asyncio
import json
import os
import re
import time
import uuid

import zmq.asyncio


async def stream(endpoint, device, stopped, controls, report):
    if not re.fullmatch(r"tcp://[A-Za-z0-9._-]+:[0-9]{1,5}", endpoint):
        raise ValueError("invalid_duplex_endpoint")
    sid = uuid.uuid4().hex
    with zmq.asyncio.Context() as ctx, ctx.socket(zmq.DEALER) as sock:
        sock.linger = 0
        sock.hwm = 64
        sock.maxmsgsize = 262144
        sock.immediate = 1
        sock.reconnect_ivl = -1
        secret = os.environ["ASTREX_DUPLEX_SECRET"].encode()
        sock.curve_publickey = zmq.curve_public(secret)
        sock.curve_secretkey = secret
        sock.curve_serverkey = os.environ["AEB_DUPLEX_PUBLIC"].encode()
        sock.connect(endpoint)

        async def send(kind, *data, **fields):
            header = json.dumps(dict(v=1, sid=sid, type=kind, **fields)).encode()
            await asyncio.wait_for(sock.send_multipart([header, *data]), 2 if kind == "open" else .25)

        await send("open")
        try:
            for _ in range(200):
                if stopped.is_set():
                    return
                if await sock.poll(100):
                    break
            else:
                raise TimeoutError("duplex_handshake")
            hello = json.loads((await sock.recv_multipart())[0])
            if hello.get("sid") != sid or hello.get("type") != "ready" or hello.get("v") != 1:
                raise ConnectionError(hello.get("type", "handshake_rejected"))
            with device().open() as audio:
                report("ready", hello)
                heartbeat = deadline = time.monotonic()
                while not stopped.is_set():
                    now = time.monotonic()
                    if now - deadline > 4:
                        raise TimeoutError("duplex_heartbeat")
                    if now >= heartbeat:
                        await send("ping")
                        heartbeat = now + 1
                    if not controls.empty():
                        command = controls.get_nowait()
                        if command["type"] == "interrupt":
                            audio.interrupt(audio.stream_id)
                            await send("interrupt")
                        elif command["type"] == "confirm":
                            await send("confirm", token=command["token"])
                    frame = audio.read()
                    if frame is not None:
                        await send("input", frame)
                    done = audio.played()
                    if done:
                        await send("played", stream=done)
                    if not await sock.poll(5):
                        continue
                    raw, *data = await sock.recv_multipart()
                    msg = json.loads(raw)
                    if msg.get("sid") != sid or msg.get("v") != 1:
                        continue
                    kind = msg["type"]
                    if kind == "pong":
                        deadline = now
                    elif kind == "output":
                        audio.write(msg["stream"], data[0])
                    elif kind == "finish":
                        audio.finish(msg["stream"])
                    elif kind == "flush":
                        audio.interrupt(msg["stream"])
                    elif kind == "closed":
                        raise ConnectionError("duplex_closed")
                    elif kind in ("transcript", "task", "proposal", "error"):
                        report(kind, msg)
        finally:
            try:
                await send("close")
            except (zmq.ZMQError, TimeoutError):
                pass
