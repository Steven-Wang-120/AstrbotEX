import wave
from unittest.mock import Mock

import pytest

np = pytest.importorskip("numpy")

from scripts.replay_duplex_barge import Duck, FRAME, FLOOR, load, simulate


def test_sustained_near_speech_ducks_next_frame_then_recovers():
    voice = np.full(FRAME, 800, dtype="<i2")
    silence = np.zeros_like(voice)
    gate = Duck(Mock(process=Mock(return_value=.95)))
    for frame in (voice, silence, voice, voice):
        assert np.array_equal(gate.render(voice), voice)
        gate.observe(frame)
    faded = gate.render(voice)
    assert faded[0] == 800 and faded[-1] == 800 * FLOOR
    assert (np.diff(faded) <= 0).all()
    for _ in range(16):
        gate.observe(silence)
        gate.render(voice)
    assert np.array_equal(gate.render(voice), voice)


def test_loud_but_unvoiced_signal_does_not_duck():
    gate = Duck(Mock(process=Mock(return_value=.1)))
    for _ in range(24):
        gate.observe(np.full(FRAME, 8000, dtype="<i2"))
        assert gate.hold == 0


def test_short_pause_does_not_restore_old_queue_or_hide_next_reply():
    voice = np.full(FRAME, 800, dtype="<i2")
    quiet = np.zeros_like(voice)
    gate = Duck(Mock(process=Mock(return_value=.95)))
    for _ in range(2):
        gate.observe(voice, playing=True)
    for _ in range(43):
        assert gate.render(voice)[-1] == 100
        gate.observe(quiet, playing=True)
    for _ in range(55):
        gate.observe(quiet, playing=True)
        gate.render(voice)
    assert gate.gain == 1.
    for _ in range(2):
        gate.observe(voice, playing=True)
    gate.render(voice)
    for _ in range(16):
        gate.observe(quiet, playing=False)
        gate.render(quiet)
    assert np.array_equal(gate.render(voice), voice)


def test_replay_preserves_input_and_only_writes_playback(tmp_path):
    pytest.importorskip("pywebrtc_audio")
    path = tmp_path / "fixture.wav"
    frames = np.zeros((100, FRAME, 2), dtype="<i2")
    frames[20:45, :, 0] = 800
    frames[15:80, :, 1] = 2000
    with wave.open(str(path), "wb") as w:
        w.setparams((2, 2, 16000, 0, "NONE", ""))
        w.writeframes(frames.tobytes())
    capture = load(path)
    for condition in ("clean", "double", "echo", "bypass"):
        stats, mixed = simulate(capture, 200, condition)
        assert np.array_equal(frames, capture)
        assert np.array_equal(mixed[:, :, 0], capture[:, :, 0])
        assert (mixed[:, :, 1] <= frames[:, :, 1]).all()
        if condition in ("clean", "double"):
            assert stats["overlap_ms"] == 500
    with pytest.raises(ValueError, match="no second utterance"):
        simulate(capture, 1100, "clean")


def test_stereo_replay_supplies_contiguous_mono_reference(monkeypatch):
    webrtc = pytest.importorskip("pywebrtc_audio")
    frames = np.zeros((20, FRAME, 2), dtype="<i2")
    frames[5:10, :, 0] = 800
    frames[:, :, 1] = 2000
    def process(near, far):
        assert far.flags.c_contiguous and (far == 2000).all()
        return np.zeros_like(near)
    monkeypatch.setattr(webrtc, "AudioProcessor", Mock(return_value=Mock(process=process)))
    simulate(frames, 40, "echo")
