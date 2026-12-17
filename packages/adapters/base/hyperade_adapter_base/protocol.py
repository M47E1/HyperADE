"""Shared adapter shapes, independent of transport."""

from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from hashlib import sha256
import json
import re
from typing import Any, Iterator, Literal, Mapping, Protocol, TypedDict

EVENT_TYPES = (
    "thread.updated", "turn.started", "turn.delta", "turn.approval_required",
    "turn.artifact", "turn.completed", "turn.failed", "heartbeat",
    "turn.block", "turn.metrics", "turn.checkpoint", "drop.clip_added", "drop.outbox_updated",
)
CAPABILITY_KEYS = ("steer", "approvals", "media", "models", "workspaces")
MAX_TOOL_OUTPUT_BYTES = 64 << 10
MAX_MESSAGE_BLOCK_BYTES = 256 << 10


class TextBlock(TypedDict):
    kind: Literal["text"]
    text: str


class _Duration(TypedDict, total=False):
    duration_ms: int


class ThinkingBlock(_Duration):
    kind: Literal["thinking"]
    text: str


class _ToolFields(_Duration, total=False):
    summary: str
    output: str
    truncated: bool


class ToolCallBlock(_ToolFields):
    kind: Literal["tool_call"]
    call_id: str
    name: str
    status: Literal["running", "ok", "error"]


class _DiffCounts(TypedDict, total=False):
    additions: int
    deletions: int


class FileChangeBlock(_DiffCounts):
    kind: Literal["file_change"]
    path: str
    status: Literal["A", "M", "D", "R"]


ContentBlock = TextBlock | ThinkingBlock | ToolCallBlock | FileChangeBlock


class TurnMeta(_Duration, _DiffCounts, total=False):
    model: str
    effort: str
    input_tokens: int
    output_tokens: int
    checkpoint_seq: int
    files_changed: int


class _MessageFields(TypedDict, total=False):
    id: str
    blocks: list[ContentBlock]
    meta: TurnMeta


class Message(_MessageFields):
    role: Literal["user", "assistant", "system"]
    text: str


_SECRET_KEY = (r"(?:(?:[a-z0-9]{1,32}[_-]){0,5}"
               r"(?:api[_-]?key|(?:access|refresh|session|auth)?token|(?:client)?secret|"
               r"(?:private|secret[_-]?access|access)[_-]?key(?:[_-]?id)?|"
               r"password|passwd|credential)s?|authorization|(?:set[_-]?)?cookie)")
_SECRET_FIELD = re.compile(_SECRET_KEY, re.I)
_UNQUOTED = r"""[^\s,;\]}'"]"""
_REDACT = re.compile(
    rf"""(?ix)(?P<prefix>\b{_SECRET_KEY}\b["']?\s*[:=]\s*|--{_SECRET_KEY}\s+|\b(?:bearer|basic)\s+)"""
    # A missing closing quote consumes the remainder rather than leaking a prefix.
    rf"""(?:\[REDACTED\]{_UNQUOTED}*|"(?:\\[\s\S]|[^"\\])*(?:"|\\?\Z)|"""
    rf"""'(?:\\[\s\S]|[^'\\])*(?:'|\\?\Z)|(?:bearer|basic)\s+{_UNQUOTED}+|{_UNQUOTED}+)"""
)
_URL_AUTHORITY = re.compile(r"""(?i)(\b[a-z][a-z0-9+.-]*://)([^/"'\s<>]*)""")
_TOKEN = re.compile(
    r"\b(?:sk-[\w-]{8,}|(?:gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{8,}|"
    rf"(?:AKIA|ASIA)[A-Z0-9]{{16}}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b(?:[&#@]{_UNQUOTED}*)?"
)
_PRIVATE_HEADER = re.compile(r"(?im)^([ \t]*(?:authorization|cookie|set-cookie|x-api-key):[ \t]*)[^\r\n]*")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)


def _redact_userinfo(match: re.Match) -> str:
    userinfo, at, host = match[2].rpartition("@")
    return f"{match[1]}[REDACTED]@{host}" if at and ":" in userinfo else match[0]


