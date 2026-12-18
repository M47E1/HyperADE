"""Remove bearer URLs from display text, never from protocol identities."""

from hashlib import sha256
import json
import re

_ROUTE = r'/api/nodes/([^/\s"\\]+)/artifacts/[^/\s"\\]+/'
_CAP = r"""(?:\[attachment\]|[^\s<>"'\\)\]]+)"""
_ARTIFACT = re.compile(r'(?i)(?:https?://[^/\s"\\]+)?' + _ROUTE + _CAP + r"|\[attachment\](?:[a-z0-9_-]{0,32}_)?[0-9a-f]{32}")
_LEGACY_TAIL = re.compile(r"^(?:[a-z0-9_-]{0,32}_)?[0-9a-f]{32}(?![a-z0-9_-])", re.I)
_STREAM = re.compile(_ROUTE + r"([a-z0-9_-]+|\Z)", re.I)
_ROOT = "/api/nodes/"
_PREFIX = re.compile(r"(?:/api/nodes/[\w-]{0,32}(?:/[a-z]{0,9})?(?:/[\w-]{0,16})?|"
                     + "|".join(_ROOT[:n] for n in range(1, len(_ROOT))) + r")\Z", re.I)
_THREAD = "node_id=? AND adapter_id=? AND thread_id=?"
_DISPLAY = {"text", "delta", "content", "body", "prompt", "summary", "message", "error", "output",
            "stdout", "stderr", "url", "path", "title", "name", "command", "reason",
            "workspace_id", "workspace_name", "worktree_branch"}


def strip_artifacts(text):
    return _ARTIFACT.sub("[attachment]", text) if "/" in text or "[attachment]" in text else text


def strip_legacy_tail(text):
    return _LEGACY_TAIL.sub("", text, count=1)


def mask_chunk(text, prefix, remaining):
    """Carry only a public route prefix or a count of grant characters still due."""
    if remaining:
        end = re.match(r"[a-zA-Z0-9_-]*", text[:remaining]).end()
        remaining = remaining - end if end == len(text) else 0
        text = text[end:]
    if "/" in text or prefix:
        joined = prefix + text

        def mask(match):
            nonlocal remaining
            if match.end() == len(joined):
                # Node grants are node_id + "_" + 32 hex digits.
                remaining = max(0, len(match[1]) + 33 - len(match[2]))
            return joined[match.start():match.start(2)] + "[attachment]"

        safe = _STREAM.sub(mask, joined)
        text = safe[len(prefix):]
        suffix = _PREFIX.search(safe)
        prefix = suffix[0] if suffix else ""
    return text, prefix, remaining


def _chunk(db, key, turn, channel, text, block):
    # A turn may acquire a native ID after its first frame.
    row = db.execute(f"""SELECT rowid, * FROM artifact_streams WHERE {_THREAD} AND channel=?
                         AND (turn_id IN (?, '') OR ?='') ORDER BY turn_id=? DESC, rowid DESC LIMIT 1""",
                     (*key, channel, turn, turn, turn)).fetchone()
    prefix, remaining = "", 0
    if row:
        turn = turn or row["turn_id"]
        prefix, remaining = row["prefix"], row["remaining"]
        # A rich block may be followed by its (possibly longer) legacy echo.
        # Replay the boundary, not the secret bytes, when the prefix matches.
        if not block and row["block_hash"] and sha256(text[:row["block_size"]].encode()).digest() == row["block_hash"]:
            prefix, remaining = row["prior_prefix"], row["prior_remaining"]
        db.execute("DELETE FROM artifact_streams WHERE rowid=?", (row["rowid"],))
    safe, suffix, left = mask_chunk(text, prefix, remaining)
    echo = block and (prefix or remaining or suffix or left)
    if suffix or left or echo:
        digest = sha256(text.encode()).digest() if echo else None
        db.execute("INSERT INTO artifact_streams VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (*key, turn, channel, suffix, left, digest, len(text), prefix, remaining))
    return safe


def _display(value, source=None, safe=None, field=""):
    if isinstance(value, dict):
        return {k: _display(v, source, safe, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_display(v, source, safe, field) for v in value]
    if isinstance(value, str) and field in _DISPLAY:
        return strip_artifacts(safe if value == source else value)
    return value


def strip_event(raw):
    return json.dumps(_display(json.loads(raw)), ensure_ascii=False, separators=(",", ":"))


def clean_payload(db, event):
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return payload
    kind = event["type"]
    key = tuple(event.get(k) or "" for k in ("node_id", "adapter_id", "thread_id"))
    turn = payload.get("turn_id") or payload.get("turnId") or ""
    if not isinstance(turn, str):
        turn = ""
    if kind == "thread.updated" and (initial := payload.get("initial_thread_id")):
        db.execute("UPDATE OR REPLACE artifact_streams SET thread_id=? WHERE " + _THREAD,
                   (key[2], *key[:2], initial))
    if kind in ("turn.started", "turn.completed", "turn.failed", "turn.stopped"):
        if not turn and kind != "turn.started":
            db.execute("DELETE FROM artifact_streams WHERE " + _THREAD, key)
        else:
            db.execute(f"DELETE FROM artifact_streams WHERE {_THREAD} AND turn_id IN (?, '')", (*key, turn))
    source = None
    if kind == "turn.delta":
        source = payload.get("delta") or payload.get("text")
        channel = "thinking" if payload.get("sessionUpdate") == "agent_thought_chunk" else "text"
    elif kind == "turn.block" and isinstance(block := payload.get("block"), dict):
        source = block.get("text")
        channel = block.get("kind")
    if isinstance(source, str):
        safe = _chunk(db, key, turn, channel, source, kind == "turn.block")
        return _display(payload, source, safe)
    return _display(payload)
