"""Bounded asynchronous notification delivery."""

import math
import threading
import time
from collections import OrderedDict, deque
from copy import deepcopy

from .channels import default_transport, format_request
from .events import _TYPES, NotifyMessage, normalize_agent_event


class NotifyDispatcher:
    def __init__(self, channels, *, max_queue=128, dedup_ttl=30.0, min_interval=0.0,
                 timeout=5.0, transport=None, clock=time.monotonic, push_sender=None, push_events=None):
        if (type(max_queue) is not int or max_queue < 1
                or not all(math.isfinite(x) and x >= 0 for x in (dedup_ttl, min_interval, timeout))
                or timeout == 0):
            raise ValueError("Invalid notification limits")
        try:
            self._channels = tuple(deepcopy(dict(config)) for config in channels)
        except (TypeError, ValueError):
            raise ValueError("Invalid notification channels") from None
        self._max_queue = max_queue
        self._dedup_limit = min(4096, max(128, max_queue * 4))
        self._ttl, self._interval, self._timeout = dedup_ttl, min_interval, timeout
        self._transport = default_transport if transport is None else transport
        self._push_sender = push_sender
        self._push_events = frozenset(_TYPES if push_events is None else push_events)
        self._clock = clock
        self._cv = threading.Condition()
        self._queue = deque()
        self.outbox = None
        self._poll = False
        self._seen = OrderedDict()
        self._last = OrderedDict()
        self._active = self._closed = self._cancel_pending = self._push_dispatched = False
        self._stats = dict(enqueued=0, ignored=0, dropped=0, deduplicated=0,
                           rate_limited=0, sent=0, failed=0)
        self._worker = threading.Thread(target=self._run, name="hyperade-notify", daemon=True)
        self._worker.start()

    def bind_outbox(self, outbox):
        with self._cv:
            self.outbox = outbox
            self._poll = outbox is not None
            self._cv.notify_all()

    def wake(self):
        with self._cv:
            self._poll = self.outbox is not None and not self._closed
            self._cv.notify_all()

    def enqueue(self, event_or_message) -> bool:
        message = (event_or_message if isinstance(event_or_message, NotifyMessage)
                   else normalize_agent_event(event_or_message))
        with self._cv:
            if message is None:
                self._stats["ignored"] += 1
                return False
            if self._closed or len(self._queue) >= self._max_queue:
                self._stats["dropped"] += 1
                return False
            self._queue.append(message)
            self._stats["enqueued"] += 1
            self._cv.notify_all()
        return True

    def _inc(self, counter):
        with self._cv:
            self._stats[counter] += 1

    def _deliver(self, message, channel=None):
        key = (channel, message.dedup_key)
        if self._ttl and message.dedup_key:
            now = self._clock()
            while self._seen and next(iter(self._seen.values())) <= now:
                self._seen.popitem(last=False)
            if key in self._seen:
                self._inc("deduplicated")
                return True
            self._seen[key] = now + self._ttl
            if len(self._seen) > self._dedup_limit:
                self._seen.popitem(last=False)
        success = True
        destinations = (channel,)
        if channel is None:
            destinations = range(len(self._channels))
            if self._push_sender and message.event_type in self._push_events:
                destinations = (*destinations, *getattr(self.outbox, "push_ids", ()))
        for index in destinations:
            try:
                now = self._clock()
                last = self._last.get(index)
                if self._interval and last is not None and now - last < self._interval:
                    self._inc("rate_limited")
                    continue
                push = isinstance(index, str)
                if not push:
                    request = format_request(self._channels[index], message)
                with self._cv:
                    if self._cancel_pending:
                        return False
                if push:
                    try:
                        sent = self._push_sender(index, message) is True
                    except Exception:
                        self._push_dispatched = True
                        raise
                    if not sent:
                        self._inc("ignored")
                        continue
                    self._push_dispatched = True
                self._last[index] = now
                self._last.move_to_end(index)
                if len(self._last) > self._dedup_limit:
                    self._last.popitem(last=False)
                if not push:
                    self._transport(request, timeout=self._timeout)
            except Exception:
                success = False
                if channel is not None:
                    self._seen.pop(key, None)
                self._inc("failed")
            else:
                self._inc("sent")
        return success

    def _deliver_pending(self, outbox):
        # Neither SQLite nor transport I/O may hold the condition needed by
        # producers and close(). A retired worker still settles a push request
        # it actually dispatched before releasing the in-flight claim.
        delivery = outbox.next()
        if delivery is None:
            return
        row_id, event = delivery
        release = getattr(outbox, "release", None)
        try:
            with self._cv:
                if self._closed or self.outbox is not outbox:
                    return
                self._stats["enqueued"] += 1
            self._push_dispatched = False
            success = self._deliver(normalize_agent_event(event), event["_channel"])
            with self._cv:
                closed = self._closed or self.outbox is not outbox
            if not closed or self._push_dispatched:
                outbox.finish(row_id, success, min_interval=self._interval)
            if not closed:
                self.wake()
        finally:
            if release is not None:
                release(row_id)

    def _run(self):
        while True:
            with self._cv:
                while not self._queue and not self._poll and not self._closed:
                    if not self._cv.wait(1 if self.outbox else None):
                        self._poll = self.outbox is not None
                if self._closed and not self._queue:
                    return
                message = self._queue.popleft() if self._queue else None
                outbox = self.outbox
                if message is None:
                    self._poll = False
                self._active = True
            try:
                if message is not None:
                    self._deliver(message)
                else:
                    self._deliver_pending(outbox)
            except Exception:
                self._inc("failed")
            finally:
                with self._cv:
                    self._active = False
                    self._cv.notify_all()

    def stats(self) -> dict:
        with self._cv:
            return dict(self._stats, queued=len(self._queue), active=self._active, closed=self._closed)

    def flush(self, timeout=5.0) -> bool:
        """Wait for quiescence; True does not imply successful delivery."""
        self.wake()
        with self._cv:
            return self._cv.wait_for(lambda: not self._queue and not self._active and not self._poll, timeout=timeout)

    def close(self, timeout=2.0, *, drop_pending=False) -> bool:
        """Stop accepting work and wait up to timeout; drain by default, or cancel pending sends."""
        with self._cv:
            self._closed = True
            self._poll = False
            if drop_pending:
                self._cancel_pending = True
                self._stats["dropped"] += len(self._queue)
                self._queue.clear()
            self._cv.notify_all()
        if threading.current_thread() is self._worker:
            return False
        self._worker.join(timeout)
        return not self._worker.is_alive()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
