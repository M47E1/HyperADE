"""Shared adapter shapes, independent of transport."""

from copy import deepcopy
from dataclasses import asdict, dataclass, fields
import re
from typing import Any, Iterator, Literal, Mapping, Protocol, TypedDict

EVENT_TYPES = (
    "thread.updated", "turn.started", "turn.delta", "turn.approval_required",
    "turn.artifact", "turn.completed", "turn.failed", "turn.stopped", "heartbeat",
    "turn.block", "turn.metrics", "turn.checkpoint", "drop.clip_added", "drop.outbox_updated",
)
CAPABILITY_KEYS = ("steer", "approvals", "media", "models", "workspaces")


# Mirror the wire types without requiring the protocol package in standalone adapters.
class TextBlock(TypedDict):
    kind: Literal["text"]
    text: str


class _Timed(TypedDict, total=False):
    duration_ms: float


class ThinkingBlock(_Timed):
    kind: Literal["thinking"]
    text: str


class _ToolOptions(_Timed, total=False):
    summary: str
    output: str
    truncated: bool


class ToolCallBlock(_ToolOptions):
    kind: Literal["tool_call"]
    call_id: str
    name: str
    status: Literal["running", "ok", "error"]


class _DiffStats(TypedDict, total=False):
    additions: int
    deletions: int


class FileChangeBlock(_DiffStats):
    kind: Literal["file_change"]
    path: str
    status: Literal["A", "M", "D", "R"]


ContentBlock = TextBlock | ThinkingBlock | ToolCallBlock | FileChangeBlock


class TurnMeta(_Timed, _DiffStats, total=False):
    model: str
    effort: str
    input_tokens: int
    output_tokens: int
    checkpoint_seq: int
    files_changed: int


class _MessageOptions(TypedDict, total=False):
    id: str
    blocks: list[ContentBlock]
    meta: TurnMeta


class Message(_MessageOptions):
    role: Literal["user", "assistant", "system"]
    text: str


class _AppendBlock(TypedDict):
    turn_id: str
    op: Literal["append"]
    block: ContentBlock


class _UpsertBlock(TypedDict):
    turn_id: str
    op: Literal["upsert"]
    block: ToolCallBlock


TurnBlock = _AppendBlock | _UpsertBlock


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
