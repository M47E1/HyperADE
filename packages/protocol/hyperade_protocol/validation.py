"""Strict JSON codec and validators for common wire messages."""

import ipaddress
import json
import math
import re
from datetime import date
from typing import cast

from .constants import (
    DEFAULT_MAX_JSON_BYTES, EVENT_TYPES, MAX_BLOCKS_BYTES, MAX_TOOL_OUTPUT_BYTES, THREAD_OPTIONAL_EVENTS,
)
from .types import AgentEvent, ContentBlock, Message, NodesRegistry, TurnRequest

_NODE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MEDIA_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_KEY = re.compile(r"^ed25519:[A-Za-z0-9+/=]{43,44}$")
_IP = re.compile(r"[0-9A-Fa-f:.]+")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_CIDR = re.compile(r"^(?:[0-9.]+/(?:[0-9]|[12][0-9]|3[0-2])|[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*/(?:[0-9]|[1-9][0-9]|1[01][0-9]|12[0-8]))$")
_LAN_PREFIXES = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_UTC = re.compile(r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?Z$")


def _check_keys(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            _check_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_keys(item)


def encode_json(value: object) -> bytes:
    """Return compact UTF-8 JSON without non-finite numbers or coerced keys."""
    try:
        _check_keys(value)
        return json.dumps(
            value, allow_nan=False, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep or circular") from exc


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _check_unicode(value: object) -> None:
    if isinstance(value, str):
        if _SURROGATE.search(value):
            raise ValueError("JSON string contains an unpaired surrogate")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_unicode(key)
            _check_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("JSON number exceeds finite float range")
    return value


def decode_json(data: str | bytes, *, max_bytes: int = DEFAULT_MAX_JSON_BYTES) -> object:
    """Read UTF-8 JSON with a byte budget, unique keys and finite numbers."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    if len(data) > max_bytes or (isinstance(data, str) and len(data.encode("utf-8")) > max_bytes):
        raise ValueError("JSON exceeds byte limit")
    try:
        text = data.decode("utf-8") if isinstance(data, bytes) else data
        value = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_finite_float,
            parse_float=_finite_float,
        )
        # Strict UTF-8 already excludes raw surrogates; only escapes can introduce them.
        if "\\u" in text:
            _check_unicode(value)
        return value
    except RecursionError as exc:
        raise ValueError("JSON nesting is too deep") from exc


def _record(value: object, where: str, required: str, optional: str = "") -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object")
    needed = set(required.split())
    if not needed <= value.keys() or value.keys() - needed - set(optional.split()):
        raise ValueError(f"{where} has missing or unexpected fields")
    return value


def _text(value: object, field: str, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value or (pattern is not None and not pattern.fullmatch(value)):
        raise ValueError(f"invalid {field}")
    return value


def validate_node_id(value: object) -> str:
    return _text(value, "node ID", _NODE_ID)


def validate_adapter_id(value: object) -> str:
    return _text(value, "adapter ID", _NODE_ID)


_HANDOFF_REMOTE = re.compile(
    r"(?!.*[\\@?#%\s\x00-\x1f])(?!.*?/(?i:users|home|root)/)"
    r"(?:redacted:[0-9a-f]{64}"
    r"|(?:https?|ssh|git)://(?:\[[0-9a-fA-F:.]+\]|[^:/\[\]]+)(?::[0-9]+)?(?:/.*)?"
    r"|(?!(?i:[a-z]|file|redacted):)(?![.~-])[^/:]+:(?!//|:).+)?"
)


def validate_handoff_remote(value: object) -> str:
    if not isinstance(value, str) or len(value) > 4096 or not _HANDOFF_REMOTE.fullmatch(value):
        raise ValueError("Invalid handoff remote")
    return value


def validate_handoff_text(row: dict) -> None:
    """Shared by the prepare input (two optional lists) and the complete wire record."""
    for field in ("done_items", "open_questions", "constraints"):
        items = row.get(field, [])
        if (not isinstance(items, list) or len(items) > 64
                or any(not isinstance(s, str) or len(s) > 4096 for s in items)):
            raise ValueError(f"Invalid {field}")
    step = _text(row["next_step"], "next_step")
    if not step.strip() or len(step) > 8192:
        raise ValueError("Invalid next_step")


def validate_handoff(value: object) -> dict:
    row = _record(value, "handoff", "schema_version handoff_id created_at repo_ref patch_sha256 patch_bytes "
                  "done_items next_step open_questions constraints source_summary")
    if type(row["schema_version"]) is not int or row["schema_version"] != 1:
        raise ValueError("Unsupported handoff version")
    _text(row["handoff_id"], "handoff_id", re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"))
    date.fromisoformat(_text(row["created_at"], "created_at", _UTC)[:10])
    repo = _record(row["repo_ref"], "repo_ref", "remote branch base_commit")
    validate_handoff_remote(repo["remote"])
    _text(repo["branch"], "branch", re.compile(r"(?![~/]|[A-Za-z]:/)[^\\\s\x00-\x1f]{1,1024}"))
    _text(repo["base_commit"], "base_commit", re.compile(r"[0-9a-f]{40}"))
    if row["patch_sha256"] is not None:
        _text(row["patch_sha256"], "patch_sha256", re.compile(r"[0-9a-f]{64}"))
    if type(row["patch_bytes"]) is not int or not 0 <= row["patch_bytes"] <= 16 << 20:
        raise ValueError("Invalid patch_bytes")
    validate_handoff_text(row)
    source = _record(row["source_summary"], "source_summary", "adapter_id turn_count")
    validate_adapter_id(source["adapter_id"])
    _counts(source, "turn_count")
    _check_unicode(row)
    return row


def validate_nodes_registry(value: object) -> NodesRegistry:
    registry = _record(value, "registry", "schema hub nodes")
    if type(registry["schema"]) is not int or registry["schema"] != 1:
        raise ValueError("schema must be integer 1")
    hub = _record(registry["hub"], "hub", "ingress_mode", "listen allowed_cidrs lan_pair_cidrs cloudflare_access")
    if hub["ingress_mode"] not in ("tailscale-direct", "cloudflare-access"):
        raise ValueError("invalid ingress_mode")
    if "listen" in hub:
        _text(hub["listen"], "listen")
    if "allowed_cidrs" in hub:
        if not isinstance(hub["allowed_cidrs"], list):
            raise ValueError("allowed_cidrs must be an array")
        for cidr in hub["allowed_cidrs"]:
            ipaddress.ip_network(_text(cidr, "CIDR", _CIDR))
    if "lan_pair_cidrs" in hub:
        if not isinstance(hub["lan_pair_cidrs"], list):
            raise ValueError("lan_pair_cidrs must be an array")
        for cidr in hub["lan_pair_cidrs"]:
            network = ipaddress.ip_network(_text(cidr, "LAN pairing CIDR", _CIDR))
            if not any(network.version == lan.version and network.subnet_of(lan) for lan in _LAN_PREFIXES):
                raise ValueError("lan_pair_cidrs must contain only RFC1918 or ULA networks")
    if "cloudflare_access" in hub:
        access = _record(hub["cloudflare_access"], "cloudflare_access", "enabled issuer aud owner_email")
        if type(access["enabled"]) is not bool:
            raise ValueError("cloudflare_access.enabled must be boolean")
        for field in ("issuer", "aud", "owner_email"):
            _text(access[field], field)

    if not isinstance(registry["nodes"], list):
        raise ValueError("nodes must be an array")
    seen: set[str] = set()
    for raw in registry["nodes"]:
        node = _record(raw, "node", "id name tailscale_ip port public_key adapters drop_enabled",
                       "icon kind transport capabilities hub_id reverse_peer_id")
        node_id = validate_node_id(node["id"])
        if node_id in seen:
            raise ValueError("duplicate node ID")
        seen.add(node_id)
        for key in ("hub_id", "reverse_peer_id"):
            if key in node:
                validate_node_id(node[key])
        _text(node["name"], "name")
        if "icon" in node:
            _text(node["icon"], "icon")
        ipaddress.ip_address(_text(node["tailscale_ip"], "tailscale_ip", _IP))
        if type(node["port"]) is not int or not 1024 <= node["port"] <= 65535:
            raise ValueError("port must be an integer in [1024, 65535]")
        _text(node["public_key"], "public_key", _KEY)
        if not isinstance(node["adapters"], list):
            raise ValueError("invalid adapters array")
        for adapter in node["adapters"]:
            validate_adapter_id(adapter)
        if type(node["drop_enabled"]) is not bool:
            raise ValueError("drop_enabled must be boolean")
        if "kind" in node and node["kind"] not in ("host", "endpoint"):
            raise ValueError("invalid persistent node kind")
        if "transport" in node and node["transport"] not in ("loopback", "lan", "tailscale"):
            raise ValueError("invalid persistent node transport")
        if "capabilities" in node:
            caps = _record(node["capabilities"], "capabilities", "", "compute agents drop telemetry")
            if any(type(item) is not bool for item in caps.values()):
                raise ValueError("node capabilities must be booleans")
    return cast(NodesRegistry, registry)


def _counts(row: dict, fields: str) -> None:
    for key in fields.split():
        if key not in row:
            continue
        value = row[key]
        if key == "duration_ms" and type(value) is float and math.isfinite(value) and value >= 0:
            continue
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid {key}")


def validate_content_block(value: object) -> ContentBlock:
    kind = value.get("kind") if isinstance(value, dict) else None
    if kind in ("text", "thinking"):
        block = _record(value, kind, "kind text", "duration_ms" if kind == "thinking" else "")
        if not isinstance(block["text"], str):
            raise ValueError("invalid block text")
    elif kind == "tool_call":
        block = _record(value, kind, "kind call_id name status", "summary duration_ms output truncated")
        _text(block["call_id"], "call_id")
        _text(block["name"], "name")
        if block["status"] not in ("running", "ok", "error"):
            raise ValueError("invalid tool status")
        if not isinstance(block.get("summary", ""), str) or type(block.get("truncated", False)) is not bool:
            raise ValueError("invalid tool summary or truncation flag")
        output = block.get("output", "")
        if not isinstance(output, str) or len(output.encode()) > MAX_TOOL_OUTPUT_BYTES:
            raise ValueError("invalid tool output")
    elif kind == "file_change":
        block = _record(value, kind, "kind path status", "additions deletions")
        _text(block["path"], "path")
        if block["status"] not in ("A", "M", "D", "R"):
            raise ValueError("invalid file status")
    else:
        raise ValueError("unknown content block")
    _counts(block, "duration_ms additions deletions")
    return cast(ContentBlock, block)


def validate_message(value: object) -> Message:
    message = _record(value, "message", "role text", "id blocks meta")
    if message["role"] not in ("user", "assistant", "system") or not isinstance(message["text"], str):
        raise ValueError("invalid message")
    if "id" in message:
        _text(message["id"], "message ID")
    if "blocks" in message:
        blocks = message["blocks"]
        if not isinstance(blocks, list) or len(encode_json(blocks)) > MAX_BLOCKS_BYTES:
            raise ValueError("invalid message blocks")
        for block in blocks:
            validate_content_block(block)
    if "meta" in message:
        counts = "duration_ms input_tokens output_tokens checkpoint_seq files_changed additions deletions"
        meta = _record(message["meta"], "meta", "", "model effort " + counts)
        _counts(meta, counts)
        for key in ("model", "effort"):
            if key in meta:
                _text(meta[key], key)
    return cast(Message, message)


def validate_agent_event(value: object) -> AgentEvent:
    event = _record(value, "event", "seq ts node_id adapter_id type payload", "thread_id")
    ts = _text(event["ts"], "UTC timestamp", _UTC)
    date.fromisoformat(ts[:10])
    if type(event["seq"]) is not int or event["seq"] < 0:
        raise ValueError("seq must be a non-negative integer")
    validate_node_id(event["node_id"])
    validate_adapter_id(event["adapter_id"])
    if event["type"] not in EVENT_TYPES:
        raise ValueError("unknown event type")
    if "thread_id" in event or event["type"] not in THREAD_OPTIONAL_EVENTS:
        _text(event.get("thread_id"), "thread_id")
    if not isinstance(event["payload"], dict):
        raise ValueError("payload must be an object")
    if event["type"] == "turn.block":
        payload = _record(event["payload"], "turn.block", "turn_id op block")
        _text(payload["turn_id"], "turn_id")
        if payload["op"] not in ("append", "upsert") or len(encode_json([payload["block"]])) > MAX_BLOCKS_BYTES:
            raise ValueError("invalid turn.block operation or size")
        block = validate_content_block(payload["block"])
        if payload["op"] == "upsert" and block["kind"] != "tool_call":
            raise ValueError("Only tool calls can be upserted")
    elif event["type"] == "turn.checkpoint":
        payload = event["payload"]
        for key in ("seq", "files_changed", "additions", "deletions"):
            if key in payload and (type(payload[key]) is not int or payload[key] < (1 if key == "seq" else 0)):
                raise ValueError("invalid checkpoint counter")
    elif event["type"] == "inbox.updated":
        payload = event["payload"]
        if "pending_count" in payload and (type(payload["pending_count"]) is not int or payload["pending_count"] < 0):
            raise ValueError("invalid inbox pending_count")
    return cast(AgentEvent, event)


def validate_turn_seq(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("expected_turn_seq must be a non-negative integer")
    return value

def validate_turn_request(value: object) -> TurnRequest:
    turn = _record(value, "turn request", "prompt", "thread_id workspace_id model effort request_id media_ids expected_turn_seq")
    for key, val in turn.items():
        if key == "expected_turn_seq":
            validate_turn_seq(val)
        elif key == "media_ids":
            if not isinstance(val, list) or len(val) > 8:
                raise ValueError("expected up to eight media IDs")
            for item in val:
                _text(item, "media ID", _MEDIA_ID)
        elif not _text(val, key).strip():
            raise ValueError(f"{key} must not be blank")
    return cast(TurnRequest, turn)
