"""Provider-authenticated command ingress. No outbound client or free-form actions."""

from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
import time

_DEFAULT = {"enabled": False, "provider": "telegram", "secret": "", "allowed_sender_ids": []}
_CONFIG_BYTES = 16 << 10
_REPLAY_BYTES = 96 << 10
_REPLAY_CAP = 1024
_WINDOW = 300
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DECISION = re.compile(r"/(approve|decline) +([A-Za-z0-9_-]{1,128})(?: +(.{1,1000}))?")
_DENIED = (403, {"error": "forbidden"})


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _parse(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _file(directory, name):
    if not directory:
        raise OSError
    base = Path(directory)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError
    path = base / name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError
    return path, info


def _read(directory, name, limit, default):
    path, info = _file(directory, name)
    if info is None:
        return default
    with path.open("rb") as stream:
        if info.st_size > limit or not os.path.samestat(info, os.fstat(stream.fileno())):
            raise OSError
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise OSError
    return _parse(raw)


def _write(directory, name, limit, value):
    path, _ = _file(directory, name)
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > limit:
        raise ValueError
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(raw)
        os.replace(temp.name, path)
    except OSError:
        Path(temp.name).unlink(missing_ok=True)
        raise


def _validate(cfg):
    if (cfg.keys() != _DEFAULT.keys() or type(cfg["enabled"]) is not bool
            or cfg["provider"] not in ("telegram", "feishu")):
        raise ValueError
    secret, senders = cfg["secret"], cfg["allowed_sender_ids"]
    if (not isinstance(secret, str) or len(secret) > 256 or not secret.isprintable()
            or secret.strip() != secret
            or (cfg["provider"] == "telegram" and not re.fullmatch(r"[A-Za-z0-9_-]*", secret))):
        raise ValueError
    if (not isinstance(senders, list) or len(senders) > 64
            or any(not isinstance(s, str) or not _ID.fullmatch(s) or s == secret for s in senders)
            or len(set(senders)) != len(senders)):
        raise ValueError
    return cfg


def _public(cfg):
    return {"enabled": cfg["enabled"], "provider": cfg["provider"], "has_secret": bool(cfg["secret"]),
            "allowed_sender_ids": cfg["allowed_sender_ids"]}


def _claim_nonce(directory, nonce, timestamp, now):
    # Called under the same lock as configuration. Never evict a still-live
    # nonce, including one first seen with a timestamp ahead of the Hub clock.
    cache = _read(directory, "replay.json", _REPLAY_BYTES, {})
    if any(not re.fullmatch("[a-f0-9]{64}", k) or type(v) is not int for k, v in cache.items()):
        return False
    cache = {k: v for k, v in cache.items() if v >= now}
    key = hashlib.sha256(nonce.encode("ascii")).hexdigest()
    if key in cache or len(cache) >= _REPLAY_CAP:
        return False
    cache[key] = timestamp + _WINDOW
    _write(directory, "replay.json", _REPLAY_BYTES, cache)
    return True


def _authenticated_text(req, cfg, directory):
    secret, senders = cfg["secret"], cfg["allowed_sender_ids"]
    if not cfg["enabled"] or not secret or not senders:
        return None
    if cfg["provider"] == "telegram":
        supplied = req.headers.get("x-telegram-bot-api-secret-token", "")
        if not supplied.isascii() or not hmac.compare_digest(supplied, secret):
            return None
        msg = _parse(req.body)["message"]
        sender = msg["from"]["id"]
        if type(sender) not in (int, str) or str(sender) not in senders:
            return None
        text = msg.get("text")
    else:
        ts = req.headers.get("x-lark-request-timestamp", "")
        nonce = req.headers.get("x-lark-request-nonce", "")
        signature = req.headers.get("x-lark-signature", "")
        now = int(time.time())
        if (not re.fullmatch("[0-9]{10}", ts) or abs(now - int(ts)) > _WINDOW
                or not re.fullmatch("[A-Za-z0-9._-]{1,128}", nonce)
                or not re.fullmatch("[a-fA-F0-9]{64}", signature)):
            return None
        expected = hashlib.sha256((ts + nonce + secret).encode("utf-8") + req.body).hexdigest()
        if not hmac.compare_digest(signature.lower(), expected):
            return None
        data = _parse(req.body)
        event = data.get("event", data)
        sender = event["sender"]["sender_id"]["open_id"]
        if not isinstance(sender, str) or sender not in senders or "encrypt" in data:
            return None
        msg = event["message"]
        if msg.get("message_type", "text") != "text":
            return None
        content = msg["content"]
        if isinstance(content, str):
            content = _parse(content.encode("utf-8"))
        text = content["text"]
        if not _claim_nonce(directory, nonce, int(ts), now):
            return None
    return text if isinstance(text, str) else None


def _command(ctx, text):
    text = text.strip()
    if text == "/status":
        return "status", 200, ctx.status_counts()
    if text == "/inbox":
        pending = ctx.list_inbox()
        items = [{"filtered": True, "summary": "[Filtered]"} if row.get("filtered") else
                 {k: row[k] for k in ("id", "source", "kind")} for row in pending["items"]]
        return "inbox", 200, {"pending_count": pending["pending_count"], "items": items}
    match = _DECISION.fullmatch(text)
    if match and text.isprintable():
        action, item_id, reason = match.groups()
        if action == "approve" and not reason:
            return action, *ctx.resolve_decision(item_id, "accept")
        if action == "decline":
            return action, *ctx.resolve_decision(item_id, "decline", reason=reason or "")
    return "unsupported", 400, {"error": "unsupported_command", "message": "暂不支持自由写指令"}


def register_hub(ctx):
    directory = ctx.data_dir
    lock = Lock()
    audit = deque(maxlen=50)
    closed = False

    def close():
        nonlocal closed
        with lock:
            closed = True
            audit.clear()

    def load():
        if not directory:
            return _DEFAULT
        return _validate(_read(directory, "bridge.json", _CONFIG_BYTES, _DEFAULT))

    def config(req):
        if len(req.body) > _CONFIG_BYTES:
            return 413, {"error": "payload_too_large"}
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            try:
                cfg = load()
                if req.method == "POST":
                    patch = _parse(req.body)
                    if patch.get("secret") == "":
                        del patch["secret"]
                    elif "secret" in patch and patch["secret"] is None:
                        patch["secret"] = ""
                    cfg = _validate({**cfg, **patch})
                    _write(directory, "bridge.json", _CONFIG_BYTES, cfg)
                return _public(cfg)
            except (ValueError, RecursionError):
                return 400, {"error": "invalid_config"}
            except OSError:
                return 503, {"error": "storage_unavailable"}

    def recent(_req):
        with lock:
            return {"events": list(reversed(audit))}

    def inbound(req):
        if len(req.body) > 32 << 10:
            return 413, {"error": "payload_too_large"}
        provider, text = "unknown", None
        with lock:
            if closed:
                return _DENIED
            try:
                cfg = load()
                provider = cfg["provider"]
                text = _authenticated_text(req, cfg, directory)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                pass  # Malformed input and unreadable private state both fail closed.
        # Never wait for a node or MCP handler with the ingress lock held.
        action, status, result = "denied", *_DENIED
        if text is not None:
            try:
                action, status, result = _command(ctx, text)
            except Exception:
                action, status, result = "unavailable", 503, {"error": "hub_unavailable"}
        with lock:
            if not closed:
                audit.append({"at": datetime.now(timezone.utc).isoformat(), "provider": provider,
                              "command": action, "status": status})
        return status, result

    ctx.on_close(close)
    ctx.route("GET", "config", config)
    ctx.route("POST", "config", config)
    ctx.route("GET", "audit", recent)
    ctx.route("POST", "inbound", inbound)
