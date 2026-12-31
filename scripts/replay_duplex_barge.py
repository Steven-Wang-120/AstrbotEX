"""Offline playback-gain experiment on verify_duplex_barge.py stereo captures."""
import argparse
import json
import sys
import wave
from collections import deque
from pathlib import Path

import numpy as np

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.special.astrbotex_voice_duplex.lib.ducking import Duck, FLOOR, FRAME

RATE = 16000


def load(path):
    with wave.open(str(path), "rb") as f:
        count = f.getnframes()
        if (f.getnchannels(), f.getframerate(), f.getsampwidth()) != (2, RATE, 2):
            raise ValueError("expected stereo PCM16 at 16 kHz")
        if not count or count % FRAME or count > 16 * RATE:
            raise ValueError("expected at most 16 seconds of whole 20 ms frames")
        data = f.readframes(count)
        if len(data) != count * 4:
            raise ValueError("truncated audio")
    return np.frombuffer(data, dtype="<i2").reshape(-1, FRAME, 2)


def simulate(frames, after_ms, condition):
    from pywebrtc_audio import AudioProcessor, VoiceDetector

    # The left channel remains ground truth, never fed into the output gain directly.
    speech = np.max(np.abs(frames[:, :, 0].astype(int)), axis=1) >= 256
    start = next((i for i, active in enumerate(speech) if active and i * 20 >= after_ms), None)
    if start is None:
        raise ValueError("no second utterance found")
    gate = Duck(VoiceDetector(sample_rate=RATE))
    delay = deque([np.zeros(FRAME)] * 3)
    canceller = None
    if condition in ("double", "echo"):
        canceller = AudioProcessor(sample_rate=RATE, echo_cancellation=True,
                                   noise_suppression=False, auto_gain_control=False)
        canceller.stream_delay_ms = 60
    rng = np.random.default_rng(42)
    mixed = frames.copy()
    gains = []
    for i, block in enumerate(frames):
        # The stereo slice has a four-byte stride. AEC needs contiguous mono PCM
        # even when the unity-gain fast path returns the same array.
        played = gate.render(block[:, 1].copy())
        mixed[i, :, 1] = played
        gains.append(gate.gain)
        near = block[:, 0].copy()
        if condition != "clean":
            source = near if condition == "double" else 0.
            mic = source + .35 * delay.popleft() + rng.normal(0, 30, FRAME)
            delay.append(played)
            near = np.clip(mic, -32768, 32767).astype("<i2")
            if canceller:
                near = canceller.process(near, played)
        gate.observe(near, playing=bool(np.any(block[:, 1])))
    gains = np.array(gains)
    active = np.max(np.abs(frames[:, :, 1].astype(int)), axis=1) >= 256
    if condition in ("echo", "bypass"):
        return {"false_duck_ms": int(np.sum(active & (gains < 1))) * 20}, mixed
    # Measure onset to full attenuation. Never credit a pre-existing low gain.
    end = int(np.flatnonzero(speech)[-1]) + 1
    hit = next((i for i in range(start, end) if gains[i] == FLOOR), None)
    lag = (hit + 1 - start) * 20 if hit is not None and gains[start] == 1. else None
    overlap = active & speech
    before = np.sum(frames[overlap, :, 1].astype(float) ** 2)
    after = np.sum(mixed[overlap, :, 1].astype(float) ** 2)
    return {"full_duck_ms": lag, "overlap_ms": int(overlap.sum()) * 20,
            "overlap_db": round(float(10 * np.log10(after / before)), 1) if before and after else None,
            "pre_duck_ms": int(np.sum(active[:start] & (gains[:start] < 1))) * 20,
            "post_duck_ms": int(np.sum(active[end:] & (gains[end:] < 1))) * 20}, mixed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav", type=Path)
    parser.add_argument("--after-ms", type=int, required=True, help="End of the first injected WAV")
    parser.add_argument("--output", type=Path, help="New stereo WAV for the clean condition")
    args = parser.parse_args()
    frames = load(args.wav)
    if args.after_ms <= 0 or args.after_ms >= len(frames) * 20:
        parser.error("first clip duration must be inside this recording")
    result = {}
    for condition in ("clean", "double", "echo", "bypass"):
        result[condition], mixed = simulate(frames, args.after_ms, condition)
        if args.output and condition == "clean":
            with args.output.open("xb") as raw, wave.open(raw, "wb") as wav:
                wav.setparams((2, 2, RATE, 0, "NONE", ""))
                wav.writeframes(mixed.tobytes())
    print(json.dumps(result))


if __name__ == "__main__":
    main()
