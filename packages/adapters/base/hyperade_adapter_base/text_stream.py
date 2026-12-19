"""Reconcile native deltas and growing snapshots before the append-only public stream."""


class TextPrefix:
    """Track original input, not redacted output (whose length may differ)."""

    def __init__(self):
        self._chunks = []
        self.size = 0

    def value(self):
        return "".join(self._chunks)

    def take(self, text, *, snapshot):
        if snapshot:
            if len(text) <= self.size or not text.startswith(self.value()):
                return ""  # Duplicate, stale or conflicting snapshots cannot rewrite published text.
            suffix = text[self.size:]
            self._chunks = [text]
            self.size = len(text)
            return suffix
        self._chunks.append(text)
        self.size += len(text)
        return text


class IndexedContent:
    """Stream the leading block. Later adjacent blocks must wait for earlier suffixes.

    Output triples are (kind, original index, new text). A boundary drains unconfirmed
    blocks in input order and lets the caller flush any pending redaction tail.
    """

    def __init__(self):
        self.index = self.message_id = self._last = None
        self._blocks, self._waiting = {}, {}
        self._written = []
        self._message_start = 0

    def begin(self, identity):
        yield from self.boundary()
        self.index, self.message_id = None, identity
        self._blocks.clear()
        self._message_start = len(self._written)

    def select(self, index):
        if self.index is not None and index > self.index + 1:
            # A gap is not evidence of adjacent text blocks.
            yield from self.boundary()
        self.index = index

    def _write(self, index, piece):
        if self._last is not None and self._last != index:
            piece = "\n" + piece
        self._last = index
        self._written.append(piece)
        return "text", index, piece

    def boundary(self):
        for index, block in self._waiting.items():
            yield self._write(index, block.value())
        self._waiting.clear()
        self._last = None
        yield None, None, ""

    def part(self, kind, index, text, *, snapshot):
        key = kind, index
        if key not in self._blocks:
            self._blocks[key] = TextPrefix()
        block = self._blocks[key]
        suffix = block.take(text, snapshot=snapshot)
        if kind != "text":
            if suffix:
                if self._last is not None:
                    yield from self.boundary()
                yield kind, index, suffix
        elif not snapshot and self._last not in (None, index):
            self._waiting[index] = block
        elif snapshot and index in self._waiting:
            yield self._write(index, self._waiting.pop(index).value())
        elif suffix:
            yield self._write(index, suffix)

    def result(self, text):
        # Some CLIs end with a whole-turn snapshot, others with just the last message.
        prefix = "".join(self._written)
        if not text.startswith(prefix):
            prefix = "".join(self._written[self._message_start:])
            if not prefix or not text.startswith(prefix):
                return
        # A result replacing pending blocks must account for each of them, in order.
        pos = len(prefix)
        for block in self._waiting.values():
            start = text.find("\n" + block.value(), pos)
            if start < 0:
                return
            pos = start + 1 + block.size
        self._waiting.clear()
        if suffix := text[len(prefix):]:
            self._written.append(suffix)
            yield "text", self.index, suffix
