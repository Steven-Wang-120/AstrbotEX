from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, replace
from time import monotonic_ns
from queue import Empty, Full, Queue
from threading import RLock
from typing import Any, Callable

from .latest import LatestWorker


@dataclass(slots=True)
class TopicMessage:
    topic: str
    timestamp: float
    source: str
    payload: dict[str, Any]
    frame: str | None = None
    seq: int | None = None
    ttl_ms: int | None = None
    publisher_id: str | None = None
    publisher_instance: str | None = None
    received_ns: int = 0
    consumers: tuple[str, ...] | None = None
    receive_order: int = 0


TopicHandler = Callable[[TopicMessage], None]


class TopicInbox:
    def __init__(self, topic: str, max_messages: int) -> None:
        self.topic = topic
        self._queue: Queue[TopicMessage] = Queue(maxsize=max(1, max_messages))
        self._close: Callable[[], None] | None = None

    def get(self, timeout: float | None = None) -> TopicMessage | None:
        try:
            return self._queue.get(timeout=timeout)
        except Empty:
            return None

    def get_nowait(self) -> TopicMessage | None:
        return self.get(timeout=0.0)

    def take_latest(self) -> TopicMessage | None:
        latest = self.get_nowait()
        while True:
            item = self.get_nowait()
            if item is None:
                return latest
            latest = item

    def close(self) -> None:
        close = self._close
        self._close = None
        if close is not None:
            close()

    def _put(self, message: TopicMessage) -> None:
        try:
            self._queue.put_nowait(message)
            return
        except Full:
            pass
        try:
            self._queue.get_nowait()
        except Empty:
            pass
        try:
            self._queue.put_nowait(message)
        except Full:
            pass


class TopicBus:
    def __init__(self, recent_limit: int = 50) -> None:
        self.recent_limit = max(1, recent_limit)
        self._lock = RLock()
        self._subscribers: dict[str, dict[int, TopicHandler]] = defaultdict(dict)
        self._inboxes: dict[str, dict[int, TopicInbox]] = defaultdict(dict)
        self._latest: dict[str, TopicMessage] = {}
        self._recent: dict[str, deque[TopicMessage]] = defaultdict(lambda: deque(maxlen=self.recent_limit))
        self._next_token = 1
        self._receive_order = 0
        self._listeners: set[TopicHandler] = set()
        self.view_access = None
        self.worldstate_heartbeat_ns: int | None = None
        self._delivery = {}

    def publish(self, topic: str, message: TopicMessage) -> None:
        self._stage_publish(topic, message)()

    def _stage_publish(self, topic: str, message: TopicMessage) -> Callable[[], None]:
        """Commit the message without invoking subscribers under a caller's control lock."""
        with self._lock:
            # Timestamps may tie. Order callbacks by commit order even when delivery races.
            self._receive_order += 1
            message = replace(message, received_ns=monotonic_ns(), receive_order=self._receive_order)
            self._latest[topic] = message
            self._recent[topic].append(message)
            handlers = [*self._subscribers.get(topic, {}).values(), *self._listeners]
            inboxes = list(self._inboxes.get(topic, {}).values())
        def deliver():
            for inbox in inboxes:
                inbox._put(message)
            for handler in handlers:
                latest_only = topic.startswith("worldstate.views.") or topic in {"worldstate.health", "worldstate.snapshot"}
                if latest_only and not getattr(handler, "_inbox", False):
                    # A slow subscriber may skip frames, but cannot delay other subscribers.
                    with self._lock:
                        if handler not in self._listeners and handler not in self._subscribers.get(topic, {}).values():
                            continue
                        lane = self._delivery.get(handler)
                        if lane is None:
                            lane = self._delivery[handler] = LatestWorker("view-delivery", 64)
                        lane.submit(topic, handler, message)
                else:
                    handler(message)
        return deliver

    def publish_payload(
        self,
        topic: str,
        *,
        timestamp: float,
        source: str,
        payload: dict[str, Any],
        frame: str | None = None,
        seq: int | None = None,
        ttl_ms: int | None = None,
        publisher_id: str | None = None,
        publisher_instance: str | None = None,
    ) -> None:
        self.publish(
            topic,
            TopicMessage(
                topic=topic,
                timestamp=timestamp,
                source=source,
                payload=payload,
                frame=frame,
                seq=seq,
                ttl_ms=ttl_ms, publisher_id=publisher_id, publisher_instance=publisher_instance,
            ),
        )

    def observe(self, handler: TopicHandler) -> Callable[[], None]:
        with self._lock:
            self._listeners.add(handler)
        def close():
            with self._lock:
                self._listeners.discard(handler)
                self._release_delivery(handler)
        return close

    def subscribe(self, topic: str, handler: TopicHandler) -> Callable[[], None]:
        with self._lock:
            token = self._next_token
            self._next_token += 1
            self._subscribers[topic][token] = handler

        def unsubscribe() -> None:
            self.unsubscribe(topic, token)

        return unsubscribe

    def subscribe_inbox(self, topic: str, *, max_messages: int = 1) -> TopicInbox:
        inbox = TopicInbox(topic, max_messages)
        with self._lock:
            token = self._next_token
            self._next_token += 1
            self._inboxes[topic][token] = inbox

        def close() -> None:
            with self._lock:
                inboxes = self._inboxes.get(topic)
                if not inboxes:
                    return
                inboxes.pop(token, None)
                if not inboxes:
                    self._inboxes.pop(topic, None)

        inbox._close = close
        return inbox

    def _release_delivery(self, handler):
        if handler in self._delivery and handler not in self._listeners and not any(
                handler in group.values() for group in self._subscribers.values()):
            self._delivery.pop(handler).cancel_pending()

    def unsubscribe(self, topic: str, token: int) -> None:
        with self._lock:
            handlers = self._subscribers.get(topic)
            if not handlers:
                return
            self._release_delivery(handlers.pop(token, None))
            if not handlers:
                self._subscribers.pop(topic, None)

    def get_latest(self, topic: str) -> TopicMessage | None:
        with self._lock:
            return self._latest.get(topic)

    def get_recent(self, topic: str, limit: int | None = None) -> list[TopicMessage]:
        with self._lock:
            recent = list(self._recent.get(topic, ()))
        if limit is None or limit >= len(recent):
            return recent
        return recent[-limit:]

    def list_topics(self) -> list[str]:
        with self._lock:
            topics = (
                set(self._latest.keys())
                | set(self._subscribers.keys())
                | set(self._inboxes.keys())
                | set(self._recent.keys())
            )
        return sorted(topics)


