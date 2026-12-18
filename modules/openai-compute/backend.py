"""Hub backend for the OpenAI-Compatible Compute demo module."""

import hashlib
from http.client import HTTPException
import json
import math
import re
import threading
import time
from urllib import error as urlerror, parse as urlparse, request as urlrequest

_MAX_RESP_BYTES = 1 << 20
_MAX_MODELS = 200
_DEFAULT_LABEL = "Local / OpenAI API"
_DEFAULT_TIMEOUT = 5.0
_UNSET = object()


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _validate_base_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip().rstrip("/")
    if not url or len(url) > 2048 or "?" in url or "#" in url or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
        return None
    try:
        parts = urlparse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or "@" in parts.netloc or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or port == 0):
        return None
    return url, parts


def _format_host(parts):
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = 443 if parts.scheme == "https" else 80
    return f"{host}:{port}" if port is not None and port != default_port else host


def _clamp_timeout(value):
    if type(value) in (int, float) and math.isfinite(value):
        return max(1.0, min(60.0, float(value)))
    return _DEFAULT_TIMEOUT


def _clean_label(value):
    if isinstance(value, str) and value.strip():
        return value.strip().replace("\x00", "")[:80]
    return _DEFAULT_LABEL


def _read_limited(stream, limit, deadline):
    buf = bytearray()
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("probe_timeout")
        chunk = stream.read(min(65536, limit + 1 - len(buf)))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > limit:
            raise ValueError("response_too_large")


def _hex_pat(byte):
    hi, lo = f"{byte:02x}"
    hp = f"[{hi}{hi.upper()}]" if hi.isalpha() else hi
    lp = f"[{lo}{lo.upper()}]" if lo.isalpha() else lo
    return f"%{hp}{lp}"


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _redact_pct_pass(text, secret_bytes, *, plus_space):
    buf = bytearray()
    starts = []
    ends = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "%" and i + 2 < n and text[i + 1] in _HEX_CHARS and text[i + 2] in _HEX_CHARS:
            buf.append(int(text[i + 1:i + 3], 16))
            starts.append(i)
            ends.append(i + 3)
            i += 3
        elif plus_space and ch == "+":
            buf.append(0x20)
            starts.append(i)
            ends.append(i + 1)
            i += 1
        else:
            enc = ch.encode("utf-8")
            buf.extend(enc)
            for _ in enc:
                starts.append(i)
                ends.append(i + 1)
            i += 1
    hay = bytes(buf)
    m = len(secret_bytes)
    pos = hay.find(secret_bytes)
    if pos < 0:
        return text
    out = []
    last = 0
    while pos >= 0:
        s = starts[pos]
        e = ends[pos + m - 1]
        if s >= last:
            out.append(text[last:s])
            out.append("[REDACTED]")
            last = e
        pos = hay.find(secret_bytes, pos + m)
    out.append(text[last:])
    return "".join(out)


def _match_pct_bytes(text, pos, target):
    end = pos + 3 * len(target)
    if end > len(text):
        return False
    for idx, expected in enumerate(target):
        off = pos + 3 * idx
        if text[off] != "%" or text[off + 1] not in _HEX_CHARS or text[off + 2] not in _HEX_CHARS:
            return False
        if int(text[off + 1:off + 3], 16) != expected:
            return False
    return True


