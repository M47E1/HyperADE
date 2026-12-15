"""Strict JSON, a bounded event stream, and an in-process receipt ledger."""

import json
import math
import re
import threading
import time
from bisect import bisect_right
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from .protocol import EVENT_TYPES, AgentEvent

_SURROGATE = re.compile(r"[\ud800-\udfff]")
_REPLAY_BATCH = 64


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("JSON number is not finite")
    return value


def _check_unicode(value: Any) -> None:
    if isinstance(value, str):
        if _SURROGATE.search(value):
            raise ValueError("JSON string contains an unpaired surrogate")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_unicode(key)
            _check_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)


def strict_json_loads(raw: str | bytes, *, max_bytes: int = 4 << 20) -> Any:
    """Read UTF-8 JSON with a byte budget, unique keys and finite numbers."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    if not isinstance(raw, (str, bytes)):
        raise TypeError("Expected JSON text or UTF-8 bytes")
    if len(raw) > max_bytes or (isinstance(raw, str) and len(raw.encode("utf-8")) > max_bytes):
        raise ValueError("JSON exceeds byte limit")
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        value = json.loads(
            text,
            object_pairs_hook=_unique_object, parse_constant=_finite_float, parse_float=_finite_float,
        )
        if "\\u" in text:
            _check_unicode(value)
        return value
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep") from exc


def _heartbeat_interval(seconds: float) -> float:
    if not 0 < seconds <= threading.TIMEOUT_MAX:
        raise ValueError("Heartbeat interval must be positive and within the wait limit")
    return seconds


class EventHub:
    """Fan out published events; idle heartbeats are not retained for replay."""

    def __init__(
        self, node_id: str, adapter_id: str, *, capacity: int = 2048,
        heartbeat_seconds: float = 15.0,
    ) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self._node_id, self._adapter_id = node_id, adapter_id
        self._heartbeat_seconds = _heartbeat_interval(heartbeat_seconds)
        self._events: list[AgentEvent] = []
        self._capacity, self._published = capacity, 0
        self._condition = threading.Condition()
        self._seq = 0
        self._closed = threading.Event()

    def _new_event(self, event_type: str, payload: dict, thread_id: str | None) -> AgentEvent:
        self._seq += 1
        return AgentEvent(self._seq, utc_now(), self._node_id, self._adapter_id, event_type, payload, thread_id)

    def publish(self, event_type: str, payload: dict, *, thread_id: str | None = None) -> AgentEvent:
        if event_type not in EVENT_TYPES:
            raise ValueError("Unknown adapter event type")
        if not isinstance(payload, dict):
            raise TypeError("Event payload must be a dict")
        payload = deepcopy(payload)
        with self._condition:
            if self._closed.is_set():
                raise RuntimeError("Event hub is closed")
            event = self._new_event(event_type, payload, thread_id)
            if self._published < self._capacity:
                self._events.append(event)
            else:
                self._events[self._published % self._capacity] = event
            self._published += 1
            self._condition.notify_all()
        return deepcopy(event)

    def stream(
        self, since_seq: int = 0, *, heartbeat_seconds: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[AgentEvent]:
        if type(since_seq) is not int or since_seq < 0:
            raise ValueError("since_seq must be a non-negative integer")
        interval = self._heartbeat_seconds if heartbeat_seconds is None else _heartbeat_interval(heartbeat_seconds)
        wait_limit = 0.1 if stop_event is not None else threading.TIMEOUT_MAX

        def stopped() -> bool:
            return self._closed.is_set() or (stop_event is not None and stop_event.is_set())

        while True:
            deadline = time.monotonic() + interval
            with self._condition:
                while not stopped():
                    end = self._published
                    if end and self._events[(end - 1) % self._capacity].seq > since_seq:
                        first = end - len(self._events)
                        first += bisect_right(
                            range(first, end), since_seq,
                            key=lambda i: self._events[i % self._capacity].seq,
                        )
                        pending = [self._events[i % self._capacity]
                                   for i in range(first, min(end, first + _REPLAY_BATCH))]
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 and self._seq >= since_seq:
                        pending = [self._new_event("heartbeat", {}, None)]
                        break
                    # Future cursors must wait without advancing the shared sequence.
                    self._condition.wait(min(remaining if remaining > 0 else interval, wait_limit))
                else:
                    return
            for event in pending:
                if stopped():
                    return
                since_seq = event.seq
                yield deepcopy(event)

    def latest_seq(self) -> int:
        with self._condition:
            return self._seq

    def close(self) -> None:
        with self._condition:
            self._closed.set()
            self._condition.notify_all()


class IdempotencyLedger:
    """TTL/LRU cache whose get_or_create serializes lookup and creation."""

    def __init__(
        self, *, max_entries: int = 512, ttl_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be finite and positive")
        self._max_entries, self._ttl, self._clock = max_entries, ttl_seconds, clock
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def _lookup(self, key: str) -> tuple[float, Any] | None:
        entry = self._entries.get(key)
        if entry is not None:
            if entry[0] > self._clock():
                self._entries.move_to_end(key)
                return entry
            del self._entries[key]
        return None

    def _store(self, key: str, value: Any) -> None:
        now = self._clock()
        self._entries[key] = (now + self._ttl, value)
        self._entries.move_to_end(key)
        if len(self._entries) > self._max_entries:
            for expired in [k for k, (expiry, _) in self._entries.items() if expiry <= now]:
                del self._entries[expired]
            if len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get(self, key: str) -> Any:
        with self._lock:
            entry = self._lookup(key)
            return entry[1] if entry is not None else None

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._store(key, value)

    def get_or_create(self, key: str, factory: Callable[[], Any]) -> Any:
        """Cache successful results (including None); factory must not reenter this ledger."""
        with self._lock:
            entry = self._lookup(key)
            if entry is not None:
                return entry[1]
            value = factory()
            self._store(key, value)
            return value
