"""Project an agent event onto a small, replay-stable notification."""

from dataclasses import dataclass, field

_TYPES = {
    "turn.completed": ("Turn completed", "info"),
    "turn.failed": ("Turn failed", "error"),
    "turn.approval_required": ("Approval required", "warning"),
    "node.offline": ("Node offline", "warning"),
    "node.online": ("Node online", "info"),
    "ephemeral.expiring": ("Ephemeral node expiring", "warning"),
}


@dataclass(frozen=True)
class NotifyMessage:
    event_type: str
    title: str
    body: str = ""
    node_id: str = ""
    adapter_id: str = ""
    thread_id: str = ""
    dedup_key: tuple = ()
    severity: str = "info"
    timestamp: str = ""
    extra: dict = field(default_factory=dict)


def _clip(value, limit):
    if not isinstance(value, str):
        return ""
    value = value[:limit + 1].encode("utf-8", "replace").decode("utf-8")
    value = "".join(c if c.isprintable() or c in "\n\t" else " " for c in value)
    return value.strip() if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def _canonical(kind):
    return "turn.approval_required" if kind == "approval.requested" else kind


def normalize_agent_event(raw, *, allowed_types=None) -> NotifyMessage | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
        return None
    kind = _canonical(raw["type"])
    if kind not in _TYPES or (
        allowed_types is not None and not any(kind == _canonical(item) for item in allowed_types)
    ):
        return None
    payload = raw.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    node, adapter, thread = (_clip(raw.get(k), 256) for k in ("node_id", "adapter_id", "thread_id"))
    timestamp = _clip(raw.get("ts"), 64)
    approval = kind == "turn.approval_required"
    identity = _clip(payload.get("request_id") if approval else payload.get("turn_id"), 256)
    if approval and not identity:
        identity = _clip(payload.get("approval_id"), 256)
    seq = raw.get("seq")
    seq = seq if type(seq) is int and 0 <= seq <= 2**64 - 1 else None
    default_title, severity = _TYPES[kind]
    title = " ".join((_clip(payload.get("title"), 120) or default_title).split())
    body = next((text for k in ("body", "message", "text", "error", "summary")
                 if (text := _clip(payload.get(k), 1500))), "")
    extra = {"seq": seq} if seq is not None else {}
    if identity:
        extra["request_id" if approval else "turn_id"] = identity
    if identity:
        occurrence = ("id", identity)
    elif seq is not None or timestamp:
        occurrence = ("event", seq, timestamp)
    else:
        occurrence = ("text", title, body)
    return NotifyMessage(kind, title, body, node, adapter, thread,
                         (kind, node, adapter, thread, occurrence), severity, timestamp, extra)
