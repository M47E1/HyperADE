"""Provider-authenticated commands and opt-in, sender-only replies."""

from collections import deque
from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPSConnection
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore, Event, Lock, Thread
import time

_DEFAULT = {"enabled": False, "provider": "telegram", "secret": "", "allowed_sender_ids": []}
_TELEGRAM = "api.telegram.org"
_FEISHU = ("open.feishu.cn", "open.larksuite.com")
_OUTBOUND = {"outbound_enabled": False, "telegram_bot_token": "",
             "feishu_tenant_access_token": "", "feishu_host": _FEISHU[0]}
_PRIVATE = ("secret", "telegram_bot_token", "feishu_tenant_access_token")
_CONFIG_BYTES = 16 << 10
_REPLAY_BYTES = 96 << 10
_REPLAY_CAP = 1024
_WINDOW = 300
_REPLY_TIMEOUT = 2.5
_RESPONSE_BYTES = 16 << 10
_TASK_LIMIT = 200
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
    # Keep legacy files and their public shape until reply settings are edited.
    if cfg.keys() & _OUTBOUND.keys():
        cfg = {**_OUTBOUND, **cfg}
        telegram, feishu = cfg["telegram_bot_token"], cfg["feishu_tenant_access_token"]
        if (type(cfg["outbound_enabled"]) is not bool or cfg["feishu_host"] not in _FEISHU
                or not isinstance(telegram, str) or not re.fullmatch(r"(?:[0-9]{1,20}:[A-Za-z0-9_-]{1,235})?", telegram)
                or not isinstance(feishu, str) or not re.fullmatch(r"(?:[A-Za-z0-9._~+/-]{1,2048}={0,2})?", feishu)):
            raise ValueError
    if (cfg.keys() - _OUTBOUND.keys() != _DEFAULT.keys() or type(cfg["enabled"]) is not bool
            or cfg["provider"] not in ("telegram", "feishu")):
        raise ValueError
    secret, senders = cfg["secret"], cfg["allowed_sender_ids"]
    if (not isinstance(secret, str) or len(secret) > 256 or not secret.isprintable()
            or secret.strip() != secret
            or (cfg["provider"] == "telegram" and not re.fullmatch(r"[A-Za-z0-9_-]*", secret))):
        raise ValueError
    private = [cfg.get(key) for key in _PRIVATE]
    if (not isinstance(senders, list) or len(senders) > 64
            or any(not isinstance(s, str) or not _ID.fullmatch(s) or s in private for s in senders)
            or len(set(senders)) != len(senders)):
        raise ValueError
    return cfg


def _public(cfg):
    public = {key: cfg[key] for key in ("enabled", "provider", "allowed_sender_ids")}
    if "outbound_enabled" in cfg:
        public.update(outbound_enabled=cfg["outbound_enabled"], feishu_host=cfg["feishu_host"])
    public.update({"has_" + key: bool(cfg[key]) for key in _PRIVATE if key in cfg})
    return public


def _update(cfg, patch):
    for key in _PRIVATE:
        if patch.get(key) == "":
            del patch[key]
        elif key in patch and patch[key] is None:
            patch[key] = ""
    # Never carry a stored bearer token across regions or silently enable a new provider.
    if (cfg.get("feishu_tenant_access_token") and "feishu_tenant_access_token" not in patch
            and patch.get("feishu_host", cfg["feishu_host"]) != cfg["feishu_host"]):
        raise ValueError
    if cfg.get("outbound_enabled") and patch.get("provider", cfg["provider"]) != cfg["provider"]:
        patch.setdefault("outbound_enabled", False)
    return _validate({**cfg, **patch})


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


def _authenticated(req, cfg, directory):
    """Return (allowlisted sender, text), (None, signed challenge), or no match."""
    secret, senders = cfg["secret"], cfg["allowed_sender_ids"]
    if not cfg["enabled"] or not secret:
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
        if "encrypt" in data:
            return None  # The trusted relay must decrypt and re-sign the exact plaintext.
        if data.get("type") == "url_verification":
            if not _claim_nonce(directory, nonce, int(ts), now):
                return None
            challenge = data.get("challenge")
            if (not isinstance(challenge, str) or not 1 <= len(challenge) <= 256
                    or not challenge.strip() or not challenge.isprintable()
                    or any(cfg.get(k) and cfg[k] in challenge for k in _PRIVATE)):
                return None
            return None, challenge
        event = data.get("event", data)
        sender = event["sender"]["sender_id"]["open_id"]
        if not isinstance(sender, str) or sender not in senders:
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
    return (str(sender), text) if isinstance(text, str) else None


def _reply_text(action, result):
    # Project counts, not arbitrary Hub JSON, IDs, decision reasons or provider text.
    if action in ("approve", "decline"):
        if result.get("already_settled"):
            return "Decision already handled or in progress."
        return "Approval submitted." if action == "approve" else "Decline submitted."
    keys = ("tasks", "running", "nodes", "online") if action == "status" else ("pending_count",)
    parts = []
    for key in keys:
        n = result.get(key)
        parts.append(f"{key}: {n if type(n) is int and 0 <= n < 10**15 else 'N/A'}")
    return " · ".join(parts)[:160]


