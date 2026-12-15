"""Server-side one-use tickets and a bounded set of active tab credentials."""

import secrets
import threading
import time
from collections import OrderedDict

from .auth import accepts, checked


class BrowserSessions:
    def __init__(self, *, ttl_seconds=30, max_pending=8, max_active=8, clock=time.monotonic):
        if (type(ttl_seconds) is not int or ttl_seconds < 1
                or type(max_pending) is not int or max_pending < 1
                or type(max_active) is not int or max_active < 1):
            raise ValueError("TTL and capacities must be positive integers")
        self._ttl, self._max_pending, self._max_active = ttl_seconds, max_pending, max_active
        self._clock = clock
        self._pending = OrderedDict()
        self._active = OrderedDict()
        self._lock = threading.Lock()

    def _expire(self, now):
        while self._pending and next(iter(self._pending.values())) <= now:
            self._pending.popitem(last=False)

    def issue(self) -> str:
        with self._lock:
            now = self._clock()
            self._expire(now)
            if len(self._pending) >= self._max_pending:
                raise OverflowError("too many pending browser tickets")
            ticket = secrets.token_hex(32)
            self._pending[ticket] = now + self._ttl
            return ticket

    def claim(self, ticket: str) -> str | None:
        try:
            checked(ticket)
        except ValueError:
            return None
        with self._lock:
            self._expire(self._clock())
            match = None
            for pending in self._pending:
                if accepts(pending, ticket):
                    match = pending
            if match is None:
                return None
            del self._pending[match]
            token = secrets.token_hex(32)
            self._active[token] = None
            if len(self._active) > self._max_active:
                self._active.popitem(last=False)
            return token

    def accepts(self, candidate: str) -> bool:
        try:
            checked(candidate)
        except ValueError:
            return False
        with self._lock:
            valid = False
            for token in self._active:
                valid |= accepts(token, candidate)
            return valid
