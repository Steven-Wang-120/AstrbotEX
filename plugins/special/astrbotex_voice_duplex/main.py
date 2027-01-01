"""Optional EX voice backend. Activation never implicitly opens a microphone."""
import asyncio
import queue
import threading
import time
from collections import deque

from astrbot_ex.core.audio.service import AudioService
from .lib.audio_devices import request, require_selection

ID = "astrbotex_voice_duplex"
RETRY_DELAYS = (1, 2, 4, 0)


class Plugin:
    def __init__(self, context):
        self.context = context
        self.config = dict(context.config or {})
        self.active = False
        self.thread = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.events = deque(maxlen=80)
        self.sequence = 0
        self.state = "stopped"
        self.attempt = self.retry_delay = 0
        self.error = self.proposal = self.task = None
        self.metrics = {}
        self.controls = queue.Queue(8)

    def on_load(self):
        pass

    def on_runtime_start(self):
        self.active = True

    def on_runtime_stop(self, reason="runtime stopped"):
        self.active = False
        self.set_streaming(False)

    on_unload = on_disable = on_runtime_stop

    def query_audio_devices(self, payload):
        if self.thread and self.thread.is_alive():
            raise ValueError("请先停止双工语音")
        return request(payload)

    def probe_bridge(self):
        # Use the saved address and an independent CURVE socket, even when a
        # voice session exists. Never touch the worker or the device factory.
        from astrbot_ex.core.audio.transport import probe
        endpoint = self.config.get("duplex_endpoint", "tcp://127.0.0.1:8775")
        try:
            return asyncio.run(probe(endpoint))
        except KeyError:
            raise ValueError("请检查 EX 私钥和 A.E.B 公钥配置") from None
        except Exception:
            raise ValueError("未收到有效握手，请检查地址、密钥、监听状态及双端版本") from None

    def _device(self):
        from .lib.acoustic_echo import DuplexAec
        devices = require_selection(self.config.get("input_device"), self.config.get("output_device"))
        return AudioService(DuplexAec(*devices, aec=self.config.get("aec_enabled", True) is True,
                                      ducking=self.config.get("ducking_enabled", True) is True))

    def _report(self, kind, msg):
        with self.lock:
            if kind == "ready":
                self.error = None
                self.metrics = {"model_state": msg.get("model_state", "unknown")}
                self.state = "connected"
            elif kind == "metrics":
                self.metrics = msg
            elif kind == "proposal":
                self.proposal = ({key: msg.get(key) for key in ("token", "operation", "robot", "target", "text")}
                                 if msg.get("token") else None)
            elif kind == "task":
                self.task = {key: msg.get(key) for key in
                             ("task_id", "step", "status", "verified", "seq", "completed", "total")}
            elif kind == "transcript":
                payload = {"role": msg["role"], "text": msg["text"]}
                if msg["role"] == "assistant" and msg.get("source") == "task":
                    payload["source"] = "task"
                self.sequence += 1
                self.events.append(dict(type=kind, id=self.sequence, payload=payload, timestamp=time.time()))
        if kind == "transcript":
            self.context.topic_bus.publish_payload(ID + ".transcript", timestamp=time.time(),
                                                   source=ID, payload=payload)

    def _run(self):
        try:
            from astrbot_ex.core.audio.transport import stream
            endpoint = self.config.get("duplex_endpoint", "tcp://127.0.0.1:8775")
            for attempt, delay in enumerate(RETRY_DELAYS, 1):
                if self.stop.is_set():
                    return
                with self.lock:
                    self.state = "connecting"
                    self.attempt, self.retry_delay = attempt, 0
                    self.controls = queue.Queue(8)
                try:
                    asyncio.run(stream(endpoint, self._device, self.stop, self.controls, self._report))
                    return
                except (asyncio.TimeoutError, TimeoutError, ConnectionError) as exc:
                    with self.lock:
                        self.state = "retrying" if delay else "error"
                        self.retry_delay = delay
                        self.error = type(exc).__name__ + " " + str(exc)[:64]
                        self.proposal = self.task = None
                    if not delay or self.stop.wait(delay):
                        return
        except Exception as exc:
            with self.lock:
                self.state = "error"
                self.error = type(exc).__name__
                if isinstance(exc, (ModuleNotFoundError, KeyError)):
                    self.error += " " + str(exc)[:80]
        finally:
            with self.lock:
                self.proposal = self.task = None
                if self.stop.is_set():
                    self.state = "stopped"

    def set_streaming(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled 必须为布尔值")
        if enabled:
            if not self.active:
                raise ValueError("请先启动 EX 运行时")
            if self.thread and self.thread.is_alive():
                return
            self.stop.clear()
            self.error = None
            self.thread = threading.Thread(target=self._run, name="EX-duplex", daemon=True)
            self.thread.start()
        else:
            self.stop.set()
            if self.thread:
                self.thread.join(4)
                if self.thread.is_alive():
                    raise TimeoutError("设备仍在释放中")
            self.state = "stopped"

    def voice_control(self, action, token=None):
        with self.lock:
            if self.state != "connected" or action not in ("interrupt", "confirm"):
                raise ValueError("双工会话不可用")
            if action == "confirm" and (not self.proposal or token != self.proposal["token"]):
                raise ValueError("提议已失效")
            if self.controls.full():
                raise ValueError("控制队列忙")
            self.controls.put_nowait({"type": action, "token": token})
            self.proposal = None

    def get_voice_status(self):
        with self.lock:
            running = bool(self.thread and self.thread.is_alive())
            return dict(state=self.state, runtime_active=self.active, worker_running=running,
                        streaming_enabled=running, last_error=self.error, events=list(self.events),
                        attempt=self.attempt if self.state != "stopped" else 0,
                        attempt_limit=len(RETRY_DELAYS),
                        retry_delay=self.retry_delay if self.state == "retrying" else 0,
                        proposal=self.proposal, task=self.task,
                        metrics=dict(self.metrics) if self.state == "connected" else {})

    get_status = get_voice_status
