"""One Room egress projection, before any event, cache, join or size limit."""

from collections import deque
from itertools import groupby
import json
import re
from urllib.parse import quote, quote_plus

from .protocol import AdapterError

_MASK = "[REDACTED]"
_STEM = "rmtok-"
_HEX = "0123456789abcdef"
_PRIVATE = ".hyperade-private"
_SEAT_HEX = 32
_EXT = ".token"
_ROOM_PATH = re.compile(
    rf"(?:{re.escape(_PRIVATE)}|(?:(?<![\w.-])|%2f|%5c)[a-f0-9]{{{_SEAT_HEX}}}{re.escape(_EXT)})(?!\.?[\w-])",
    re.I | re.ASCII,
)
_END_PATH = re.compile(r"""[\s"'<>|,;!?#&()\[\]{}=]""")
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


def _space_key(word):
    # A retired seat may have a different parent but the same private filename.
    word = word.casefold()
    return word[max(0, word.find(_PRIVATE)):]


class _Paths:
    """Hold a drive letter or hex stem, then scan a path once at its endpoint.

    Native IDs only assign ownership. Neither a delta nor a snapshot fragment is
    an endpoint. Each path is joined once, never once per incoming character.
    """

    def __init__(self, spaces, mask):
        self.spaces, self.mask = spaces, mask
        self.chars, self.owners = [], []
        self.left = self.suffix = ""
        self.path = self.private = False
        self.component = 0

    def __bool__(self):
        return bool(self.chars or self.left)

    def flush(self, *, left=""):
        if self.chars:
            text = "".join(self.chars)
            # A sentence-final period isn't a file extension. Return punctuation
            # to its original owner rather than swallowing it in the mask.
            hidden = 0
            if self.path and _ROOM_PATH.search(self.left + text):
                yield self.owners[0][0], self.mask
                hidden = len(text.rstrip("."))
            for i, (owner, start) in enumerate(self.owners):
                stop = self.owners[i + 1][1] if i + 1 < len(self.owners) else len(text)
                if stop > hidden:
                    yield owner, text[max(start, hidden):stop]
            self.chars.clear()
            self.owners.clear()
        # One published filename character is lookbehind, never owned twice.
        self.left = self.suffix = left
        self.path = self.private = False
        self.component = 0

    def _space(self):
        return self.path and _space_key("".join(self.chars[self.component:])) in self.spaces

    def before(self, c):
        if not self.chars or self.path or c == ".":
            return
        # A drive letter or scheme cannot start inside a published word.
        if not self.left and (c in ":%" or
                              len(self.chars) < 5 and "https".startswith("".join(self.chars).casefold() + c)):
            return
        if c in _HEX and self.chars[0].casefold() in _HEX:
            return
        yield from self.flush(left=self.chars[-1])

    def scan(self, pieces):
        for owner, piece in pieces:
            for c in piece:
                if _END_PATH.match(c) and not (c == " " and self._space()):
                    yield from self.flush()
                    yield owner, c
                    continue
                char = c.casefold()
                # Only a real next character (or flush at EOF) can close a
                # segment. A tool, owner change or chunk end supplies none.
                if not (c.isascii() and (c.isalnum() or c in "_.-")):
                    if self.suffix == _PRIVATE and c in "/\\%":
                        self.private = True
                    elif self.suffix.endswith((_PRIVATE, _EXT)):
                        yield from self.flush()
                if not self.path:
                    yield from self.before(char)
                    if c == "." and self.chars and len(self.chars) != _SEAT_HEX:
                        # Publish prose punctuation immediately, but still recognize
                        # a following private namespace without repeating the dot.
                        yield from self.flush(left=c)
                        yield owner, c
                        continue
                    self.path = (c in "/\\%." or (c == ":" and bool(self.chars))
                                 or (self.suffix == "." and char == _PRIVATE[1]))
                    if not self.path:
                        self.suffix = ""
                        if not c.isascii() or not c.isalnum():
                            self.left = c if c in "_-" else ""
                            yield owner, c
                            continue
                if not self.owners or self.owners[-1][0] != owner:
                    self.owners.append((owner, len(self.chars)))
                self.chars.append(c)
                if c == " ":
                    self.component = len(self.chars)
                if self.path:
                    self.suffix = (self.suffix + char)[-len(_PRIVATE):]
                    # A confirmed private directory is already sensitive,
                    # independently of the spelling after its seat file.
                    if self.private and self.suffix.endswith(_EXT):
                        yield from self.flush()
                elif len(self.chars) > _SEAT_HEX:
                    # A longer hex word is not a seat filename.
                    self.path = True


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
        self.paths = _Paths(guard.spaces, mask)
        self.lengths = {}
        self.token = 0
        self.tail = deque()

    def scan(self, owner, chunk):
        yield from self.paths.scan(self._literals(owner, chunk))
        if self.tail:
            yield from self.paths.before(self.tail[0][1].casefold())

    def _literals(self, owner, chunk):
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
            if n and (char == _STEM[n] if n < len(_STEM) else char in _HEX):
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

    def first_owner(self):
        # Paths consume the output of the literal scanner, so their held
        # characters precede any unfinished literal.
        pending = self.paths.owners or self.tail
        return pending[0][0] if pending else None

    def finish(self):
        if self.token < len(_STEM) and all(n < literal.private for literal, n in self.lengths.items()):
            yield from self.paths.scan(self.tail)
        yield from self.paths.flush()


def _coalesce(parts):
    for owner, pieces in groupby(parts, key=lambda p: p[0]):
        yield owner, "".join(piece for _, piece in pieces)