def redact_text(text: str) -> str:
    text = _PRIVATE_KEY.sub("[REDACTED]", text)
    text = _PRIVATE_HEADER.sub(r"\1[REDACTED]", text)
    text = _REDACT.sub(r"\g<prefix>[REDACTED]", text)
    return _TOKEN.sub("[REDACTED]", _URL_AUTHORITY.sub(_redact_userinfo, text))


def _clip_utf8(text: str, limit: int) -> tuple[str, bool]:
    raw = text.encode("utf-8")
    return (raw[:limit].decode("utf-8", errors="ignore"), True) if len(raw) > limit else (text, False)


def safe_text(text: str, limit: int = MAX_TOOL_OUTPUT_BYTES) -> str:
    return _clip_utf8(redact_text(text), limit)[0]


def _safe_json(value):
    if isinstance(value, dict):
        return {redact_text(key): "[REDACTED]" if _SECRET_FIELD.fullmatch(key) else _safe_json(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_json(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value


def tool_output(value: object) -> _ToolFields:
    if value is None:
        return {}
    # Redact the whole snapshot before clipping; prefixes near the byte boundary may identify a secret.
    try:
        text = (redact_text(value) if isinstance(value, str)
                else json.dumps(_safe_json(value), ensure_ascii=False, separators=(",", ":")))
    except (RecursionError, TypeError, ValueError):
        return {"output": "[REDACTED]", "truncated": True}
    output, truncated = _clip_utf8(text, MAX_TOOL_OUTPUT_BYTES)
    return {"output": output, "truncated": True} if truncated else {"output": output}


def safe_call_id(value: str) -> str:
    if len(value) > 1024 or redact_text(value) != value:
        return "call-" + sha256(value.encode("utf-8")).hexdigest()
    return value


def turn_meta(**fields) -> TurnMeta:
    return {key: safe_text(value, 1024) if isinstance(value, str) else value
            for key, value in fields.items()
            if key in TurnMeta.__annotations__ and
            ((isinstance(value, str) and bool(value) and key in ("model", "effort"))
             or (type(value) is int and value >= 0 and key not in ("model", "effort")))}


def _json_size(value) -> int:
    # The ASCII representation with default spacing also bounds compact UTF-8 wire JSON.
    return len(json.dumps(value))


def bounded_message_blocks(blocks: list[ContentBlock]) -> list[ContentBlock]:
    """Reserve space for block identities before spending the remaining budget on text."""
    projected, bodies = [], []
    remaining = MAX_MESSAGE_BLOCK_BYTES - 2  # Brackets.
    for block in blocks:
        row = dict(block)
        field = "output" if row["kind"] == "tool_call" else "text"
        body = row.get(field)
        if isinstance(body, str) and body:
            row[field] = ""
            if field == "output":
                row["truncated"] = True
        cost = _json_size(row) + 2 * bool(projected)  # ', ' between blocks.
        if cost > remaining:
            break
        remaining -= cost
        projected.append(row)
        if isinstance(body, str) and body:
            bodies.append((row, field, body, block.get("truncated", False)))

    for row, field, body, was_truncated in bodies:
        size = _json_size(body) - 2  # Quotes were already counted in the skeleton.
        if size <= remaining:
            row[field] = body
            remaining -= size
            if field == "output" and not was_truncated:
                row.pop("truncated")
            continue
        lo, hi = 0, min(len(body), remaining)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_size(body[:mid]) - 2 <= remaining:
                lo = mid
            else:
                hi = mid - 1
        row[field] = body[:lo]
        remaining -= _json_size(row[field]) - 2
    return projected


class TurnContent:
    """Collect display blocks; publish immutable snapshots keyed by the wire tool ID."""

    def __init__(self):
        self.blocks: list[ContentBlock] = []
        self.tools: dict[str, int] = {}

    def add(self, block: ContentBlock) -> Literal["append", "upsert"] | None:
        if block["kind"] == "tool_call":
            call_id = block["call_id"]
            if call_id in self.tools:
                index = self.tools[call_id]
                if self.blocks[index] == block:
                    return None
                self.blocks[index] = block
                return "upsert"
            self.tools[call_id] = len(self.blocks)
        self.blocks.append(block)
        return "append"

    def tool(self, call_id: str) -> ToolCallBlock | None:
        index = self.tools.get(call_id)
        return self.blocks[index] if index is not None else None

    def tool_snapshot(self, call_id, *, name=None, status=None, summary=None, duration_ms=None, output=None):
        if not isinstance(call_id, str) or not call_id:
            return None
        call_id = safe_call_id(call_id)
        block = dict(self.tool(call_id) or dict(kind="tool_call", call_id=call_id, name="tool", status="running"))
        if isinstance(name, str) and name:
            block["name"] = safe_text(name, 1024)
        if status is not None:
            block["status"] = status
        if isinstance(summary, str) and summary:
            block["summary"] = safe_text(summary, 1024)
        if output is not None:
            block.pop("truncated", None)
            block.update(tool_output(output))
        return dict(block, **turn_meta(duration_ms=duration_ms))

    def native_tool_snapshot(self, part):
        kind = part.get("type")
        if kind == "tool_use":
            return self.tool_snapshot(part.get("id"), name=part.get("name"))
        if kind == "tool_result":
            return self.tool_snapshot(part.get("tool_use_id"), status="error" if part.get("is_error") is True else "ok",
                                      duration_ms=part.get("duration_ms"), output=text_output(part.get("content")))

    def message(self, text: str, meta: TurnMeta) -> Message:
        row: Message = {"role": "assistant", "text": text}
        if self.blocks:
            row["blocks"] = bounded_message_blocks(self.blocks)
        if meta:
            row["meta"] = dict(meta)
        return row

    def publish(self, events, thread_id: str, turn_id: str, block: ContentBlock | None) -> None:
        if block is not None and (op := self.add(block)):
            events.publish("turn.block", {"turn_id": turn_id, "op": op, "block": block}, thread_id=thread_id)


class ThoughtBuffer:
    """Keep split secrets out of the stream; discard an oversized unfinished thought."""

    def __init__(self):
        self.parts: list[str] = []
        self.size = 0

    def add(self, text: str) -> None:
        if self.size <= MAX_TOOL_OUTPUT_BYTES:
            self.size += len(text.encode("utf-8"))
            if self.size <= MAX_TOOL_OUTPUT_BYTES:
                if text:
                    self.parts.append(text)
            else:
                self.parts.clear()

    def text(self) -> str:
        return safe_text("".join(self.parts))


def text_output(content):
    """Project text-only output from native block arrays, never embedded media."""
    if isinstance(content, list):
        return "\n".join(p["text"] for p in content if isinstance(p, dict)
                         and p.get("type") == "text" and isinstance(p.get("text"), str))
    return content


def history_messages(rows, *, limit: int) -> list[Message]:
    """Rebuild display blocks from ordered assistant/user content, not tool arguments."""
    recent = deque(maxlen=limit)
    calls = {}
    for role, parts in rows:
        text = text_output(parts)
        text = text if isinstance(text, str) else ""
        content = TurnContent()
        if role == "assistant" and isinstance(parts, str) and parts.strip():
            content.add({"kind": "text", "text": safe_text(parts)})
        for part in parts if isinstance(parts, list) else ():
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if role == "assistant" and kind in ("text", "thinking"):
                if isinstance(value := part.get(kind), str) and value:
                    content.add({"kind": kind, "text": safe_text(value)})
            elif role == "assistant" and kind == "tool_use":
                if block := content.native_tool_snapshot(part):
                    content.add(block)
                    calls[block["call_id"]] = content
            elif role == "user" and kind == "tool_result":
                call_id = part.get("tool_use_id")
                if isinstance(call_id, str) and (owner := calls.get(safe_call_id(call_id))):
                    if block := owner.native_tool_snapshot(part):
                        owner.add(block)
        if text.strip() or content.blocks:
            recent.append((role, text, content))
        if role == "user" and text.strip():
            calls.clear()
    return [dict(content.message(text, {}), role=role) for role, text, content in recent]


class PartialMessage:
    """Reconcile streamed chunks and full snapshots without repeating assistant text."""

    def __init__(self):
        self.message_id = self.thought_message_id = self.index = None
        self.parts = {}
        self.thoughts = {}
        self.seen_thoughts = set()

    def begin(self, message_id, *, top_level):
        self.message_id, self.index = message_id, None
        self.parts.clear()
        if top_level:
            self.thought_message_id = message_id
            self.thoughts.clear()

    def text_delta(self, index, text):
        if isinstance(text, str):
            self.index = index
            self.parts.setdefault(index, []).append(text)
        return text

    def text_suffix(self, index, text, *, single, matches):
        if single and self.index is not None:
            index = self.index
        prefix = "".join(self.parts.get(index, ())) if matches else ""
        if text.startswith(prefix):
            if prefix:
                self.parts[index] = [text]
            return text[len(prefix):]

    def thought_delta(self, index, text):
        if isinstance(text, str):
            self.thoughts.setdefault(index, ThoughtBuffer()).add(text)

    def finish_thought(self, index):
        if thought := self.thoughts.pop(index, None):
            return self.thought(self.thought_message_id, thought.text())

    def thought(self, message_id, text):
        if not isinstance(text, str) or not text:
            return None
        text = safe_text(text)
        key = (message_id if isinstance(message_id, str) else None, text)
        if key not in self.seen_thoughts:
            self.seen_thoughts.add(key)
            return {"kind": "thinking", "text": text}


class AdapterError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status: int = status
        self.code: str = code
        self.message: str = message


@dataclass(frozen=True)
class TurnRequest:
    prompt: str
    thread_id: str | None = None
    workspace_id: str | None = None
    model: str | None = None
    effort: str | None = None
    request_id: str | None = None
    attachments: tuple[dict[str, Any], ...] = ()
    media_ids: tuple[str, ...] = ()


_TURN_FIELDS = tuple(field.name for field in fields(TurnRequest))


def normalize_turn_request(req: TurnRequest | Mapping[str, Any]) -> TurnRequest:
    """Validate a request without stripping meaningful prompt whitespace."""
    if isinstance(req, TurnRequest):
        data = {name: getattr(req, name) for name in _TURN_FIELDS}
    elif not isinstance(req, Mapping):
        raise AdapterError(400, "invalid_request", "Expected a turn request")
    else:
        data = dict(req)
    if data.keys() - _TURN_FIELDS:
        raise AdapterError(400, "invalid_request", "Unexpected turn request field")
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise AdapterError(400, "invalid_request", "Prompt must not be blank")
    for name in ("thread_id", "workspace_id", "model", "effort", "request_id"):
        value = data.get(name)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise AdapterError(400, "invalid_request", f"{name} must be a non-blank string")
    attachments = data.get("attachments", ())
    if not isinstance(attachments, (list, tuple)) or any(not isinstance(item, dict) for item in attachments):
        raise AdapterError(400, "invalid_request", "Attachments must be a sequence of objects")
    data["attachments"] = tuple(deepcopy(item) for item in attachments)
    media = data.get("media_ids", ())
    if (not isinstance(media, (list, tuple)) or len(media) > 8
            or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", item)
                   for item in media)):
        raise AdapterError(400, "invalid_request", "Expected up to eight plain media IDs")
    data["media_ids"] = tuple(media)
    return TurnRequest(**data)


@dataclass(frozen=True)
class AgentEvent:
    seq: int
    ts: str
    node_id: str
    adapter_id: str
    type: str
    payload: dict[str, Any]
    thread_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        if self.thread_id is None:
            del result["thread_id"]
        return result


class AgentAdapter(Protocol):
    id: str
    display_name: str
    capabilities: dict[str, bool]

    def health(self) -> dict[str, Any]: ...
    def list_workspaces(self) -> list[dict[str, Any]]: ...
    def list_models(self) -> dict[str, Any]: ...
    def list_threads(self, *, cursor: str | None = None, limit: int = 40) -> dict[str, Any]: ...
    def get_thread(self, thread_id: str) -> dict[str, Any]: ...
    def start_turn(self, req: TurnRequest) -> dict[str, Any]: ...
    def steer_or_stop(self, thread_id: str, action: str, text: str = "") -> dict[str, Any]: ...
    def answer_approval(self, thread_id: str, request_id: str, decision: dict[str, Any]) -> dict[str, Any]: ...
    def stream_events(self, *, since_seq: int = 0) -> Iterator[AgentEvent]: ...
    def close(self) -> None: ...
