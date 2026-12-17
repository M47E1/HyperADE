"""Bounded assistant blocks shared by live streams and read-only projections."""

import json
import re

from .protocol import ContentBlock, Message

MAX_TOOL_OUTPUT_BYTES = 64 << 10
MAX_BLOCKS_BYTES = 256 << 10

# Redact before truncating: a cut token or key may no longer match.
_SECRET = re.compile(
    r"""(?ix)
    -----BEGIN[ A-Z]*PRIVATE[ ]KEY-----[\s\S]*?(?:-----END[ A-Z]*PRIVATE[ ]KEY-----|\Z)
    | \b(?:bearer|basic)\s+[^\s,'";]+
    | \b(?:sk-[\w-]{6,}|gh[pousr]_\w+|github_pat_\w+|xox[baprs]-[\w-]+|AKIA[A-Z0-9]{16})
    | \beyJ[\w-]+\.[\w-]+\.[\w-]+
    | (?<=://)[^:/\s@]*:[^/\s@]+@
    | \b(?:authorization|(?:set-)?cookie)[ \t]*[:=][^\r\n]+
    | (?:(?<![\w-])[\w-]*(?:(?:api|private|access)[_-]?key|token|secret(?:[_-]?key)?|password|passwd|pwd|authorization|cookie)\b
        ["']?\s*[:=]\s*|--(?:password|token|api[_-]key|secret)\s+)
      (?:"(?:\\.|[^"\\])*(?:"|\Z)|'[^']*(?:'|\Z)|(?:(?:bearer|basic)\s+)?[^\s,'";&]+)
    """
)


def redact(text):
    return _SECRET.sub("[REDACTED]", text)


def output_text(value):
    """Extract text parts, never images, signatures or arbitrary tool arguments."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(value[k] for k in ("text", "output", "stdout", "stderr") if isinstance(value.get(k), str)) or None
    if isinstance(value, list):
        texts = []
        for part in value:
            if isinstance(part, dict):
                inner = part.get("content", part)
                if isinstance(inner, dict) and isinstance(inner.get("text"), str):
                    texts.append(inner["text"])
        if texts:
            return "\n".join(texts)


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


_TEXT_HEADER = {kind: _size({"kind": kind, "text": ""}) for kind in ("text", "thinking")}


def _fit(block, limit):
    """Clip only content, accounting for UTF-8 and JSON escapes, never IDs or paths."""
    size = _size(block)
    if size <= limit:
        return size
    field = "output" if "output" in block else "text"
    if field not in block:
        return 0
    if field == "output":
        block["truncated"] = True
    text, block[field] = block[field], ""
    room = limit - _size(block)
    if room < 0:
        return 0
    lo, hi = 0, min(room, len(text))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _size(text[:mid]) - 2 <= room:
            lo = mid
        else:
            hi = mid - 1
    block[field] = text[:lo]
    return _size(block) if lo or field == "output" else 0


def _counts(**fields):
    return {k: v for k, v in fields.items()
            if (type(v) is int or k == "duration_ms" and type(v) is float) and v >= 0}


class TurnBlocks:
    """One ordered projection per turn. Only tool calls replace an earlier block."""

    def __init__(self, hub=None, thread_id=None, turn_id=None):
        self.hub, self.thread_id, self.turn_id = hub, thread_id, turn_id
        self._items = []
        self._calls = {}
        self._remaining = MAX_BLOCKS_BYTES - 2  # opening and closing brackets

    @property
    def items(self) -> list[ContentBlock]:
        return [dict(b, text="".join(b["text"])) if isinstance(b.get("text"), list) else b.copy()
                for b in self._items]

    def __bool__(self):
        return bool(self._items)

    def add(self, block: ContentBlock):
        block = dict(block)
        kind = block["kind"]
        tool = kind == "tool_call"
        index = self._calls.get(block["call_id"]) if tool else None
        old = self._items[index] if index is not None else None
        if not self._remaining and not old:
            return
        if tool:
            if "name" in block:
                block["name"] = redact(block["name"])
            if "summary" in block:
                block["summary"] = redact(block["summary"])
            if "output" in block:
                raw = redact(block["output"]).encode()
                if len(raw) > MAX_TOOL_OUTPUT_BYTES:
                    block["truncated"] = True
                block["output"] = raw[:MAX_TOOL_OUTPUT_BYTES].decode(errors="ignore")
            if old:
                previous = old.copy()
                if "output" in block:
                    previous.pop("truncated", None)
                block = previous | block
        # Adjacent deltas share a JSON wrapper. Keep fragments until a snapshot
        # so both accounting and accumulation stay linear in the streamed text.
        plain = kind in _TEXT_HEADER and "duration_ms" not in block
        last = self._items[-1] if self._items else None
        merge = plain and last and last["kind"] == kind and "duration_ms" not in last
        room = self._remaining - (2 if last else 0)
        if merge:
            room = self._remaining + _TEXT_HEADER[kind]
        if old:
            room = self._remaining + _size(old)
        # Leave space for the envelope only on the live wire.
        size = _fit(block, min(room, MAX_BLOCKS_BYTES - 4096) if self.hub else room)
        if not size and old and block["status"] != old["status"]:
            block = dict(old, status=block["status"])
            size = _fit(block, room)
        if not size or block == old:
            return
        self._remaining = room - size
        if old:
            self._items[index] = block
        elif merge:
            last["text"].append(block["text"])
        else:
            if tool:
                self._calls[block["call_id"]] = len(self._items)
            self._items.append(dict(block, text=[block["text"]]) if plain else block)
        if self.hub:
            payload = {"turn_id": self.turn_id, "op": "upsert" if tool else "append", "block": block}
            self.hub.publish("turn.block", payload, thread_id=self.thread_id)

    def text(self, text, kind="text", duration_ms=None):
        if isinstance(text, str) and text:
            self.add(dict(kind=kind, text=text, **_counts(duration_ms=duration_ms)))

    def tool(self, call_id, name=None, status="running", *, summary=None, output=None, duration_ms=None, truncated=False):
        if not isinstance(call_id, str) or not call_id:
            return
        block = dict(kind="tool_call", call_id=call_id, status=status, **_counts(duration_ms=duration_ms))
        if isinstance(name, str) and name:
            block["name"] = name
        elif call_id not in self._calls:
            block["name"] = "tool"
        if isinstance(summary, str) and summary:
            block["summary"] = summary
        if isinstance(output, str):
            block["output"] = output
            if truncated:
                block["truncated"] = True
        self.add(block)

    def file(self, path, status, *, additions=None, deletions=None):
        if isinstance(path, str) and path:
            self.add(dict(kind="file_change", path=path, status=status,
                          **_counts(additions=additions, deletions=deletions)))

    def finish(self):
        for key, index in self._calls.items():
            if self._items[index]["status"] == "running":
                self.tool(key, status="error")

    def message(self, text, **meta) -> Message:
        message = {"role": "assistant", "text": text}
        blocks = self.items
        if blocks and blocks != [{"kind": "text", "text": text}]:
            message["blocks"] = blocks
        if fields := {k: v for k, v in meta.items() if v is not None}:
            message["meta"] = fields
        return message