def _redact_pct_nfa(text, secret, *, plus_space):
    m = len(secret)
    if m == 0 or not text:
        return text
    lit_sets = []
    byte_sets = []
    for ch in secret:
        lits = {ch}
        if plus_space and ch == " ":
            lits.add("+")
        lit_sets.append(lits)
        byte_sets.append(ch.encode("utf-8"))
    n = len(text)
    pending = {}
    spans = []
    for i in range(n):
        ch = text[i]
        cur = pending.pop(i, None)
        if ch in lit_sets[0] or (ch == "%" and _match_pct_bytes(text, i, byte_sets[0])):
            if cur is None:
                cur = {0: i}
            elif 0 not in cur:
                cur[0] = i
        if not cur:
            continue
        for k, start in cur.items():
            adv = []
            if ch in lit_sets[k]:
                adv.append(i + 1)
            if ch == "%" and _match_pct_bytes(text, i, byte_sets[k]):
                adv.append(i + 3 * len(byte_sets[k]))
            nk = k + 1
            for nxt in adv:
                if nk == m:
                    spans.append((start, nxt))
                else:
                    bucket = pending.setdefault(nxt, {})
                    prev = bucket.get(nk)
                    if prev is None or start < prev:
                        bucket[nk] = start
    if not spans:
        return text
    spans.sort(key=lambda pair: (pair[0], -pair[1]))
    out = []
    last = 0
    for s, e in spans:
        if s >= last:
            out.append(text[last:s])
            out.append("[REDACTED]")
            last = e
        elif e > last:
            last = e
    out.append(text[last:])
    return "".join(out)


def _redact_secret(text, secret):
    if not secret or not text:
        return text
    variants = {secret, urlparse.quote(secret, safe=""), urlparse.quote_plus(secret)}
    for variant in sorted((v for v in variants if v), key=len, reverse=True):
        text = text.replace(variant, "[REDACTED]")
    if "%" in text or (" " in secret and "+" in text):
        if len(secret) <= 256 and "%" in secret:
            text = _redact_pct_nfa(text, secret, plus_space=" " in secret)
        else:
            secret_bytes = secret.encode("utf-8")
            if "%" in text:
                text = _redact_pct_pass(text, secret_bytes, plus_space=False)
            if " " in secret and "+" in text:
                text = _redact_pct_pass(text, secret_bytes, plus_space=True)
    return text


