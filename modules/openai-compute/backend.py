"""Hub backend for the OpenAI-Compatible Compute demo module."""

from http.client import HTTPException
import json
import math
import threading
import time
from urllib import error as urlerror, parse as urlparse, request as urlrequest

_MAX_RESP_BYTES = 1 << 20
_MAX_MODELS = 200
_DEFAULT_LABEL = "Local / OpenAI API"
_DEFAULT_TIMEOUT = 5.0


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _validate_base_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip().rstrip("/")
    if not url or len(url) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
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
        cleaned = mid.replace("\x00", "").strip()[:160]
        if secret and cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            models.append(cleaned)
    return models


def register_hub(ctx):
    lock = threading.Lock()
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirect())
    state = {
        "url": "",
        "checked": False,
        "online": False,
        "latency_ms": None,
        "models": [],
        "error": "",
    }
    closed = False

    def _snapshot(cfg):
        valid = _validate_base_url(cfg.get("base_url"))
        label = _clean_label(cfg.get("provider_label"))
        if valid is None:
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
        url, parts = valid
        with lock:
            same = state["url"] == url
            checked = state["checked"] if same else False
            online = state["online"] if same else False
            latency = state["latency_ms"] if same else None
            models = list(state["models"]) if same else []
            error = state["error"] if same else ""
        return {
            "configured": True,
            "label": label,
            "host": _format_host(parts),
            "checked": checked,
            "online": online,
            "latency_ms": latency,
            "models": models,
            "model_count": len(models),
            "error": error,
        }

    def _store(url, *, online, latency_ms, models, error):
        with lock:
            state["url"] = url
            state["checked"] = True
            state["online"] = online
            state["latency_ms"] = latency_ms
            state["models"] = models
            state["error"] = error

    def on_close():
        nonlocal closed
        with lock:
            closed = True
            state.update(url="", checked=False, online=False, latency_ms=None, models=[], error="")

    def get_models(_req):
        return _snapshot(ctx.get_config() or {})

    def probe(_req):
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
        cfg = ctx.get_config() or {}
        valid = _validate_base_url(cfg.get("base_url"))
        if valid is None:
            snap = _snapshot(cfg)
            snap["error"] = "base_url_not_configured"
            return 503, snap
        base_url, parts = valid
        target = f"{base_url}/models"
        if urlparse.urlsplit(target).netloc != parts.netloc:
            snap = _snapshot(cfg)
            snap["error"] = "invalid_base_url"
            return 400, snap
        raw_key = cfg.get("api_key")
        api_key = raw_key if isinstance(raw_key, str) and raw_key and not any(ord(c) < 32 or ord(c) == 127 for c in raw_key) else ""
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
            _store(base_url, online=False, latency_ms=latency, models=[], error=msg)
            return 502, _snapshot(cfg)
        except TimeoutError:
            latency = max(0, round((time.monotonic() - started) * 1000))
            _store(base_url, online=False, latency_ms=latency, models=[], error="Request timed out")
            return 502, _snapshot(cfg)
        except ValueError:
            latency = max(0, round((time.monotonic() - started) * 1000))
            _store(base_url, online=False, latency_ms=latency, models=[], error="Response exceeded 1 MiB limit")
            return 502, _snapshot(cfg)
        except (urlerror.URLError, HTTPException, OSError):
            latency = max(0, round((time.monotonic() - started) * 1000))
            _store(base_url, online=False, latency_ms=latency, models=[], error="Endpoint unreachable")
            return 502, _snapshot(cfg)
        latency = max(0, round((time.monotonic() - started) * 1000))
        try:
            doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            _store(base_url, online=False, latency_ms=latency, models=[], error="Invalid JSON response")
            return 502, _snapshot(cfg)
        models = _extract_models(doc, api_key)
        if models is None:
            _store(base_url, online=False, latency_ms=latency, models=[], error="Expected JSON with a 'data' list")
            return 502, _snapshot(cfg)
        _store(base_url, online=True, latency_ms=latency, models=models, error="")
        return 200, _snapshot(cfg)

    ctx.on_close(on_close)
    ctx.route("GET", "models", get_models)
    ctx.route("POST", "probe", probe)
