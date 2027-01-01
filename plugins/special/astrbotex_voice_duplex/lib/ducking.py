"""Playback-only ducking. The capture consumer owns detection, the DAC owns gain."""
import numpy as np

FRAME = 320
FLOOR = 0.125
STEP = (1.0 - FLOOR) / 4
# Prepared before PortAudio starts. No VAD, locks or ramp construction in its callback.
_LEVELS = [FLOOR + i * STEP for i in range(5)]
_RAMPS = {(x, y): np.linspace(x, y, FRAME) for x in _LEVELS for y in _LEVELS}


class Duck:
    def __init__(self, detector):
        self.detector = detector
        self.run = self.hold = 0
        self.gain = 1.0

    def observe(self, near, *, playing=False):
        probability = self.detector.process(near)
        voiced = probability >= .6 and np.mean(near.astype(float) ** 2) >= 128 ** 2
        self.run = min(2, self.run + 1) if voiced else 0
        # Bridge gaps within a spoken interruption while the old queue is live.
        # Do not apply that longer hold to the next answer after a flush.
        if not playing:
            self.hold = min(self.hold, 12)
        self.hold = (50 if playing else 12) if self.run == 2 else max(0, self.hold - 1)

    def render(self, pcm):
        target = FLOOR if self.hold else min(1., self.gain + STEP)
        if target == self.gain == 1.:
            return pcm
        ramp = _RAMPS[self.gain, target]
        self.gain = target
        return np.rint(pcm * ramp).astype("<i2")