def _config_fingerprint(cfg, valid):
    if valid is None:
        return None
    url, _ = valid
    raw_key = cfg.get("api_key")
    key_part = raw_key if isinstance(raw_key, str) else ""
    label = _clean_label(cfg.get("provider_label"))
    timeout = _clamp_timeout(cfg.get("timeout_sec"))
    material = json.dumps([url, key_part, label, timeout], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(material).digest()


def _extract_models(doc, secret):
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        return None
    models, seen = [], set()
    for entry in doc["data"]:
        if len(models) >= _MAX_MODELS:
            break
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        if not isinstance(mid, str):
            continue
        cleaned = mid.replace("\x00", "").encode("utf-8", errors="replace").decode("utf-8").strip()
        if secret and cleaned:
            cleaned = _redact_secret(cleaned, secret)
        cleaned = cleaned[:160]
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            models.append(cleaned)
    return models


def register_hub(ctx):
    lock = threading.Lock()
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirect())
    state = {
        "fp": None,
        "checked": False,
        "online": False,
        "latency_ms": None,
        "models": [],
        "error": "",
    }
    probe_gen = 0
    closed = False

    def _clear_locked(fp=None):
        state.update(fp=fp, checked=False, online=False, latency_ms=None, models=[], error="")

    def _snapshot_locked(cfg, valid, fp, *, invalidate=True):
        label = _clean_label(cfg.get("provider_label"))
        if valid is None:
            if invalidate and state["fp"] is not None:
                _clear_locked(None)
            return {
                "configured": False,
                "label": label,
                "host": "",
                "checked": False,
                "online": False,
                "latency_ms": None,
                "models": [],
                "model_count": 0,
                "error": "",
            }
        _, parts = valid
        same = state["fp"] is not None and fp is not None and state["fp"] == fp
        if not same and invalidate:
            _clear_locked(fp)
        models = list(state["models"]) if same else []
        return {
            "configured": True,
            "label": label,
            "host": _format_host(parts),
            "checked": state["checked"] if same else False,
            "online": state["online"] if same else False,
            "latency_ms": state["latency_ms"] if same else None,
            "models": models,
            "model_count": len(models),
            "error": state["error"] if same else "",
        }

    def _snapshot(cfg):
        valid = _validate_base_url(cfg.get("base_url"))
        fp = _config_fingerprint(cfg, valid)
        with lock:
            return _snapshot_locked(cfg, valid, fp)

    def _finish(gen, fp, status_code, *, online, latency_ms, models, error):
        current_cfg = ctx.get_config() or {}
        current_valid = _validate_base_url(current_cfg.get("base_url"))
        current_fp = _config_fingerprint(current_cfg, current_valid)
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            if probe_gen == gen and current_fp is not None and current_fp == fp:
                state["fp"] = fp
                state["checked"] = True
                state["online"] = online
                state["latency_ms"] = latency_ms
                state["models"] = models
                state["error"] = error
                return status_code, _snapshot_locked(current_cfg, current_valid, current_fp, invalidate=False)
            snap = _snapshot_locked(current_cfg, current_valid, current_fp)
        if not snap["configured"]:
            return 503, snap
        return (200 if (snap["online"] or not snap["checked"]) else 502), snap

    def on_close():
        nonlocal closed, probe_gen
        with lock:
            closed = True
            probe_gen += 1
            _clear_locked()

    def get_models(_req):
        return _snapshot(ctx.get_config() or {})

    def probe(_req):
        nonlocal probe_gen
        cfg = ctx.get_config() or {}
        valid = _validate_base_url(cfg.get("base_url"))
        fp = _config_fingerprint(cfg, valid)
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            if valid is None:
                probe_gen += 1
                _clear_locked()
                snap = _snapshot_locked(cfg, None, None, invalidate=False)
                snap["error"] = "base_url_not_configured"
                return 503, snap
            if state["fp"] != fp:
                _clear_locked(fp)
            probe_gen += 1
            gen = probe_gen
        base_url, parts = valid
        target = f"{base_url}/models"
        if urlparse.urlsplit(target).netloc != parts.netloc:
            snap = _snapshot(cfg)
            snap["error"] = "invalid_base_url"
            return 400, snap
        raw_key = cfg.get("api_key")
        if raw_key not in (None, ""):
            if (not isinstance(raw_key, str) or raw_key != raw_key.strip()
                    or any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F or ord(c) > 0xFF for c in raw_key)):
                snap = _snapshot(cfg)
                snap["error"] = "invalid_api_key"
                return 400, snap
            api_key = raw_key
        else:
            api_key = ""
        timeout = _clamp_timeout(cfg.get("timeout_sec"))
        headers = {
            "Accept": "application/json",
            "User-Agent": "HyperADE-OpenAI-Compute/0.1",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urlrequest.Request(target, headers=headers, method="GET")
        started = time.monotonic()
        deadline = started + timeout
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = _read_limited(resp, _MAX_RESP_BYTES, deadline)
        except urlerror.HTTPError as exc:
            code = exc.code
            exc.close()
            latency = max(0, round((time.monotonic() - started) * 1000))
            msg = f"Redirect blocked (HTTP {code})" if 300 <= code < 400 else f"HTTP {code}"
            return _finish(gen, fp, 502, online=False, latency_ms=latency, models=[], error=msg)
        except TimeoutError:
            latency = max(0, round((time.monotonic() - started) * 1000))
            return _finish(gen, fp, 502, online=False, latency_ms=latency, models=[], error="Request timed out")
        except ValueError:
            latency = max(0, round((time.monotonic() - started) * 1000))
            return _finish(gen, fp, 502, online=False, latency_ms=latency, models=[], error="Response exceeded 1 MiB limit")
        except (urlerror.URLError, HTTPException, OSError):
            latency = max(0, round((time.monotonic() - started) * 1000))
            return _finish(gen, fp, 502, online=False, latency_ms=latency, models=[], error="Endpoint unreachable")
        latency = max(0, round((time.monotonic() - started) * 1000))
        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return _finish(gen, fp, 502, online=False, latency_ms=latency, models=[], error="Invalid JSON response")
        models = _extract_models(doc, api_key)
        if models is None:
            return _finish(gen, fp, 502, online=False, latency_ms=latency, models=[], error="Expected JSON with a 'data' list")
        return _finish(gen, fp, 200, online=True, latency_ms=latency, models=models, error="")

    ctx.on_close(on_close)
    ctx.route("GET", "models", get_models)
    ctx.route("POST", "probe", probe)
