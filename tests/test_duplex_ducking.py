"""Exercise the production callback with a virtual stream. No hardware is opened."""
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrbot_ex.core.audio.service import AudioService
from plugins.special.astrbotex_voice_duplex.lib.acoustic_echo import DuplexAec, SILENCE

np = pytest.importorskip("numpy")
pytest.importorskip("pywebrtc_audio")


def test_callback_applies_gain_after_queue_and_before_aec_reference(monkeypatch):
    @contextmanager
    def raw(**kw):
        yield SimpleNamespace(latency=(.02, .02), callback=kw["callback"])

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawStream=raw))
    device = DuplexAec(None, None)
    device.processor = Mock()
    clean = np.full(320, 600, dtype="<i2")
    device.processor.process.return_value = clean
    device.duck.detector = Mock()
    device.duck.detector.process.return_value = .9
    timing = SimpleNamespace(inputBufferAdcTime=1., outputBufferDacTime=1.06)
    status = SimpleNamespace(input_overflow=False, input_underflow=False)
    service = AudioService(device)
    with device.capture_stream(service._capture, service.fault.set) as virtual:
        def tick():
            out = bytearray(640)
            virtual.callback(SILENCE, out, 320, timing, status)
            assert service.read() == clean.tobytes()
            assert device.processor.process.call_args.args[1].tobytes() == out
            assert np.array_equal(device.duck.detector.process.call_args.args[0], clean)
            return np.frombuffer(out, dtype="<i2")
        # The frames are already queued before any speech is detected.
        service.write(1, np.full(480 * 6, 8000, dtype="<i2").tobytes())
        assert (tick() == 8000).all()
        assert service.near_speech is False
        assert (tick() == 8000).all()
        assert service.near_speech is True
        ramp = tick()
        assert (ramp[0], ramp[-1]) == (8000, 1000)
        assert (tick() == 1000).all()
        assert service.played() is None and service.output is not None
        service.interrupt(1)
        assert (tick() == 0).all()
        assert not service.write(1, SILENCE)


@pytest.mark.parametrize("aec,ducking", [(False, False), (False, True), (True, False)])
def test_bypass_preserves_pcm(aec, ducking):
    device = DuplexAec(None, None, aec=aec, ducking=ducking)
    assert device.duck is None
    device.running.set()
    pcm = np.full(480, 7000, dtype="<i2").tobytes()
    service = AudioService(device)
    assert service.near_speech is None
    service.write(1, pcm)
    assert device.playback_frame() == pcm[:640]
    service.interrupt(1)


def test_flush_racing_with_gain_never_revives_detached_frame():
    device = DuplexAec(None, None)
    device.running.set()
    service = AudioService(device)
    service.write(1, b"\x04\0" * 480)
    def render(pcm):
        service.interrupt(1)
        return pcm
    device.duck.render = render
    assert device.playback_frame() == SILENCE
