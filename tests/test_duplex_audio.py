import asyncio
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from astrbot_ex.core.audio.service import AudioService
from plugins.special.astrbotex_voice_duplex.lib.acoustic_echo import DuplexAec, SILENCE
from plugins.special.astrbotex_voice_duplex.lib.audio_devices import validate_selection


@pytest.mark.parametrize("timeout", [asyncio.TimeoutError, TimeoutError])
@pytest.mark.parametrize("cancel", [False, True])
def test_retry_timeouts_before_audio(monkeypatch, timeout, cancel):
    from astrbot_ex.core.audio import transport
    from plugins.special.astrbotex_voice_duplex.main import Plugin

    plugin = Plugin(SimpleNamespace(config={}))
    plugin._device = Mock(side_effect=AssertionError("device opened"))
    attempts = []

    async def unreachable(*args):
        attempts.append(plugin.state)
        raise timeout()

    def wait(delay):
        status = plugin.get_voice_status()
        assert status["attempt"] == len(attempts) and status["attempt_limit"] == 4
        assert status["retry_delay"] == delay and status["metrics"] == {}
        if cancel:
            plugin.stop.set()
        return plugin.stop.is_set()

    monkeypatch.setattr(transport, "stream", unreachable)
    monkeypatch.setattr(plugin.stop, "wait", Mock(side_effect=wait))
    plugin._run()
    assert attempts == ["connecting"] * (1 if cancel else 4)
    assert plugin.stop.wait.call_args_list == ([call(1)] if cancel else [call(1), call(2), call(4)])
    assert plugin.state == ("stopped" if cancel else "error")
    status = plugin.get_voice_status()
    assert status["attempt"] == (0 if cancel else 4)
    assert status["retry_delay"] == 0
    plugin._device.assert_not_called()


def test_stop_during_ready_handshake_does_not_open_device(monkeypatch):
    from astrbot_ex.core.audio import transport

    stopped = asyncio.Event()
    device = Mock(side_effect=AssertionError("device opened"))
    sock = AsyncMock()

    async def poll(_):
        stopped.set()
        return True

    sock.poll = poll
    sock.recv_multipart.return_value = [b'{"sid":"sid","type":"ready","v":1}']
    send = AsyncMock()

    @asynccontextmanager
    async def channel(endpoint):
        yield sock, "sid", send

    monkeypatch.setattr(transport, "_channel", channel)
    asyncio.run(transport.stream("offline", device, stopped, None, None))
    device.assert_not_called()
    assert send.await_args_list == [call("open"), call("close")]


class FakeAudio(DuplexAec):
    def __init__(self):
        import threading
        self.np = pytest.importorskip("numpy")
        self.running = threading.Event()
        self.output = self.processor = None
        self.delay_ms = None

    @contextmanager
    def capture_stream(self, callback, finished):
        self.callback = callback
        self.running.set()
        try:
            yield SimpleNamespace(latency=(0.01, 0.01))
        finally:
            self.running.clear()


def test_resample_fragment_cancel_and_dac_ack():
    clock = [0.]
    device = FakeAudio()
    with AudioService(device, lambda: clock[0]).open() as a:
        a.write(1, b"\x01\0" * 239)
        a.write(1, b"\x01\0" * 241)
        assert device.output.frames.get_nowait() == b"\x01\0" * 320
        a.finish(1)
        assert not a.played()
        clock[0] += 0.05
        assert a.played() == 1
        assert not a.write(1, SILENCE)
        a.write(2, SILENCE)
        a.interrupt(2)
        assert not a.write(2, SILENCE)
        assert a.played() is None
        a.write(3, SILENCE)
        a.finish(3)
        assert device.output.frames.qsize() == 1
    assert not device.running.is_set() and device.output is None


def test_aec_reference_and_overrun_fail_closed():
    device = FakeAudio()
    device.processor = SimpleNamespace(process=lambda near, far: near - far)
    with AudioService(device).open() as a:
        device.callback(b"\x03\0"*320, 320, None, None, (b"\x01\0"*320, 85))
        assert a.read() == b"\x02\0"*320
        assert device.processor.stream_delay_ms == 85
        for _ in range(11):
            device.callback(SILENCE, 320, None, None, (SILENCE, 85))
        with pytest.raises(RuntimeError, match="discontinuity"):
            a.read()


def test_real_webrtc_with_synthetic_delayed_echo():
    webrtc = pytest.importorskip("pywebrtc_audio")
    device = FakeAudio()
    np = device.np
    device.processor = webrtc.AudioProcessor(sample_rate=16000, echo_cancellation=True,
        noise_suppression=False, auto_gain_control=False)
    far = np.random.default_rng(100).integers(-6000, 6000, (300, 320), dtype=np.int16)
    recorded = []
    with AudioService(device).open() as service:
        for index, ref in enumerate(far):
            near = far[index - 3] // 2 if index >= 3 else np.zeros_like(ref)
            device.callback(near.tobytes(), 320, None, None, (ref.tobytes(), 60))
            recorded.append(np.frombuffer(service.read(), dtype='<i2'))
    before = np.mean((far[-53:-3].astype(float) / 2) ** 2)
    after = np.mean(np.asarray(recorded[-50:], dtype=float) ** 2)
    assert after < before / 10


def test_devices_check_shared_rate(monkeypatch):
    from plugins.special.astrbotex_voice_duplex.lib import audio_devices
    monkeypatch.setattr(audio_devices, "inventory", lambda backend: {})
    monkeypatch.setattr(audio_devices, "resolve", lambda *args: {"index": 1})
    rates = []
    check = lambda **kwargs: rates.append(kwargs["samplerate"])
    assert validate_selection(backend=SimpleNamespace(check_input_settings=check, check_output_settings=check))["ok"]
    assert rates == [16000, 16000]
