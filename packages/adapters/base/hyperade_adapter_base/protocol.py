"""Shared adapter shapes, independent of transport."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
import re
from typing import Any, Iterator, Literal, Mapping, Protocol, TypedDict, get_args

EVENT_TYPES = (
    "thread.updated", "turn.started", "turn.delta", "turn.approval_required",
    "turn.artifact", "turn.completed", "turn.failed", "turn.stopped", "heartbeat",
    "turn.block", "turn.metrics", "turn.checkpoint", "drop.clip_added", "drop.outbox_updated",
)
CAPABILITY_KEYS = ("steer", "approvals", "media", "models", "workspaces")
ExecutionPolicy = Literal["default", "read_only", "workspace_auto", "full_access"]
PolicyEnforcement = Literal["enforced", "prompt_only", "unsupported"]
EXECUTION_POLICIES = get_args(ExecutionPolicy)
POLICY_ENFORCEMENTS = get_args(PolicyEnforcement)
WORKTREE_ENV_KEYS = ("HYPERADE_WORKTREE_ID", "HYPERADE_WORKTREE_SLOT", "HYPERADE_PORT_BASE")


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
    def __init__(self, status: int, code: str, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.status: int = status
        self.code: str = code
        self.message: str = message
        self.retry_after_s: float | None = retry_after_s


ROOM_ADAPTERS = ("codex", "claude-code")
ROOM_TOKEN = re.compile(r"rmtok-[0-9a-f]{64}", re.IGNORECASE | re.ASCII)


def reject_room_fields(*sources):
    """Reserved on all wire transports, even if null or spelled as a header."""
    for source in sources:
        for key in source:
            if key.lower().replace("-", "_").removeprefix("x_hyperade_") in (
                    "room_mcp", "room_token", "room_token_file"):
                raise AdapterError(400, "invalid_request", "Room launch is local only")


def _private_path(value):
    if not isinstance(value, str) or not value.isprintable() or len(value) > 4096 or ROOM_TOKEN.search(value):
        return False
    path = Path(value)
    blocked = {"." + agent for agent in ("claude", "codex")}
    return (path.is_absolute() and path.suffix == ".token" and not value.startswith(("//", "\\\\"))
            and all(part not in (".", "..") and part.rstrip(" .").lower() not in blocked
                    and ".sqlite" not in part.lower() and ":" not in part for part in path.parts[1:]))


@dataclass(frozen=True, slots=True)
class RoomMcpLaunch:
    """In-process capability. No token contents, environment or executable override."""
    hub_host: str
    hub_port: int
    token_file: str = field(repr=False)
    hub_token_file: str | None = field(default=None, repr=False)
    seat_epoch: int | None = None
    room_epoch: int | None = None

    def __post_init__(self):
        if (self.hub_host not in ("127.0.0.1", "::1", "localhost")
                or type(self.hub_port) is not int or not 1 <= self.hub_port <= 65535
                or not _private_path(self.token_file)
                or self.hub_token_file is not None and (not _private_path(self.hub_token_file)
                                                        or self.hub_token_file == self.token_file)
                or any(v is not None and (type(v) is not int or not 1 <= v < 2**63)
                       for v in (self.seat_epoch, self.room_epoch))):
            raise AdapterError(400, "invalid_request", "Invalid Room launch")

    def mcp_args(self):
        args = ["--room-only", "--room-token-file", self.token_file,
                "--hub-host", self.hub_host, "--hub-port", str(self.hub_port)]
        for flag, value in (("--token-file", self.hub_token_file), ("--seat-epoch", self.seat_epoch),
                            ("--room-epoch", self.room_epoch)):
            if value is not None:
                args.extend((flag, str(value)))
        return tuple(args)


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
    execution_policy: ExecutionPolicy = "default"
    room_mcp: RoomMcpLaunch | None = field(default=None, kw_only=True, repr=False)
    worktree_env: tuple[tuple[str, str], ...] = field(default=(), kw_only=True, repr=False)

    def __post_init__(self):
        if self.execution_policy is None:
            object.__setattr__(self, "execution_policy", "default")
        elif self.execution_policy not in EXECUTION_POLICIES:
            raise AdapterError(400, "unsupported_policy", "Unsupported execution policy")
        env = self.worktree_env
        if (not isinstance(env, tuple) or any(
                not isinstance(pair, tuple) or len(pair) != 2 or pair[0] not in WORKTREE_ENV_KEYS
                or not isinstance(pair[1], str) or not pair[1] or not pair[1].isprintable()
                for pair in env) or len(dict(env)) != len(env)):
            raise AdapterError(400, "invalid_request", "Invalid worktree environment")
        if self.room_mcp is not None and type(self.room_mcp) is not RoomMcpLaunch:
            raise AdapterError(400, "invalid_request", "Invalid Room launch")
        if self.room_mcp and any(isinstance(v, str) and ROOM_TOKEN.search(v)
                                 for v in (self.thread_id, self.request_id, self.workspace_id, self.model, self.effort)):
            raise AdapterError(400, "invalid_request", "Invalid Room metadata")


_TURN_FIELDS = tuple(f.name for f in fields(TurnRequest) if f.name not in ("room_mcp", "worktree_env"))


def normalize_turn_request(req: TurnRequest | Mapping[str, Any], *, room_mcp=None, worktree_env=None) -> TurnRequest:
    """Validate a request without stripping meaningful prompt whitespace."""
    if isinstance(req, TurnRequest):
        if req.room_mcp is not None:
            if room_mcp is not None:
                raise AdapterError(400, "invalid_request", "Duplicate Room launch")
            room_mcp = req.room_mcp
        if req.worktree_env:
            if worktree_env is not None:
                raise AdapterError(400, "invalid_request", "Duplicate worktree environment")
            worktree_env = req.worktree_env
        data = {name: getattr(req, name) for name in _TURN_FIELDS}
    elif not isinstance(req, Mapping):
        raise AdapterError(400, "invalid_request", "Expected a turn request")
    else:
        data = dict(req)
        if data.get("execution_policy", "default") is None:
            raise AdapterError(400, "unsupported_policy", "Unsupported execution policy")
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
    return TurnRequest(**data, room_mcp=room_mcp, worktree_env=() if worktree_env is None else worktree_env)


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
