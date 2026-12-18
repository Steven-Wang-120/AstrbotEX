"""Opt-in, bounded commissioning evidence. No images, commands or credentials."""
import json
import time
from pathlib import Path


class Recorder:
    def __init__(self, root, enabled=False):
        self.enabled = enabled is True
        self.file = None
        self.started = time.monotonic()
        self.bytes = 0
        self.error = ''
        self.path = Path(root) / 'acceptance' / 'events.jsonl'

    def write(self, record):
        if not self.enabled or time.monotonic() - self.started > 180 or self.bytes >= 32 * 1024 * 1024:
            self.close()
            return
        try:
            line = json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n'
            size = len(line.encode())
            if self.bytes + size > 32 * 1024 * 1024:
                self.close()
                return
            if self.file is None:
                self.path.parent.mkdir(exist_ok=True)
                self.file = self.path.open('a', buffering=1)
            self.file.write(line)
            self.bytes += size
        except Exception as exc:
            self.error = type(exc).__name__ + ':' + str(exc)[:160]
            self.close()

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None
        self.enabled = False
