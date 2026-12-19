"""Reconcile native deltas and growing snapshots before the append-only public stream."""

from collections import deque


class TextPrefix:
    """Track original input, not redacted output (whose length may differ)."""

    def __init__(self):
        self._chunks = []
        self.size = 0
        self.pending = []

    def value(self):
        return "".join(self._chunks)

    def take(self, text, *, snapshot):
        if snapshot:
            if len(text) < self.size or not text.startswith(self.value()):
                return  # Stale or conflicting snapshots cannot rewrite published text.
            text = text[self.size:]
        if text:
            self._chunks.append(text)
            self.size += len(text)
            self.pending.append(text)


class OrderedContent:
    """Stream the leading prefix immediately, including all its later extensions.

    Even item/completed is a provisional snapshot. On an append-only wire a
    successor cannot pass a growable prefix until the message/turn boundary.
    """

    def __init__(self):
        self._blocks = {}
        self._queue = deque()

    def part(self, kind, key, text, *, snapshot, release_empty=False):
        identity = kind, key
        if identity not in self._blocks:
            block = self._blocks[identity] = TextPrefix()
            self._queue.append((kind, key, block))
        block = self._blocks[identity]
        block.take(text, snapshot=snapshot)
        if release_empty and not block.size:
            # An explicitly absent optional item has no position on the wire.
            del self._blocks[identity]
        yield from self._drain()

    def event(self, kind, key, value):
        self._queue.append((kind, key, value))
        yield from self._drain()

    def _drain(self, final=False):
        while self._queue:
            kind, key, value = self._queue[0]
            if isinstance(value, TextPrefix):
                for piece in value.pending:
                    yield kind, key, piece
                value.pending.clear()
                if not final and self._blocks.get((kind, key)) is value:
                    return
            else:
                yield kind, key, value
            self._queue.popleft()

    def boundary(self, order=()):
        # A terminal snapshot can supply missing middle items. Reorder only
        # named slots; published prefixes have no pending bytes to replay.
        slots = {pair: self._blocks[pair] for pair in order if pair in self._blocks}
        if slots:
            ordered = ((*pair, block) for pair, block in slots.items())
            self._queue = deque(next(ordered) if entry[:2] in slots and slots[entry[:2]] is entry[2] else entry
                                for entry in self._queue)
        yield from self._drain(final=True)
        self._blocks.clear()
        yield None, None, ""


class IndexedContent(OrderedContent):
    """Indexed message snapshots, with display separators outside the secret scanner."""

    def __init__(self):
        super().__init__()
        self.index = self.message_id = self._display = None
        self._previous = []
        self._seen = set()

    def _texts(self):
        return [(key, block) for (kind, key), block in self._blocks.items() if kind == "text"]

    def begin(self, identity):
        # Retain native block boundaries for whole-turn result comparison only.
        self._previous.extend(block.value() for _, block in self._texts() if block.size)
        yield from self.boundary()
        if self.message_id:
            self._seen.add(self.message_id)
        self.index, self.message_id = None, identity

    def stale(self, identity):
        return isinstance(identity, str) and identity in self._seen and identity != self.message_id

    def select(self, index):
        if self.index is not None and index > self.index + 1:
            # A gap is not evidence of adjacent text blocks.
            yield from self.event(None, None, "")
        self.index = index

    def project(self, updates, guard):
        for kind, key, value in updates:
            tool = kind == "tool"
            if guard:
                pieces = guard.content() if tool else guard.content(kind, key, value)
            else:
                pieces = [((kind, key), value)] if kind and not tool else ()
            for (name, owner), piece in pieces:
                if name == "text":
                    if self._display not in (None, owner):
                        piece = "\n" + piece
                    self._display = owner
                yield name, piece
            if kind != "text":
                self._display = None
            if tool:
                yield kind, value

    @staticmethod
    def _split_scalar(text, blocks):
        # Only a scalar result lacks native boundaries. Locate its separators
        # from the original prefixes, never by splitting prose at every newline.
        if len(blocks) < 2:
            return [text] if text else []
        offsets = [0]
        pos = blocks[0][1].size
        for i, (_, block) in enumerate(blocks[1:], 1):
            start = text.find("\n" + block.value(), pos)
            if start < 0:
                if not any(b.size for _, b in blocks[i:]):
                    break  # Empty reservations need not appear in a scalar result.
                return []
            offsets.append(start + 1)
            pos = start + 1 + block.size
        offsets.append(len(text) + 1)
        return [text[a:b - 1] for a, b in zip(offsets, offsets[1:])]

    @staticmethod
    def _result_parts(result):
        if isinstance(result, str):
            yield result
        elif isinstance(result, list):
            for part in result:
                if isinstance(part, dict) and part.get("type") == "text":
                    part = part.get("text")
                if isinstance(part, str):
                    yield part

    def result(self, result):
        # One string (possibly wrapped) may encode a whole turn. For native
        # multi-block results, keep owners intact all the way through project().
        blocks = self._texts()
        texts = list(self._result_parts(result))
        if len(texts) == 1:
            text = texts[0]
            for sep in ("\n", ""):
                prior = sep.join(self._previous)
                if prior and text.startswith(prior):
                    text = text[len(prior):].removeprefix(sep)
                    break
            texts = [text]
        elif self._previous and texts[:len(self._previous)] == self._previous:
            texts = texts[len(self._previous):]
        # Starts reserve order, not mandatory result fields. A result starting
        # with the first real prefix can omit empty reservations altogether.
        first = next((i for i, (_, block) in enumerate(blocks) if block.size), 0)
        if first and texts and texts[0].startswith(blocks[first][1].value()):
            blocks = blocks[first:]
        if len(texts) == 1:
            texts = self._split_scalar(texts[0], blocks)
        if all(text.startswith(block.value()) for text, (_, block) in zip(texts, blocks)):
            next_key = 1 + max((key for key, _ in blocks), default=-1)
            for i, text in enumerate(texts):
                key = blocks[i][0] if i < len(blocks) else next_key + i - len(blocks)
                yield from self.part("text", key, text, snapshot=True)
        yield from self.boundary()