class PluginTopicBus:
    """Stamp the publishing plugin independently of the sensor's source label."""

    def __init__(self, bus, owner, instance):
        self.bus, self.owner, self.instance = bus, owner, instance

    def _can_read(self, message):
        if message.topic.startswith("worldstate.reply."):
            return message.topic == "worldstate.reply." + self.owner
        if message.topic.startswith("worldstate.views."):
            check = self.bus.view_access
            return ("plugin:" + self.owner in (message.consumers or ()) and check is not None and
                    check(self.owner, self.instance, message))
        return True

    def subscribe(self, topic, handler):
        return self.bus.subscribe(topic, lambda msg: handler(msg) if self._can_read(msg) else None)

    def observe(self, handler):
        return self.bus.observe(lambda msg: handler(msg) if self._can_read(msg) else None)

    def subscribe_inbox(self, topic, *, max_messages=1):
        if not topic.startswith(("worldstate.views.", "worldstate.reply.")):
            return self.bus.subscribe_inbox(topic, max_messages=max_messages)
        inbox = TopicInbox(topic, max_messages)
        def deliver(message):
            if self._can_read(message):
                inbox._put(message)
        deliver._inbox = True
        inbox._close = self.bus.subscribe(topic, deliver)
        return inbox

    def get_latest(self, topic):
        msg = self.bus.get_latest(topic)
        return msg if msg and self._can_read(msg) else None

    def get_recent(self, topic, limit=None):
        return [msg for msg in self.bus.get_recent(topic, limit) if self._can_read(msg)]

    @staticmethod
    def _check_publish(topic):
        if topic.startswith(("worldstate.views.", "worldstate.reply.")):
            raise ValueError("reserved_worldstate_topic")

    def publish_payload(self, topic, **kwargs):
        self._check_publish(topic)
        kwargs.update(publisher_id=self.owner, publisher_instance=self.instance)
        return self.bus.publish_payload(topic, **kwargs)

    def publish(self, topic, message):
        self._check_publish(topic)
        return self.bus.publish(topic, replace(message, topic=topic, publisher_id=self.owner,
                                              publisher_instance=self.instance))

    def __getattr__(self, name):
        return getattr(self.bus, name)
