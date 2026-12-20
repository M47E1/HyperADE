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

    @staticmethod
    def _separator(previous, key):
        return "" if previous in (None, key) else "\n"

    def _texts(self, *, include_empty=True):
        # The ordered queue retains the leading prefix and every intervening
        # tool, thinking block or gap. Text indices alone lose those boundaries.
        texts, previous = [], None
        for kind, key, block in self._queue:
            if kind == "text":
                if include_empty or block.size:
                    texts.append((key, block, self._separator(previous, key)))
                    previous = key
            elif kind != "thinking" or block.size:
                previous = None
        return texts

    def begin(self, identity):
        # Retain native block boundaries for whole-turn result comparison only.
        blocks = [(sep, block.value()) for _, block, sep in self._texts(include_empty=False)]
        if blocks:
            self._previous.append(blocks)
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

    def project(self, updates, guard, *, final=False):
        if guard:
            updates = guard.ordered(updates, final=final)
        for kind, key, value in updates:
            if kind == "text":
                value = self._separator(self._display, key) + value
                self._display = key
            else:
                self._display = None
            if kind:
                yield kind, value

    @staticmethod
    def _split_scalar(text, blocks):
        # Only a scalar result lacks native boundaries. Locate its separators
        # from the original prefixes, never by splitting prose at every newline.
        if len(blocks) < 2:
            return [text] if text else []
        parts, offset = [], 0
        pos = blocks[0][1].size
        for i, (_, block, sep) in enumerate(blocks[1:], 1):
            start = text.find(sep + block.value(), pos)
            if start < 0:
                if not any(b.size for _, b, _ in blocks[i:]):
                    break  # Empty reservations need not appear in a scalar result.
                return []
            parts.append(text[offset:start])
            offset = start + len(sep)
            pos = offset + block.size
        parts.append(text[offset:])
        return parts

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

    def _candidates(self, texts):
        # History is only a possible offset. The remainder must still account
        # for every current prefix before we commit to a whole-turn snapshot.
        if self._previous:
            blocks = [text for message in self._previous for _, text in message]
            if len(texts) == 1:
                # Prefer the displayed layout, then the native uniform joins.
                messages = ["".join(sep + text for sep, text in message) for message in self._previous]
                prefixes = ("".join(messages), "\n".join(messages), "\n".join(blocks), "".join(blocks))
                for prior in dict.fromkeys(prefixes):
                    if prior and texts[0].startswith(prior):
                        tail = texts[0][len(prior):]
                        if tail.startswith("\n"):
                            yield [tail[1:]]
                        yield [tail]
            elif texts[:len(blocks)] == blocks:
                yield texts[len(blocks):]
        yield texts

    def result(self, result):
        # Starts reserve order. A scalar anchored at the first real prefix
        # follows visible blocks; only structured results have explicit slots.
        current = self._texts()
        first = next((i for i, (_, block, _) in enumerate(current) if block.size), None)
        for texts in self._candidates(list(self._result_parts(result))):
            blocks = current
            if first is not None and texts and texts[0].startswith(current[first][1].value()):
                blocks = self._texts(include_empty=False) if len(texts) == 1 else current[first:]
            if len(texts) == 1:
                texts = self._split_scalar(texts[0], blocks)
            if any(block.size and (i >= len(texts) or not texts[i].startswith(block.value()))
                   for i, (_, block, _) in enumerate(blocks)):
                continue
            next_key = 1 + max((key for key, _, _ in blocks), default=-1)
            for i, text in enumerate(texts):
                key = blocks[i][0] if i < len(blocks) else next_key + i - len(blocks)
                yield from self.part("text", key, text, snapshot=True)
            break
        yield from self.boundary()
