"""Types for wire messages; validation is separate."""

from typing import Literal, TypedDict

AdapterId = str
BuiltinAdapterId = Literal["codex", "agy-acp", "claude-code", "opencode", "gemini-cli", "kimi-code", "qwen-code", "pi-rpc", "dsh"]
IngressMode = Literal["tailscale-direct", "cloudflare-access"]
ThreadEventType = Literal[
    "thread.updated",
    "turn.started",
    "turn.delta",
    "turn.approval_required",
    "turn.artifact",
    "turn.completed",
    "turn.failed",
]
EventType = ThreadEventType | Literal["heartbeat"]


class CloudflareAccess(TypedDict):
    enabled: bool
    issuer: str
    aud: str
    owner_email: str


class _HubOptions(TypedDict, total=False):
    listen: str
    allowed_cidrs: list[str]
    cloudflare_access: CloudflareAccess


class HubConfig(_HubOptions):
    ingress_mode: IngressMode


class _NodeOptions(TypedDict, total=False):
    icon: str


class NodeConfig(_NodeOptions):
    id: str
    name: str
    tailscale_ip: str
    port: int
    public_key: str
    adapters: list[AdapterId]
    drop_enabled: bool


class NodesRegistry(TypedDict):
    schema: Literal[1]
    hub: HubConfig
    nodes: list[NodeConfig]


class _OptionalThread(TypedDict, total=False):
    thread_id: str


class _TurnOptions(_OptionalThread, total=False):
    workspace_id: str
    model: str
    effort: str
    request_id: str
    media_ids: list[str]
    expected_turn_seq: int


class TurnRequest(_TurnOptions):
    prompt: str


class _Event(TypedDict):
    seq: int
    ts: str
    node_id: str
    adapter_id: AdapterId
    payload: dict[str, object]


class _ThreadEvent(_Event):
    type: ThreadEventType
    thread_id: str


class _Heartbeat(_Event, _OptionalThread):
    type: Literal["heartbeat"]


AgentEvent = _ThreadEvent | _Heartbeat


class AdapterCapabilities(TypedDict):
    supports_approvals: bool
    supports_artifacts: bool


class DropInitRequest(TypedDict):
    name: str
    size: int


class DropInitResponse(DropInitRequest):
    session_id: str
    node_id: str
    chunk_size: int


class DropFinishRequest(TypedDict):
    session_id: str


DropCancelRequest = DropFinishRequest


class DropCancelResponse(TypedDict):
    ok: bool


class DropReceipt(DropInitRequest, DropCancelResponse):
    node_id: str
    saved_at: float


class _MeshIdentity(TypedDict):
    id: str
    name: str
    public_key: str


class MeshPeer(_MeshIdentity):
    tailscale_ip: str
    port: int


class MeshDiscoverResponse(TypedDict):
    peers: list[MeshPeer]


class MeshStateResponse(MeshDiscoverResponse):
    self: MeshPeer


class PairRequest(TypedDict):
    code: str
    peer: MeshPeer


class _PairResponseOptions(TypedDict, total=False):
    local: _MeshIdentity
    peer: MeshPeer
    error: str


class PairResponse(_PairResponseOptions):
    paired: bool


class HandshakeRequest(TypedDict):
    initiator: str
    responder: str
    timestamp: str
    nonce: str
    ephemeral: str
    signature: str


class HandshakeResponse(TypedDict):
    ephemeral: str
    ttl_seconds: int
    signature: str


class ProtocolError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
