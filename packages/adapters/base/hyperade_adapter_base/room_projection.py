"""One Room egress projection, before any event, cache, join or size limit."""

from collections import deque
from itertools import groupby
import json
import re
from urllib.parse import quote, quote_plus

from .protocol import AdapterError, ROOM_TOKEN

_MASK = "[REDACTED]"
_STEM = "rmtok-"
_PARTIAL = re.compile(r"rmtok-[0-9a-f]{0,63}\Z")
_IDS = {"id", "method", "threadId", "thread_id", "turnId", "turn_id", "request_id", "itemId", "session_id"}


def _forms(path):
    # Fixed literal spellings, not alternative decoders at every character.
    for value in {path, path.replace("\\", "/"), path.replace("/", "\\")}:
        yield value
        yield json.dumps(value, ensure_ascii=False)[1:-1]
        yield json.dumps(value)[1:-1]
        yield value.replace("/", "\\/")
        yield quote(value)
        yield quote(value, safe="")
        yield quote_plus(value)


class _Literal:
    """Longest possible unfinished literal suffix, with linear prefix fallback."""

    def __init__(self, value):
        self.value = value
        marker = ".hyperade-private"
        self.private = max(8, len(value) - 6)
        if marker in value:
            self.private = min(self.private, value.index(marker) + len(marker))
        self.prefix = [0] * len(value)
        for i in range(1, len(value)):
            self.prefix[i] = self.step(self.prefix[i - 1], value[i])

    def step(self, length, char):
        while length and self.value[length] != char:
            length = self.prefix[length - 1]
        return length + (self.value[length] == char)

    def suffix(self, text):
        start = text.find(self.value[0], max(0, len(text) - len(self.value) + 1))
        length = 0
        if start >= 0:
            for char in text[start:]:
                length = self.step(length, char)
        return length


class _Stream:
    """Advance each literal's prefix length once per new character, never rescan a carry."""

    def __init__(self, guard):
        self.leads, self.starts = guard.leads, guard.starts
        self.lengths = {}
        self.token = 0
        self.tail = deque()

    def scan(self, owner, chunk):
        pos = 0
        while pos < len(chunk):
            if not self.token and not self.lengths:
                start = self.leads.search(chunk, pos)
                if not start:
                    yield owner, chunk[pos:]
                    return
                if start.start() > pos:
                    yield owner, chunk[pos:start.start()]
                    pos = start.start()
            char = chunk[pos]
            pos += 1
            self.tail.append((owner, char))
            # The token stem has no internal 'r', and the suffix is exactly 64 hex digits.
            n = self.token
            if n and (char == _STEM[n] if n < len(_STEM) else char in "0123456789abcdef"):
                self.token += 1
            else:
                self.token = int(char == _STEM[0])
            keep = self.token
            match = self.token == len(_STEM) + 64
            for literal in self.starts.get(char, ()):
                self.lengths.setdefault(literal, 0)
            active = {}
            for literal, length in self.lengths.items():
                size = literal.step(length, char)
                if size:
                    active[literal] = size
                    keep = max(keep, size)
                    match |= size == len(literal.value)
            self.lengths = active
            while len(self.tail) > keep:
                yield self.tail.popleft()
            if match:
                yield self.tail[0][0], _MASK
                self.tail.clear()
                self.lengths.clear()
                self.token = 0

    def boundary(self):
        # Emit ordinary suffixes before a different kind of block. Keep recognition
        # state across the break, so concatenating text on either side stays safe.
        if self.token < len(_STEM) and all(n < literal.private for literal, n in self.lengths.items()):
            yield from self.tail
        self.tail.clear()


def _coalesce(parts):
    for owner, pieces in groupby(parts, key=lambda p: p[0]):
        yield owner, "".join(piece for _, piece in pieces)


class RoomRedactor:
    """Ordered live content and independent snapshot reads share one set of literals."""

    def __init__(self, launch, *private_paths):
        paths = (launch.token_file, launch.hub_token_file, *private_paths)
        forms = {form for path in paths if path for form in _forms(str(path))}
        self.literals = [_Literal(s) for s in sorted(forms, key=len, reverse=True)]
        self.starts = {}
        for literal in self.literals:
            self.starts.setdefault(literal.value[0], []).append(literal)
        self.leads = re.compile("[" + re.escape(_STEM[0] + "".join(self.starts)) + "]")
        self.pending = {}
        self.kind = None

    def final_text(self, text):
        text = ROOM_TOKEN.sub(_MASK, text)
        for literal in self.literals:
            text = text.replace(literal.value, _MASK)
        partial = _PARTIAL.search(text, max(0, len(text) - 69))
        keep = len(text) - partial.start() if partial else 0
        for literal in self.literals:
            size = literal.suffix(text)
            # A common directory or a trailing slash is not a truncated secret.
            if size >= literal.private:
                keep = max(keep, size)
        return text[:len(text) - keep]

    def _push(self, channel, owner, chunk):
        stream = self.pending.get(channel) or _Stream(self)
        yield from stream.scan(owner, chunk)
        if stream.token or stream.lengths:
            self.pending[channel] = stream
        else:
            self.pending.pop(channel, None)

    def feed(self, channel, chunk):
        return "".join(piece for _, piece in self._push(channel, channel, chunk))

    def content(self, kind=None, key=None, text=""):
        """Keep a single text stream across native IDs, but emit each tail under its original ID."""
        if self.kind != kind:
            previous = self.pending.get((self.kind, None))
            if previous:
                yield from _coalesce(previous.boundary())
            self.kind = kind
        if text:
            yield from _coalesce(self._push((kind, None), (kind, key), text))

    def finish(self, channels=None):
        for channel in list(self.pending) if channels is None else channels:
            if stream := self.pending.pop(channel, None):
                yield from _coalesce(stream.boundary())

    def message(self, value):
        """Project each string independently. Never rewrite routing identities."""
        changed = False

        def visit(item, key=None):
            nonlocal changed
            if isinstance(item, str):
                safe = self.final_text(item)
                if safe != item:
                    if key in _IDS:
                        raise AdapterError(502, "protocol_error", "Unsafe Room identifier")
                    changed = True
                return safe
            if isinstance(item, dict):
                return {visit(k, "id"): visit(v, k) for k, v in item.items()}
            if isinstance(item, (list, tuple)):
                return [visit(v, key) for v in item]
            return item

        return visit(value), changed


def compact_terminal(payload):
    """Only drop bulk output. Losing conflicting identity evidence could authorize a stale terminal."""
    keys = ("turn_id", "turnId", "threadId", "initial_thread_id", "request_id", "status", "code",
            "cancelled", "turn_seq", "node_instance_id", "node_generation", "turn_count",
            "epoch", "seat_epoch", "room_epoch")
    summary = {k: payload[k] for k in keys if k in payload}
    if "error" in payload:
        summary["error"] = "Turn error (details omitted)"
    return dict(summary, truncated=True)
