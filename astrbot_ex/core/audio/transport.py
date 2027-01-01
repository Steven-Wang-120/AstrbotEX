"""EX half of duplex v1. One session per socket, no audio replay after disconnect."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
import re
import time
import uuid

import zmq.asyncio


@asynccontextmanager
async def _channel(endpoint):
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
            await asyncio.wait_for(sock.send_multipart([header, *data]), 2 if kind in ("open", "probe") else .25)

        yield sock, sid, send


def _model_state(msg):
    state = msg.get("model_state")
    return state if state in ("online", "connecting") else "unknown"


async def probe(endpoint):
    """One authenticated round trip. This path cannot send open, audio or control."""
    start = time.monotonic()
    async with _channel(endpoint) as (sock, sid, send):
        await send("probe")
        parts = await asyncio.wait_for(sock.recv_multipart(), 2)
        if len(parts) != 1:
            raise ConnectionError("invalid_duplex_probe")
        msg = json.loads(parts[0])
        if (not isinstance(msg, dict) or msg.get("type") != "probe_ack"
                or msg.get("sid") != sid or msg.get("v") != 1):
            raise ConnectionError("invalid_duplex_probe")
        return {"model_state": _model_state(msg), "rtt_ms": round((time.monotonic() - start) * 1000)}


async def stream(endpoint, device, stopped, controls, report):
    async with _channel(endpoint) as (sock, sid, send):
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
            # A stop can arrive while poll() is awaiting the final handshake.
            if stopped.is_set():
                return
            with device().open() as audio:
                report("ready", hello)
                uploaded = received = 0
                transcript_at = None
                first_audio_ms = None
                heartbeat = deadline = time.monotonic()
                ping_at = rtt_ms = None
                model_state = _model_state(hello)
                while not stopped.is_set():
                    now = time.monotonic()
                    if now - deadline > 4:
                        raise TimeoutError("duplex_heartbeat")
                    if now >= heartbeat:
                        report("metrics", {"input_ms": uploaded * 20, "output_ms": received // 48,
                                           "first_audio_ms": first_audio_ms,
                                           "model_state": model_state, "rtt_ms": rtt_ms})
                        if ping_at is None:
                            ping_at = time.monotonic()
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
                        # Optional capture-side evidence, never an authorization or stop command.
                        active = getattr(audio, "near_speech", None)
                        await send("input", frame, **({"near_speech": active} if type(active) is bool else {}))
                        uploaded += 1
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
                        deadline = time.monotonic()
                        if ping_at is not None:
                            rtt_ms = round((deadline - ping_at) * 1000)
                            ping_at = None
                        model_state = _model_state(msg)
                    elif kind == "output":
                        if audio.write(msg["stream"], data[0]):
                            received += len(data[0])
                            if transcript_at is not None:
                                first_audio_ms = round((time.monotonic() - transcript_at) * 1000)
                                transcript_at = None
                    elif kind == "finish":
                        audio.finish(msg["stream"])
                    elif kind == "flush":
                        audio.interrupt(msg["stream"])
                        transcript_at = None
                        report("proposal", {"token": ""})
                    elif kind == "closed":
                        raise ConnectionError("duplex_closed")
                    elif kind in ("transcript", "task", "proposal", "error"):
                        if kind == "transcript" and msg.get("role") == "user":
                            transcript_at = time.monotonic()
                        report(kind, msg)
        finally:
            try:
                await send("close")
            except (zmq.ZMQError, asyncio.TimeoutError, TimeoutError):
                pass
