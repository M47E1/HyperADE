"""One Room egress projection, before any event, cache, join or size limit."""

from collections import deque
from itertools import groupby
import json
import re
from urllib.parse import quote, quote_plus

from .protocol import AdapterError

_MASK = "[REDACTED]"
_STEM = "rmtok-"
_PRIVATE = ".hyperade-private"
_ROOM_PATH = re.compile(r"\.hyperade-private(?![\w.-])|(?<![\w-])[a-f0-9]{32}\.token\b", re.I | re.ASCII)
_END_PATH = re.compile(r"""(?<=\.token)|[\s"'<>|,;!?#&()\[\]{}]""", re.I)
_IDS = {"id", "method", "threadId", "thread_id", "turnId", "turn_id", "request_id", "itemId", "session_id"}


def _forms(path):
    # Fixed literal spellings, not alternative decoders at every character.
    start = path.lower().find(_PRIVATE)
    # A shared directory (including its slash) is public. Beyond it even an
    # unfinished private filename must not escape at EOF.
    private = start + len(_PRIVATE) if start >= 0 else max(path.rfind("/"), path.rfind("\\")) + 2
    for value in {path, path.replace("\\", "/"), path.replace("/", "\\")}:
        for spell in (str, lambda s: json.dumps(s, ensure_ascii=False)[1:-1], lambda s: json.dumps(s)[1:-1],
                      lambda s: s.replace("/", "\\/"), quote, lambda s: quote(s, safe=""), quote_plus):
            yield spell(value), len(spell(value[:private]))


def _private_spans(text, roots):
    """Recognize the reserved namespace, not a growing list of retired capabilities."""
    pos = 0
    while match := _ROOM_PATH.search(text, pos):
        start, end = match.span()
        if match[0].casefold() == _PRIVATE:
            # Prefer the actual parent (including spaces); a transcript may
            # also originate in a different private directory.
            for root in roots:
                if end - pos >= len(root) and text[end - len(root):end].casefold() == root.casefold():
                    start = end - len(root)
                    break
            else:
                while start > pos and not _END_PATH.match(text, start - 1) and text[start - 1] != "=":
                    start -= 1
            # A following item may begin immediately after the filename.
            stop = _END_PATH.search(text, end)
            end = stop.start() if stop else len(text)
        yield start, end
        pos = end


def _project_paths(parts, roots, mask):
    """Map each match to its first owner, consuming continuations even across empty items."""
    text = "".join(parts)
    spans = _private_spans(text, roots)
    span = next(spans, None)
    if span is None:
        return parts
    offset = 0
    for i, part in enumerate(parts):
        end, pos, chunks = offset + len(part), offset, []
        while span and span[0] < end:
            if span[0] >= offset:
                chunks.extend((text[pos:span[0]], mask))
            pos = span[1]
            if pos > end:
                break
            span = next(spans, None)
        parts[i] = "".join(chunks) + text[pos:end]
        offset = end
    return parts


class _Literal:
    """Longest possible unfinished literal suffix, with linear prefix fallback."""

    def __init__(self, value, private):
        self.value, self.private = value, private
        # Fold one character at a time: offsets and emitted spelling stay native.
        self.folded = tuple(map(str.casefold, value))
        self.prefix = [0] * len(value)
        for i in range(1, len(value)):
            self.prefix[i] = self.step(self.prefix[i - 1], self.folded[i])

    def step(self, length, char):
        while length and self.folded[length] != char:
            length = self.prefix[length - 1]
        return length + (self.folded[length] == char)


class _Stream:
    """Advance each literal's prefix length once per new character, never rescan a carry."""

    def __init__(self, guard, mask=_MASK):
        self.leads, self.starts = guard.leads, guard.starts
        self.mask = mask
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
            self.tail.append((owner, chunk[pos]))
            char = chunk[pos].casefold()
            pos += 1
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
                yield self.tail[0][0], self.mask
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

    def __init__(self, launch=None, *private_paths, root=None):
        paths = (launch.token_file, launch.hub_token_file, *private_paths) if launch else private_paths
        forms = dict(form for path in paths if path for form in _forms(str(path)))
        roots = {s[:private] for s, private in forms.items() if _PRIVATE in s.casefold()}
        if root:
            roots.update(s for s, _ in _forms(str(root)))
        self.roots = sorted(roots, key=len, reverse=True)
        self.literals = [_Literal(s, private) for s, private in forms.items()]
        self.starts = {}
        for literal in self.literals:
            self.starts.setdefault(literal.folded[0], []).append(literal)
        self.leads = re.compile("[" + re.escape(_STEM[0] + "".join(self.starts)) + "]", re.I)
        self.pending = {}
        self.kind = None

    def final_text(self, text, mask=_MASK):
        # Independent snapshots must not consume or reset a live stream's carry.
        stream = _Stream(self, mask)
        safe = ("".join(piece for _, piece in stream.scan(None, text))
                + "".join(piece for _, piece in stream.boundary()))
        return _project_paths([safe], self.roots, mask)[0]

    def fragments(self, texts):
        """Scan a snapshot channel before clipping, retaining the owner of each visible span."""
        stream = _Stream(self)
        out = []
        for index, text in enumerate(texts):
            out.append([])
            for owner, piece in _coalesce(stream.scan(index, text)):
                out[owner].append(piece)
        for owner, piece in _coalesce(stream.boundary()):
            out[owner].append(piece)
        return _project_paths(["".join(parts) for parts in out], self.roots, _MASK)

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
