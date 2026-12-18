"""Temporary TopicBus acceptance consumer. Never reads or commands hardware."""
import json
import time


class Plugin:
    id = 'worldstate_probe'
    TOPICS = {'worldstate.snapshot', 'worldstate.health'}

    def __init__(self, context):
        self.context = context
        self.inboxes = {}
        self.file = None
        self.last_seq = {}
        self.started = time.monotonic()
        self.bytes = 0

    def on_load(self):
        subscriptions = self.context.config.get('pubsub', {}).get('subscriptions', [])
        declared = {(s.get('plugin_id'), s.get('topic')) for s in subscriptions}
        if declared != {('worldstate', t) for t in self.TOPICS}:
            raise ValueError('probe requires worldstate as source for snapshot and health')
        for topic in self.TOPICS:
            self.inboxes[topic] = self.context.subscribe(topic, max_messages=1)
        folder = self.context.plugin_root / 'acceptance'
        folder.mkdir(exist_ok=True)
        self.file = (folder / 'events.jsonl').open('a', buffering=1)

    def on_worker_step(self):
        if time.monotonic() - self.started > 180 or self.bytes > 32 * 1024 * 1024:
            return
        for topic, inbox in self.inboxes.items():
            message = inbox.take_latest()
            if message is None:
                continue
            error = ''
            if message.source != 'worldstate' or message.payload.get('schema') != topic + '.v1':
                error = 'wrong_publisher_or_schema'
            if not isinstance(message.seq, int) or message.seq <= self.last_seq.get(topic, -1):
                error = 'non_increasing_publication_sequence'
            self.last_seq[topic] = message.seq
            line = json.dumps(dict(topic=topic, source=message.source, seq=message.seq,
                timestamp=message.timestamp, ttl_ms=message.ttl_ms, error=error,
                received_monotonic_ns=time.monotonic_ns(), payload=message.payload), allow_nan=False)+'\n'
            self.file.write(line)
            self.bytes += len(line.encode())

    def on_unload(self):
        for inbox in self.inboxes.values(): inbox.close()
        if self.file is not None: self.file.close()
