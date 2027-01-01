"""WebRTC AEC on the same PortAudio stream that records and plays audio."""
from contextlib import contextmanager
import queue
import threading

RATE = 16000
FRAME_SAMPLES = 320
SILENCE = bytes(FRAME_SAMPLES * 2)


class DuplexAec:
    duck = None

    def __init__(self, input_device, output_device, *, aec=True, ducking=True):
        import numpy as np

        self.np = np
        self.devices = (input_device, output_device)
        self.processor = None
        if aec:
            from pywebrtc_audio import AudioProcessor
            self.processor = AudioProcessor(sample_rate=RATE, echo_cancellation=True,
                                            noise_suppression=False, auto_gain_control=False)
            if ducking:
                from pywebrtc_audio import VoiceDetector
                from .ducking import Duck
                self.duck = Duck(VoiceDetector(sample_rate=RATE))
        self.running = threading.Event()
        self.output = None
        self.delay_ms = None
        self.fallback_ms = 120

    @property
    def near_speech(self):
        return self.duck.run >= 2 if self.duck is not None else None

    def playback_frame(self):
        output = self.output
        played = SILENCE
        if output is not None:
            try:
                played = output.frames.get_nowait()
            except queue.Empty:
                pass
        if self.duck is not None:
            pcm = self.np.frombuffer(played, dtype="<i2")
            adjusted = self.duck.render(pcm)
            if adjusted is not pcm:
                played = adjusted.tobytes()
        # A flush may have detached the queue while gain was being applied.
        return played if output is self.output else SILENCE

    @contextmanager
    def capture_stream(self, callback, finished):
        import sounddevice as sd

        def on_audio(indata, outdata, frames, timing, status):
            played = self.playback_frame() if frames == FRAME_SAMPLES else SILENCE
            outdata[:] = played if frames == FRAME_SAMPLES else bytes(frames * 2)
            # Some Windows MME drivers report zero for inputBufferAdcTime.
            adc = timing.inputBufferAdcTime
            delay = (timing.outputBufferDacTime - adc) * 1000
            delay = round(delay) if adc > 0 and 0 <= delay <= 500 else self.fallback_ms
            capture_status = status if status.input_overflow or status.input_underflow else None
            callback(indata, frames, timing, capture_status, (played, delay))

        with sd.RawStream(device=self.devices, samplerate=RATE, channels=1,
                               dtype='int16', blocksize=FRAME_SAMPLES, latency='low',
                               callback=on_audio, finished_callback=finished) as stream:
            self.fallback_ms = min(500, max(0, round(sum(stream.latency) * 1000)))
            self.running.set()
            try:
                yield stream
            finally:
                self.running.clear()

    def process(self, microphone, reference):
        if self.processor is None:
            return microphone
        played, delay = reference
        if self.delay_ms is None or abs(delay - self.delay_ms) >= 10:
            self.processor.stream_delay_ms = delay
            self.delay_ms = delay
        near = self.np.frombuffer(microphone, dtype='<i2')
        far = self.np.frombuffer(played, dtype='<i2')
        clean = self.processor.process(near, far)
        if self.duck is not None:
            self.duck.observe(clean, playing=self.output is not None)
        return clean.tobytes()

    def output_stream(self, **settings):
        # The existing TTS player supplies 24 kHz PCM and applies its volume
        # before write(). The reference is the resampled PCM actually played.
        if settings['samplerate'] != 24000 or settings['channels'] != 1 or settings['dtype'] != 'int16':
            raise ValueError('AEC 播放要求 24kHz 单声道 PCM16 输入。')
        return _DuplexOutput(self)


class _DuplexOutput:
    def __init__(self, duplex):
        self.duplex = duplex
        # Do not block capture or cancellation on a slow sound card.
        self.frames = queue.Queue(maxsize=30)
        self.source_tail = b''
        self.pending = b''

    def start(self):
        if not self.duplex.running.is_set() or self.duplex.output is not None:
            raise RuntimeError('AEC 双工音频流不可用于播放。')
        self.duplex.output = self

    def _enqueue(self, frame):
        self.frames.put_nowait(frame)

    def empty(self):
        return self.frames.empty()

    def write(self, data):
        source = self.source_tail + data
        size = len(source) // 6 * 6
        self.source_tail = source[size:]
        groups = self.duplex.np.frombuffer(source[:size], dtype='<i2').astype('int32').reshape(-1, 3)
        # Area resampling in groups of three 24 kHz samples to two 16 kHz samples.
        converted = self.duplex.np.empty((len(groups), 2), dtype='<i2')
        converted[:, 0] = (2 * groups[:, 0] + groups[:, 1]) // 3
        converted[:, 1] = (groups[:, 1] + 2 * groups[:, 2]) // 3
        self.pending += converted.tobytes()
        while len(self.pending) >= len(SILENCE):
            self._enqueue(self.pending[:len(SILENCE)])
            self.pending = self.pending[len(SILENCE):]

    def flush(self):
        if self.source_tail:
            self.write(bytes(6 - len(self.source_tail)))
        if self.pending:
            self._enqueue(self.pending.ljust(len(SILENCE), b'\0'))
            self.pending = b''

    def abort(self, ignore_errors=True):
        self.close()

    def close(self):
        if self.duplex.output is self:
            self.duplex.output = None
