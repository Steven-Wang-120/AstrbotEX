"""One consumer owns a stream. The hardware callback only copies bounded frames."""
from __future__ import annotations

import queue
import threading
import time
from contextlib import contextmanager
from typing import Protocol

FRAME_BYTES = 640  # mono PCM16, 16 kHz, 20 ms
OUTPUT_RATE = 24000


class AudioBackend(Protocol):
    def capture_stream(self, callback, finished): ...
    def process(self, microphone, reference) -> bytes: ...
    def output_stream(self, **settings): ...


class AudioService:
    def __init__(self, backend: AudioBackend, clock=time.monotonic):
        self.backend = backend
        self.clock = clock
        self.capture = queue.Queue(maxsize=10)
        self.fault = threading.Event()
        self.output = None
        self.stream_id = 0
        self.closed_through = 0
        self.draining = False
        self.drain_after = None
        self.latency = 0.0

    def _capture(self, data, frames, timing, status, reference):
        if status or len(data) != FRAME_BYTES or frames != FRAME_BYTES // 2:
            self.fault.set()
            return
        try:
            self.capture.put_nowait((bytes(data), reference))
        except queue.Full:
            self.fault.set()  # never splice a gap into a possible command

    @contextmanager
    def open(self):
        with self.backend.capture_stream(self._capture, self.fault.set) as device:
            self.latency = max(0.0, float(device.latency[1]))
            try:
                yield self
            finally:
                self.interrupt(self.stream_id)

    @property
    def near_speech(self):
        return getattr(self.backend, "near_speech", None)

    def read(self):
        if self.fault.is_set():
            raise RuntimeError("capture_discontinuity")
        try:
            frame, reference = self.capture.get_nowait()
        except queue.Empty:
            return None
        result = self.backend.process(frame, reference)
        if len(result) != FRAME_BYTES:
            raise RuntimeError("invalid_audio_frame")
        return result

    def write(self, stream_id, data):
        if stream_id <= self.closed_through or stream_id < self.stream_id:
            return False
        if not data or len(data) % 2:
            raise ValueError("invalid_output_pcm")
        if stream_id > self.stream_id:
            self.interrupt(self.stream_id)
            self.stream_id = stream_id
            self.output = self.backend.output_stream(samplerate=OUTPUT_RATE, channels=1, dtype="int16")
            self.output.start()
        if self.draining or self.output is None:
            return False
        self.output.write(data)
        return True

    def interrupt(self, through):
        self.closed_through = max(self.closed_through, through)
        if self.stream_id <= through and self.output is not None:
            self.output.abort()
            self.output = None
            self.draining = False
            self.drain_after = None

    def finish(self, stream_id):
        if stream_id == self.stream_id and self.output and not self.draining:
            self.output.flush()
            self.draining = True

    def played(self):
        # Wait for the callback to consume the final samples and the DAC latency.
        if self.draining and self.output and self.output.empty():
            if self.drain_after is None:
                self.drain_after = self.clock() + self.latency + 0.02
            if self.clock() >= self.drain_after:
                self.output.close()
                self.output = None
                self.draining = False
                self.drain_after = None
                self.closed_through = self.stream_id
                return self.stream_id
        return None