class _Slot:
    """A position in the visible stream, distinct even when a native ID is reused."""

    def __init__(self, kind, key):
        self.kind, self.key, self.pieces = kind, key, []


class RoomRedactor:
    """Ordered live content and independent snapshot reads share one set of literals."""

    def __init__(self, launch=None, *private_paths, root=None):
        paths = (launch.token_file, launch.hub_token_file, *private_paths) if launch else private_paths
        forms = dict(form for path in paths if path for form in _forms(str(path)))
        roots = [s for s, _ in _forms(str(root))] if root else []
        self.spaces = {_space_key(word) for value in (*forms, *roots) for word in value.split(" ")[:-1]}
        self.literals = [_Literal(s, private) for s, private in forms.items()]
        self.starts = {}
        for literal in self.literals:
            self.starts.setdefault(literal.folded[0], []).append(literal)
        self.leads = re.compile("[" + re.escape(_STEM[0] + "".join(self.starts)) + "]", re.I)
        self.pending = {}
        self.queue = deque()

    def final_text(self, text, mask=_MASK):
        # Independent snapshots must not consume or reset a live stream's carry.
        stream = _Stream(self, mask)
        return ("".join(piece for _, piece in stream.scan(None, text))
                + "".join(piece for _, piece in stream.finish()))

    def fragments(self, texts):
        """Scan a snapshot channel before clipping, retaining the owner of each visible span."""
        stream = _Stream(self)
        out = []
        for index, text in enumerate(texts):
            out.append([])
            for owner, piece in _coalesce(stream.scan(index, text)):
                out[owner].append(piece)
        for owner, piece in _coalesce(stream.finish()):
            out[owner].append(piece)
        return ["".join(parts) for parts in out]

    def _push(self, channel, owner, chunk):
        stream = self.pending.get(channel) or _Stream(self)
        yield from stream.scan(owner, chunk)
        if stream.token or stream.lengths or stream.paths:
            self.pending[channel] = stream
        else:
            self.pending.pop(channel, None)

    def feed(self, channel, chunk):
        return "".join(piece for _, piece in self._push(channel, channel, chunk))

    def content(self, kind=None, key=None, text=""):
        """Keep a single text stream across native IDs, but emit each tail under its original ID."""
        if text:
            yield from _coalesce(self._push((kind, None), (kind, key), text))

    def ordered(self, updates, *, final=False):
        """Delay a tool behind an undecided text suffix, never force an EOF for it."""
        for kind, key, value in updates:
            slot = _Slot(kind, key)
            self.queue.append(slot)
            if kind in ("text", "thinking"):
                for (_, owner), piece in self.content(kind, slot, value):
                    owner.pieces.append(piece)
            else:
                slot.pieces.append(value)
            yield from self._ready()
        if final:
            for (_, owner), piece in self.finish((("text", None), ("thinking", None))):
                owner.pieces.append(piece)
            yield from self._ready()

    def _ready(self):
        while self.queue:
            slot = self.queue[0]
            if slot.kind in ("text", "thinking"):
                if slot.pieces:
                    yield slot.kind, slot.key, "".join(slot.pieces)
                    slot.pieces.clear()
                stream = self.pending.get((slot.kind, None))
                if stream and stream.first_owner() == (slot.kind, slot):
                    return
            else:
                yield slot.kind, slot.key, slot.pieces[0]
            self.queue.popleft()

    def finish(self, channels=None):
        for channel in list(self.pending) if channels is None else channels:
            if stream := self.pending.pop(channel, None):
                yield from _coalesce(stream.finish())

    def message(self, value, *, channels=()):
        """Project wire fields without rewriting routing identities."""
        return self._project(value, channels, wire=True)

    def transcript(self, rows, channels):
        records = (parts for groups in channels for parts in self._records(groups.values()))
        return self._project(rows, records, wire=False)[0]

    def _records(self, groups):
        # User messages end a path. Only a verified match spanning that exact
        # cut may keep fragments together, even in a multi-record credential.
        if len(groups) == 1:
            yield from groups
            return
        chunks = ["".join(obj[key] for obj, key in slots) for slots in groups]
        paths = _ROOM_PATH.finditer("".join(chunks))
        match = next(paths, None)
        literals = _Stream(self, mask=None)
        joined, offset = set(), 0
        for i, text in enumerate(chunks):
            while match and match.end() <= offset:
                match = next(paths, None)
            if match and match.start() < offset:
                joined.add(i)
            for start, part in literals._literals(i, text):
                if part is None:
                    joined.update(range(start + 1, i + 1))
            offset += len(text)
        current = []
        for i, slots in enumerate(groups):
            if current and i not in joined:
                yield current
                current = []
            current.extend(slots)
        yield current

    def _project(self, value, channels, *, wire):
        # A native string can end inside a benign URL or a secret. Only a whole
        # channel has an EOF. Bind its projection to the exact slots of this tree,
        # never to a string value shared by unrelated metadata.
        projected = {}
        for slots in channels:
            safe = self.fragments(obj[key] for obj, key in slots)
            for (obj, key), text in zip(slots, safe):
                projected[id(obj), key] = text
        changed = False

        def visit(item, key=None, slot=None):
            nonlocal changed
            if isinstance(item, str):
                safe = projected[slot] if slot in projected else self.final_text(item)
                if safe != item:
                    if wire and key in _IDS:
                        raise AdapterError(502, "protocol_error", "Unsafe Room identifier")
                    changed = True
                return safe
            if isinstance(item, dict):
                return {visit(k, "id"): visit(v, k, (id(item), k)) for k, v in item.items()}
            if isinstance(item, (list, tuple)):
                return [visit(v, key, (id(item), i)) for i, v in enumerate(item)]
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