def _post(host, path, payload, bearer, deadline, cancelled):
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0 or cancelled.is_set():
            raise TimeoutError
        return seconds

    if host not in (_TELEGRAM, *_FEISHU):
        raise ValueError
    # A records only. Reject mixed answers and connect directly to one verified
    # literal; keep the original name for the Host header, SNI and certificate.
    remaining()
    answers = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    remaining()
    ips = [ip_address(addr[0]) for *_, addr in answers]
    if not ips or any(ip.version != 4 or not ip.is_global or ip.is_multicast or ip.is_reserved
                      or str(ip).startswith(("192.0.0.", "192.88.99.")) for ip in ips):
        raise ValueError
    headers = {"Content-Type": "application/json", "Connection": "close"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
        tcp.settimeout(remaining())
        tcp.connect((str(ips[0]), 443))
        tcp.settimeout(remaining())
        with context.wrap_socket(tcp, server_hostname=host) as tls:
            conn = HTTPSConnection(host, timeout=remaining(), context=context)
            conn.auto_open = False  # Never reconnect by name or follow a redirect.
            conn.set_debuglevel(0)
            conn.sock = tls
            tls.settimeout(remaining())
            conn.request("POST", path, json.dumps(payload).encode(), headers)
            tls.settimeout(remaining())
            with conn.getresponse() as response:
                if response.status != 200:
                    return False
                raw = response.read(_RESPONSE_BYTES + 1)
    if len(raw) > _RESPONSE_BYTES:
        return False
    data = _parse(raw)
    if host == _TELEGRAM:
        return data.get("ok") is True
    return type(data.get("code")) is int and data["code"] == 0


def _reply(cfg, sender, action, result, slots, cancelled):
    text = _reply_text(action, result)
    if cfg["provider"] == "telegram":
        token = cfg["telegram_bot_token"]
        if not token or not re.fullmatch(r"[1-9][0-9]{0,19}", sender):
            return "not_configured"
        host, path, bearer = _TELEGRAM, f"/bot{token}/sendMessage", None
        payload = {"chat_id": int(sender), "text": text}
    else:
        bearer = cfg["feishu_tenant_access_token"]
        if not bearer:
            return "not_configured"
        host, path = cfg["feishu_host"], "/open-apis/im/v1/messages?receive_id_type=open_id"
        payload = {"receive_id": sender, "msg_type": "text", "content": json.dumps({"text": text})}

    # Socket timeouts alone do not bound DNS or a trickling response. Bound both
    # the caller's wait and outstanding workers, and never retry a timed-out send.
    deadline = time.monotonic() + _REPLY_TIMEOUT
    outcome = "failed"

    def send():
        nonlocal outcome
        try:
            if _post(host, path, payload, bearer, deadline, cancelled):
                outcome = "sent"
        except TimeoutError:
            outcome = "timeout"
        except Exception:
            pass  # Provider errors can contain the entire request URL or headers.
        finally:
            slots.release()

    worker = Thread(target=send, daemon=True)
    if not slots.acquire(blocking=False):
        return "busy"
    try:
        worker.start()
    except Exception:
        slots.release()
        raise
    worker.join(max(0, deadline - time.monotonic()))
    return "timeout" if worker.is_alive() else outcome


def _command(ctx, text, counts):
    text = text.strip()
    if text == "/status":
        return "status", 200, counts()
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
    counts_lock = Lock()
    cached_counts, valid_until = None, 0
    slots = BoundedSemaphore(4)
    cancelled = Event()
    audit = deque(maxlen=50)
    closed = False

    def counts():
        nonlocal cached_counts, valid_until
        with counts_lock:
            if cached_counts is not None and time.monotonic() < valid_until:
                return cached_counts
            try:
                return ctx.status_counts(limit=_TASK_LIMIT)
            except TypeError as error:
                if error.__traceback__.tb_next is not None:
                    raise  # Never retry a failed projection as an unbounded query.
            # Older Hubs expose only a zero-argument aggregate. Coalesce bursts;
            # the underlying row limit on those Hubs belongs to the projection.
            cached_counts = ctx.status_counts()
            valid_until = time.monotonic() + 2
            return cached_counts

    def close():
        nonlocal closed
        with lock:
            closed = True
            cancelled.set()
            audit.clear()

    def load():
        if not directory:
            return _DEFAULT
        return _validate(_read(directory, "bridge.json", _CONFIG_BYTES, _DEFAULT))

    def config(req):
        nonlocal cancelled
        if len(req.body) > _CONFIG_BYTES:
            return 413, {"error": "payload_too_large"}
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            try:
                cfg = load()
                if req.method == "POST":
                    cfg = _update(cfg, _parse(req.body))
                    _write(directory, "bridge.json", _CONFIG_BYTES, cfg)
                    cancelled.set()
                    cancelled = Event()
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
        provider, message = "unknown", None
        with lock:
            if closed:
                return _DENIED
            try:
                cfg = load()
                provider = cfg["provider"]
                revoked = cancelled
                message = _authenticated(req, cfg, directory)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                pass  # Malformed input and unreadable private state both fail closed.
        # Never wait for a node or MCP handler with the ingress lock held.
        action, status, result = "denied", *_DENIED
        delivery = None
        if message is not None and message[0] is None:
            action, status, result = "url_verification", 200, {"challenge": message[1]}
        elif message is not None:
            sender, text = message
            try:
                action, status, result = _command(ctx, text, counts)
            except Exception:
                action, status, result = "unavailable", 503, {"error": "hub_unavailable"}
            if status == 200 and cfg.get("outbound_enabled") is True and not revoked.is_set():
                try:
                    delivery = _reply(cfg, sender, action, result, slots, revoked)
                except Exception:
                    delivery = "failed"
        with lock:
            if not closed:
                entry = {"at": datetime.now(timezone.utc).isoformat(), "provider": provider,
                         "command": action, "status": status}
                if delivery:
                    entry["outbound"] = delivery
                audit.append(entry)
        return status, result

    ctx.on_close(close)
    ctx.route("GET", "config", config)
    ctx.route("POST", "config", config)
    ctx.route("GET", "audit", recent)
    ctx.route("POST", "inbound", inbound)
