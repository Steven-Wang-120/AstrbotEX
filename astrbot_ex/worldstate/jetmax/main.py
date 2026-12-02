"""EX single-file entry point for the isolated, read-only world-state plugin."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from .adapter import D04Adapter
from .recording import Recorder
from .schema import PORTS, plain
from .store import WorldStateStore


class Plugin:
    id = 'worldstate'

    def __init__(self, context):
        self.context = context
        config = getattr(context, 'config', None) or {}
        self.store = WorldStateStore(sensor_origin=config.get('sensor_origin', 'unknown'),
                                     use_sim_time=config.get('use_sim_time', False),
                                     pairing_window_ms=config.get('pairing_window_ms', 100),
                                     source_clock_domains=config.get('source_clock_domains'))
        self.adapter = D04Adapter(self.store)
        self._handles = {}
        self._active = False
        self._started_ns = 0
        self._published_version = None
        self._next_health_ns = 0
        self._sequences = {'worldstate.snapshot': 0, 'worldstate.health': 0}
        self._publish_error = ''
        self._publish_errors = {}
        self._recorder = Recorder(getattr(context, 'plugin_root', Path(__file__).resolve().parent),
            (getattr(context, 'config', None) or {}).get('acceptance_recording', False))

    def _enabled(self, topic):
        config = getattr(self.context, 'config', None) or {}
        ps = config.get('pubsub', {})
        return bool(ps.get('publish_enabled', False) and topic in ps.get('enabled_topics', []))

    def _send(self, topic, payload, *, ttl_ms=None):
        if not self._enabled(topic):
            return False
        try:
            # TopicBus retains references. Never give it the store's objects.
            detached = plain(payload)
            encoded = json.dumps(detached, allow_nan=False, ensure_ascii=False)
            if len(encoded.encode('utf-8')) > 262144:
                raise ValueError('worldstate_payload_exceeds_256_KiB')
            seq = self._sequences[topic] + 1
            self.context.topic_bus.publish_payload(topic, timestamp=self.store.wall_clock(),
                source=self.id, seq=seq, ttl_ms=ttl_ms, payload=copy.deepcopy(detached))
            self._sequences[topic] = seq
            self._publish_errors.pop(topic, None)
            self._publish_error = '; '.join(self._publish_errors.values())
            return True
        except Exception as exc:
            self._publish_errors[topic] = topic + ':' + type(exc).__name__ + ':' + str(exc)[:192]
            self._publish_error = '; '.join(self._publish_errors.values())
            return False

    def _publish(self, *, force_health=False):
        version = self.store.version
        if self._enabled('worldstate.snapshot') and version != self._published_version:
            captured = self.store.capture()
            # Freeze source-specific D04 identities from this same capture.
            # Controllers still call observations(), never the TopicBus payload.
            self.adapter.snapshot(captured=captured)
            payload = dict(schema='worldstate.snapshot.v1', session=captured['session'],
                revision=captured['revision'], active=self._active, snapshot=captured['snapshot'])
            if self._send('worldstate.snapshot', payload):
                self._published_version = (captured['session'], captured['revision'])
                self._recorder.write(dict(event='d04_capture', monotonic_ns=captured['now_ns'],
                    session=captured['session'], revision=captured['revision'],
                    snapshot_seq=self._sequences['worldstate.snapshot'],
                    observations=self.observations(), snapshot=plain(captured['snapshot'])))
        now = self.store.clock_ns()
        if force_health or now >= self._next_health_ns:
            payload = dict(schema='worldstate.health.v1', session=self.store.session,
                           active=self._active, snapshot_revision=self.store.version[1],
                           sources=self.store.sources())
            if self._send('worldstate.health', payload, ttl_ms=1000):
                # Keep the original cadence despite Actor tick jitter. Emit at
                # most once per step; skip missed deadlines instead of bursts.
                period = 100_000_000
                if not self._next_health_ns:
                    self._next_health_ns = now + period
                else:
                    self._next_health_ns += max(1, (now - self._next_health_ns) // period + 1) * period

    def get_status(self):
        return dict(active=self._active, session=self.store.session,
                    publication_sequences=dict(self._sequences),
                    publication_error=self._publish_error,
                    publication_errors=dict(self._publish_errors), sources=plain(self.sources()))

    def on_load(self):
        for port in PORTS:
            try:
                self._handles[port] = self.context.ros.subscribe(port)
            except Exception as exc:
                self.store.fail(port, 'subscribe_failed:' + type(exc).__name__)

    def on_runtime_start(self):
        self.store.reset()
        self._started_ns = self.store.clock_ns()
        self._active = True
        self._published_version = None
        self._next_health_ns = 0

    def on_worker_step(self):
        if not self._active:
            return
        # A simulated time rewind starts a new session before samples from this tick.
        ordered_ports = ('clock', *(p for p in PORTS if p != 'clock'))
        for port in ordered_ports:
            handle = self._handles.get(port)
            if handle is None:
                self.store.fail(port, 'subscription_unavailable')
                continue
            try:
                status = handle.status()
                self.store.transport(port, status)
                if not status.get('resource_created', False) or status.get('state') in ('error', 'closed', 'disabled'):
                    continue
                item = handle.take_latest()
                if item is not None and item.received_monotonic_ns >= self._started_ns:
                    self.store.ingest(port, item)
            except Exception as exc:
                self.store.fail(port, 'subscription_failed:' + type(exc).__name__)
        self._publish()

    def on_runtime_stop(self, reason='runtime_stop'):
        self._active = False
        self.store.reset()
        self._publish(force_health=True)

    def on_environment_deactivating(self, *args, **kwargs):
        # Binding generation checks will accept only new data when it returns.
        self.store.reset()
        self._started_ns = self.store.clock_ns()

    def on_unload(self):
        self.on_runtime_stop('unload')
        self.adapter.close()
        for port, handle in self._handles.items():
            try:
                handle.close()
            except Exception as exc:
                self.store.fail(port, 'close_failed:' + type(exc).__name__)
        self._handles.clear()
        self._recorder.close()

    def snapshot(self):
        return self.store.snapshot()

    def sources(self):
        return self.store.sources()

    def raw_frame(self):
        return self.store.raw_frame() if self._active else None

    def latest_jpeg(self):
        return self.store.latest_jpeg()

    def capture_observation(self):
        return self.store.capture_observation()

    def observations(self):
        return self.adapter.snapshot()

    def validate_target(self, target_ref):
        return self.adapter.validate_target(target_ref)

    def jpeg_for_observation(self, observation_id):
        return self.adapter.jpeg_for_observation(observation_id)
