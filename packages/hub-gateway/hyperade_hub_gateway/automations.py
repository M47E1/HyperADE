"""Owner-managed automations. Signed input can trigger a rule, never select its target."""

from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import date, datetime
import hmac
import inspect
import json
import math
import os
import re
import secrets
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time
from urllib.parse import quote

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_drop.fs import Directory, is_plain_local
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_ops_dx.export_thread import _redact
from hyperade_ops_dx.memory_files import load_workspace_memory
from hyperade_ops_dx.usage_ledger import classify_quota_failure
from hyperade_protocol import decode_json, encode_json, validate_adapter_id, validate_node_id
from hyperade_protocol.extensions import extension_query

from .local import EmbeddedNode, object_body
from .remote import reply

ROOT = "/api/automations"
BRIEF = ROOT + "/brief"
_ID = r"[a-z0-9][a-z0-9_-]{0,47}"
ITEM = re.compile(ROOT + "/(" + _ID + ")")
_RUN = re.compile(ITEM.pattern + "/run")
_RUNS = re.compile(ITEM.pattern + "/runs")
WEBHOOK = re.compile("/api/webhooks/(" + _ID + ")")
WEBHOOK_LIMIT = 256 << 10
_SECRET_LIMIT = 1 << 20
_SECRET_MIN, _SECRET_MAX = 16, 512
_SECRET_UNAVAILABLE = "secret_store_unavailable"
_NAME_LIMIT, _PROMPT_LIMIT = 200, 8192
_NONCE_LIMIT = 10000
_EXCERPT_LIMIT = 240
_TERMINAL_STATES = ("ABORTED", "DONE")
_FALLBACK_PRIORITY = ("codex", "agy-acp", "claude-code", "dsh")
_DISPATCH_FALLBACK_CODES = frozenset({"rate_limited", "target_unavailable", "adapter_offline", "offline", "unavailable"})
_CUSTOM = ("X-HyperADE-Signature-V2", "X-HyperADE-Timestamp", "X-HyperADE-Nonce")
_GITHUB = ("X-Hub-Signature-256", "X-GitHub-Delivery")
_SIGNATURE = re.compile(r"sha256=[a-f0-9]{64}")
_PLACEHOLDER = re.compile(r"\{\{(auto_name|event|body_preview)\}\}")
_MENTION = re.compile(r"(?<![a-z0-9_@])@([a-z0-9][a-z0-9-]{0,31})(?![a-z0-9-])")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_TIME_HHMM = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SCHEDULE_KEYS = frozenset({
    "mode", "time", "every_days", "anchor_date", "days", "notify_desktop", "notify_mobile",
    "fallback_on_429", "fallback_adapter_id",
})
_SCHEDULE_TIMING_KEYS = frozenset({"time", "every_days", "anchor_date", "days"})
_DEFAULTS = dict(enabled=False, interval_s=None, webhook_mode=None, allow_tunnel=False,
                 cooldown_s=60, max_concurrent=1, max_runs_per_hour=10, timeout_s=1800,
                 schedule_json=None)
_FIELDS = (*_DEFAULTS, "name", "trigger_kind", "target_kind", "target_json", "prompt_template")


def _error(status, code):
    return AdapterError(status, code, code)


def _valid_secret(value):
    return isinstance(value, str) and _SECRET_MIN <= len(value) <= _SECRET_MAX and not _CONTROL.search(value)


class _InvalidField(AdapterError):
    """Only static field names and constraints, never the submitted value."""

    def __init__(self, field, reason, code="bad_request"):
        super().__init__(400, code, reason)
        self.field, self.reason = field, reason


class _InvalidThreadTarget(_InvalidField):
    """Only these local validation codes may appear in a run summary."""


def _integer(rule, field, low, high=2**63 - 1):
    value = rule[field]
    if type(value) is not int:
        raise _InvalidField(field, f"{field} must be an integer")
    if value < low:
        raise _InvalidField(field, f"{field} >= {low}")
    if value > high:
        raise _InvalidField(field, f"{field} <= {high}")


def _require_local(target, local_id):
    if target.get("node_id") != local_id:
        raise _InvalidThreadTarget("target.node_id", "Thread automations require the local node",
                                   "remote_thread_automation_unsupported")


def _target_id(target, key, validate):
    try:
        validate(target.get(key))
    except (ValueError, TypeError):
        raise _InvalidField(f"target.{key}", f"Invalid thread target {key}") from None


def _workspace(node, workspace):
    """Preflight known roots; dispatch must also reject an unresolved workspace."""
    root = node.workspace_path(workspace) if workspace and hasattr(node, "workspace_path") else None
    if not root or not is_plain_local(root):
        return None, False
    with suppress(FileNotFoundError):
        (root / ".git").lstat()
        return root, True
    for parent in root.parents:
        with suppress(FileNotFoundError):
            (parent / ".git").lstat()
            raise _InvalidThreadTarget("target.workspace_id", "Use the Git root, not a subdirectory",
                                       "git_subdirectory_unsupported")
    return root, False


def _parse_schedule(raw):
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        parsed = decode_json(raw)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _validate_schedule(rule, now):
    raw = rule.get("schedule_json")
    if isinstance(raw, str):
        try:
            raw = decode_json(raw)
        except (ValueError, RecursionError):
            raise _InvalidField("schedule", "schedule must be a valid JSON object") from None
    if raw is None:
        rule["schedule_json"] = None
        return None
    if not isinstance(raw, dict):
        raise _InvalidField("schedule", "schedule must be a JSON object")
    if raw.keys() - _SCHEDULE_KEYS:
        raise _InvalidField("schedule", "Unexpected schedule fields")
    notify_desktop = raw.get("notify_desktop", True)
    notify_mobile = raw.get("notify_mobile", False)
    if type(notify_desktop) is not bool:
        raise _InvalidField("schedule.notify_desktop", "notify_desktop must be a boolean")
    if type(notify_mobile) is not bool:
        raise _InvalidField("schedule.notify_mobile", "notify_mobile must be a boolean")
    fallback_fields = {}
    if "fallback_on_429" in raw:
        fb = raw["fallback_on_429"]
        if type(fb) is not bool:
            raise _InvalidField("schedule.fallback_on_429", "fallback_on_429 must be a boolean")
        fallback_fields["fallback_on_429"] = fb
    if "fallback_adapter_id" in raw:
        fba = raw["fallback_adapter_id"]
        if fba is not None:
            if not isinstance(fba, str) or not fba.strip():
                raise _InvalidField("schedule.fallback_adapter_id", "fallback_adapter_id must be a valid adapter ID or null")
            try:
                validate_adapter_id(fba)
            except (ValueError, TypeError):
                raise _InvalidField("schedule.fallback_adapter_id", "Invalid fallback_adapter_id") from None
        fallback_fields["fallback_adapter_id"] = fba

    if rule.get("trigger_kind") == "webhook":
        mode = raw.get("mode", "webhook")
        if mode != "webhook" or (raw.keys() & _SCHEDULE_TIMING_KEYS):
            raise _InvalidField("schedule", "Webhook schedule only supports mode webhook and notify flags")
        normalized = {"mode": "webhook", "notify_desktop": notify_desktop, "notify_mobile": notify_mobile, **fallback_fields}
        rule["schedule_json"] = encode_json(normalized).decode()
        return normalized

    mode = raw.get("mode")
    if mode not in ("daily", "every_days", "weekdays", "interval_only"):
        raise _InvalidField("schedule.mode", "schedule.mode must be daily, every_days, weekdays, or interval_only")
    if mode == "interval_only":
        if any(raw.get(key) is not None for key in _SCHEDULE_TIMING_KEYS):
            raise _InvalidField("schedule", "interval_only mode does not accept timing fields")
        normalized = {"mode": "interval_only", "notify_desktop": notify_desktop, "notify_mobile": notify_mobile, **fallback_fields}
        rule["schedule_json"] = encode_json(normalized).decode()
        return normalized

    time_val = "09:00" if raw.get("time") is None else raw["time"]
    if not isinstance(time_val, str) or not _TIME_HHMM.fullmatch(time_val):
        raise _InvalidField("schedule.time", "schedule.time must match HH:MM (00:00-23:59)")
    if mode == "daily":
        if any(raw.get(key) is not None for key in ("every_days", "days", "anchor_date")):
            raise _InvalidField("schedule", "daily mode does not accept every_days, days, or anchor_date")
        normalized = {"mode": "daily", "time": time_val, "notify_desktop": notify_desktop, "notify_mobile": notify_mobile, **fallback_fields}
    elif mode == "every_days":
        if raw.get("days") is not None:
            raise _InvalidField("schedule", "every_days mode does not accept days")
        every_days = raw.get("every_days")
        if type(every_days) is not int or not 1 <= every_days <= 365:
            raise _InvalidField("schedule.every_days", "schedule.every_days must be an integer between 1 and 365")
        anchor_date = raw.get("anchor_date")
        if anchor_date is None:
            anchor_date = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        else:
            if not isinstance(anchor_date, str) or not _ISO_DATE.fullmatch(anchor_date):
                raise _InvalidField("schedule.anchor_date", "schedule.anchor_date must be YYYY-MM-DD")
            try:
                date.fromisoformat(anchor_date)
            except ValueError:
                raise _InvalidField("schedule.anchor_date", "schedule.anchor_date must be a valid calendar date") from None
        normalized = {
            "mode": "every_days", "time": time_val, "every_days": every_days, "anchor_date": anchor_date,
            "notify_desktop": notify_desktop, "notify_mobile": notify_mobile, **fallback_fields,
        }
    else:
        if raw.get("every_days") is not None or raw.get("anchor_date") is not None:
            raise _InvalidField("schedule", "weekdays mode does not accept every_days or anchor_date")
        days = raw.get("days")
        if not isinstance(days, list) or not days or any(type(d) is not int or not 1 <= d <= 7 for d in days):
            raise _InvalidField("schedule.days", "schedule.days must be a non-empty list of integers 1..7")
        normalized = {
            "mode": "weekdays", "time": time_val, "days": sorted(set(days)),
            "notify_desktop": notify_desktop, "notify_mobile": notify_mobile, **fallback_fields,
        }
    rule["schedule_json"] = encode_json(normalized).decode()
    return normalized


def _is_due(row, now):
    last = row["last_triggered_at"]
    sched = _parse_schedule(row["schedule_json"])
    if not sched or sched.get("mode") == "interval_only":
        return now - (row["created_at"] if last is None else last) >= row["interval_s"]
    mode = sched.get("mode")
    if mode not in ("daily", "every_days", "weekdays"):
        return False
    dt = datetime.fromtimestamp(now)
    today = dt.date()
    if mode == "every_days":
        try:
            anchor = date.fromisoformat(sched["anchor_date"])
            step = sched["every_days"]
        except (KeyError, TypeError, ValueError):
            return False
        if type(step) is not int or step < 1:
            return False
        delta = (today - anchor).days
        if delta < 0 or delta % step != 0:
            return False
    elif mode == "weekdays":
        days = sched.get("days")
        if not isinstance(days, list) or dt.isoweekday() not in days:
            return False
    time_str = sched.get("time", "09:00")
    if not isinstance(time_str, str) or not _TIME_HHMM.fullmatch(time_str):
        return False
    hh, mm = int(time_str[:2]), int(time_str[3:5])
    today_target = dt.replace(hour=hh, minute=mm, second=0, microsecond=0, fold=0).timestamp()
    if now < today_target:
        return False
    if last is not None and last >= today_target:
        return False
    if last is None and row["created_at"] > today_target:
        return False
    return True


def _validate(rule, local_id, now=None):
    now = time() if now is None else now
    if (not isinstance(rule.get("name"), str) or not rule["name"].strip()
            or len(rule["name"]) > _NAME_LIMIT or _CONTROL.search(rule["name"])):
        raise _InvalidField("name", f"name must be nonblank, at most {_NAME_LIMIT} characters and free of controls")
    if (not isinstance(rule.get("prompt_template"), str) or not rule["prompt_template"].strip()
            or len(rule["prompt_template"].encode()) > _PROMPT_LIMIT):
        raise _InvalidField("prompt_template", f"prompt_template must be nonblank and <= {_PROMPT_LIMIT} UTF-8 bytes")
    _integer(rule, "cooldown_s", 0)
    _integer(rule, "max_concurrent", 1, 16)
    _integer(rule, "max_runs_per_hour", 1, 1000)
    _integer(rule, "timeout_s", 10, 86400)
    for key in ("enabled", "allow_tunnel"):
        if type(rule[key]) not in (bool, int) or rule[key] not in (0, 1):
            raise _InvalidField(key, f"{key} must be a boolean or 0/1")
    if rule.get("trigger_kind") == "interval":
        if rule["webhook_mode"] is not None:
            raise _InvalidField("webhook_mode", "webhook_mode must be null for interval rules")
        sched = _validate_schedule(rule, now)
        if sched and sched["mode"] in ("daily", "every_days", "weekdays") and rule["interval_s"] is None:
            rule["interval_s"] = 86400
        _integer(rule, "interval_s", 60)
    elif rule.get("trigger_kind") == "webhook":
        if rule["interval_s"] is not None:
            raise _InvalidField("interval_s", "interval_s must be null for webhook rules")
        if rule["webhook_mode"] not in ("custom_v2", "github"):
            raise _InvalidField("webhook_mode", "webhook_mode must be custom_v2 or github")
        _validate_schedule(rule, now)
    else:
        raise _InvalidField("trigger_kind", "trigger_kind must be interval or webhook; cron is not supported")

    target = rule.get("target_json")
    if isinstance(target, str):
        try:
            target = decode_json(target)
        except (ValueError, RecursionError):
            raise _InvalidField("target", "target must be a valid JSON object") from None
    if not isinstance(target, dict):
        raise _InvalidField("target", "target must be a JSON object")
    if rule.get("target_kind") == "room":
        if (target.keys() != {"room_id"} or not isinstance(target["room_id"], str)
                or not re.fullmatch("[a-z0-9_-]+", target["room_id"])):
            raise _InvalidField("target.room_id", "Room target requires only room_id using a-z, 0-9, _ or -")
    elif rule.get("target_kind") == "thread":
        target.setdefault("node_id", local_id)
        _target_id(target, "node_id", validate_node_id)
        _require_local(target, local_id)
        _target_id(target, "adapter_id", validate_adapter_id)
        if target.keys() - {"node_id", "adapter_id", "workspace_id", "thread_id", "model", "effort", "inject_memory"}:
            raise _InvalidField("target", "Unexpected thread target fields")
        if not (target.get("thread_id") or target.get("workspace_id")):
            raise _InvalidField("target", "Thread target requires thread_id or workspace_id")
        if type(target.get("inject_memory", False)) is not bool:
            raise _InvalidField("target.inject_memory", "inject_memory must be a boolean")
        for key in ("workspace_id", "thread_id", "model", "effort"):
            value = target.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip() or _CONTROL.search(value)):
                raise _InvalidField(f"target.{key}", f"{key} must be a nonblank string without controls")
    else:
        raise _InvalidField("target_kind", "target_kind must be room or thread")
    rule["target_json"] = encode_json(target).decode()
    return target


def _public(row, keys):
    item = dict(row)
    item["target"] = decode_json(item.pop("target_json"))
    raw_schedule = item.pop("schedule_json", None)
    if raw_schedule is not None:
        item["schedule"] = decode_json(raw_schedule)
    secret = {"configured": keys is not None and item["id"] in keys}
    if keys is None and item["trigger_kind"] == "webhook":
        secret.update(degraded=True, error=_SECRET_UNAVAILABLE)
    return dict(item, enabled=bool(item["enabled"]), allow_tunnel=bool(item["allow_tunnel"]),
                secret=secret)


def _verify(rule, key, headers, body, now):
    denied = _error(401, "invalid_signature")
    if rule["webhook_mode"] == "custom_v2":
        if headers.keys() != set(_CUSTOM):
            raise denied
        signature, ts, nonce = (headers[k] for k in _CUSTOM)
        if (not re.fullmatch(r"0|[1-9][0-9]{0,18}", ts) or abs(now - int(ts)) > 300
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce)):
            raise denied
        signed = f"v2.{rule['id']}.{ts}.{nonce}.".encode() + body
        expires = int(ts) + 300
    elif rule["webhook_mode"] == "github":
        if headers.keys() - set(_GITHUB):
            raise denied
        signature, nonce = headers.get(_GITHUB[0], ""), headers.get(_GITHUB[1])
        if nonce is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", nonce):
            raise denied
        signed, expires = body, now + 86400
    else:
        raise denied
    expected = "sha256=" + hmac.new(key.encode(), signed, "sha256").hexdigest()
    if not _SIGNATURE.fullmatch(signature) or not hmac.compare_digest(signature, expected):
        raise denied
    return nonce, expires


def _template_mentions(template: str) -> frozenset[str]:
    # A placeholder is a boundary, never part of a nickname.
    return frozenset(_MENTION.findall(_PLACEHOLDER.sub(" ", template).lower()))


def _render(rule, body, key):
    values = {"auto_name": rule["name"], "event": rule["trigger_kind"], "body_preview": ""}
    if body and "{{body_preview}}" in rule["prompt_template"]:
        text = body.decode("utf-8", errors="replace").replace(key, "[REDACTED]")
        preview = _redact(text).encode()[:2048].decode(errors="ignore")
        values["body_preview"] = "[Untrusted webhook data]\n" + preview
    # One pass: never interpret braces in an inserted value.
    return _PLACEHOLDER.sub(lambda match: values[match[1]], rule["prompt_template"])


@dataclass(frozen=True, repr=False)
class _DamagedSecrets:
    # Only a safely read file can be restored byte-for-byte if an explicit repair fails.
    raw: bytes | None = None


@dataclass(frozen=True)
class _Turn:
    task_id: int
    turn_count: int
    thread_id: str
    turn_id: str | None
    start_seq: int


@dataclass(frozen=True)
class _RoomRun:
    room_id: str
    room_epoch: int
    root_id: str


def _public_run(row):
    item = dict(row)
    raw = item.get("digest_json")
    if isinstance(raw, str) and raw:
        with suppress(ValueError, RecursionError):
            parsed = decode_json(raw)
            if isinstance(parsed, dict):
                item["digest"] = parsed
    return item


def _clean_excerpt(text):
    if not isinstance(text, str) or not text.strip():
        return None
    redacted = _redact(text[:8192])
    cleaned = " ".join(redacted.split())
    return cleaned[:_EXCERPT_LIMIT] if cleaned else None


def _excerpt_from_messages(messages):
    if not isinstance(messages, list):
        return None
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        text = msg.get("text")
        if isinstance(text, str) and text.strip():
            return _clean_excerpt(text)
        blocks = msg.get("blocks")
        if isinstance(blocks, list):
            parts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("kind") == "text"
                     and isinstance(b.get("text"), str) and b["text"].strip()]
            if parts:
                return _clean_excerpt("\n".join(parts))
    return None


def _excerpt_from_db(db, node_id, adapter_id, thread_id, turn=None):
    if not (node_id and adapter_id and thread_id):
        return None
    start_seq = turn.start_seq if turn is not None else 0
    rows = db.execute("""SELECT type, payload_json FROM events
                         WHERE node_id=? AND adapter_id=? AND thread_id=? AND seq>?
                           AND type IN ('turn.completed', 'turn.block', 'turn.delta')
                         ORDER BY seq ASC""", (node_id, adapter_id, thread_id, start_seq)).fetchall()
    completed_text = None
    block_parts, delta_parts = [], []
    for row in rows:
        with suppress(ValueError, RecursionError):
            payload = json.loads(row["payload_json"]).get("payload", {})
            if not isinstance(payload, dict):
                continue
            kind = row["type"]
            if kind == "turn.completed" and isinstance(payload.get("text"), str) and payload["text"].strip():
                completed_text = payload["text"]
            elif kind == "turn.block" and isinstance(blk := payload.get("block"), dict):
                if blk.get("kind") == "text" and isinstance(blk.get("text"), str) and blk["text"]:
                    block_parts.append(blk["text"])
            elif kind == "turn.delta" and payload.get("sessionUpdate") != "agent_thought_chunk":
                piece = payload.get("delta") if isinstance(payload.get("delta"), str) else payload.get("text")
                if isinstance(piece, str) and piece:
                    delta_parts.append(piece)
    for candidate in (completed_text, "".join(block_parts), "".join(delta_parts)):
        if cleaned := _clean_excerpt(candidate):
            return cleaned
    idx = db.execute("""SELECT m.body FROM messages_index m
                        JOIN search_threads st ON st.id=m.thread
                        WHERE st.node_id=? AND st.adapter_id=? AND st.thread_id=?
                          AND m.slot LIKE 'reply:%' AND m.seq > ?
                        ORDER BY m.seq DESC, m.id DESC LIMIT 1""",
                     (node_id, adapter_id, thread_id, start_seq)).fetchone()
    return _clean_excerpt(idx["body"]) if idx else None


def _payload_failure_info(payload):
    if not isinstance(payload, dict):
        return None, None
    turn = payload.get("turn")
    nested = turn.get("error") if isinstance(turn, dict) else None
    codes, messages = [], []
    for error in (payload, payload.get("error") or payload.get("last_error"), nested):
        if isinstance(error, str):
            messages.append(error)
        if not isinstance(error, dict):
            continue
        info = error.get("codexErrorInfo")
        if isinstance(info, dict):
            for detail in (info, *info.values()):
                if isinstance(detail, dict) and type(detail.get("httpStatusCode")) in (int, str):
                    codes.append(detail["httpStatusCode"])
        for field in ("code", "error_code", "status", "httpStatusCode", "codexErrorInfo"):
            value = error.get(field)
            if type(value) in (int, str):
                codes.append(re.sub(r"(?<=[a-z])(?=[A-Z])", "_", value) if isinstance(value, str) else value)
        for field in ("message", "additionalDetails", "detail", "reason"):
            if isinstance(error.get(field), str):
                messages.append(error[field])
    code = next((c for c in codes if classify_quota_failure(c, None).is_quota_error), codes[0] if codes else None)
    return code, "\n".join(messages) or None


def _is_dispatch_fallback_error(exc):
    if not isinstance(exc, AdapterError):
        return False
    if exc.status in (429, 503) or exc.code in _DISPATCH_FALLBACK_CODES:
        return True
    return classify_quota_failure(exc.code, getattr(exc, "message", None)).is_quota_error


def _fallback_target(target, fallback_adapter, resolved_workspace=None):
    next_target = {"node_id": target["node_id"], "adapter_id": fallback_adapter}
    ws = target.get("workspace_id") or resolved_workspace
    if ws:
        next_target["workspace_id"] = ws
    if "inject_memory" in target:
        next_target["inject_memory"] = target["inject_memory"]
    return next_target


@dataclass
class _Run:
    run_id: str
    auto_id: str
    worktree_task_id: str | None
    deadline: float
    task: _Turn | None = None
    projection: tuple[int, int, str, float] | None = None
    room: _RoomRun | None = None
    room_status: str | None = None
    dispatching: bool = False
    next_probe: float = 0.0
    probe_step: float = 5.0
    fallback_used: bool = False
    fallback_from: str | None = None
    effective_adapter: str | None = None
    prompt: str | None = None
    epoch: int | None = None

    @property
    def request_id(self) -> str:
        return f"automation-{self.run_id}-fb" if self.fallback_used else f"automation-{self.run_id}"


class Automations:
    """Async room receipts bind a run; only finish_room_run reports its outcome."""

    def __init__(self, hub, *, clock=None, room_dispatch=None):
        self.hub = hub
        self.clock = clock or time
        self.room_dispatch = room_dispatch
        self.room_cancel: Callable[[str, str, int], None] | None = None
        self.path = hub.data / ".hyperade-private" / "automations-secrets.json"
        self.stop_event = Event()
        self._lock = Lock()  # Hold across SQLite commit and file/map finalization, never across dispatch.
        self._running: dict[str, _Run] = {}
        self._draining: dict[str, _Run] = {}

    def _secret_version(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_nlink

    @staticmethod
    def _revisions(db, ids):
        revisions = {}
        for auto_id in ids:
            row = db.execute("SELECT updated_at FROM automations WHERE id=?", (auto_id,)).fetchone()
            revisions[auto_id] = row["updated_at"] if row else None
        return revisions

    def _secrets(self):
        keys, unresolved, version = self._secret_state()
        if isinstance(keys, _DamagedSecrets):
            return None, version
        return {k: v for k, v in keys.items() if k not in unresolved}, version

    def _secret_state(self):
        try:
            self.path.parent.lstat()
            with private_directory(self.path.parent):
                version = self._secret_version()
                raw = read_private(self.path, max_bytes=_SECRET_LIMIT)
        except FileNotFoundError:
            return {}, {}, None
        except (OSError, ValueError):
            return _DamagedSecrets(), {}, None
        try:
            return self._recover_secrets(raw, version)
        except (ValueError, RecursionError):
            return _DamagedSecrets(raw), {}, version
        except OSError:
            return _DamagedSecrets(), {}, None

    def _recover_secrets(self, raw, version):
        keys = decode_json(raw, max_bytes=_SECRET_LIMIT)
        pending = {}
        # The normal format is still {id: secret} (including IDs "keys" and "pending").
        if isinstance(keys, dict) and isinstance(keys.get("keys"), dict):
            keys, pending = keys["keys"], keys.get("pending")
            if not isinstance(pending, dict):
                raise ValueError("Invalid pending secrets")
        if not isinstance(keys, dict) or any(not re.fullmatch(_ID, k) or not _valid_secret(v) for k, v in keys.items()):
            raise ValueError("Invalid automation secrets")
        if not pending:
            return keys, {}, version
        with self.hub.store.transaction() as db:
            revisions = self._revisions(db, pending)
        unresolved = {}
        for auto_id, entry in pending.items():
            if (not re.fullmatch(_ID, auto_id) or not isinstance(entry, dict)
                    or entry.keys() - {"previous_updated_at"} != {"prev", "expected_updated_at", "deleted"}):
                raise ValueError("Invalid pending secret")
            prev, expected, deleted = entry["prev"], entry["expected_updated_at"], entry["deleted"]
            previous = entry.get("previous_updated_at")
            if (prev is not None and not _valid_secret(prev) or type(deleted) is not bool
                    or previous is not None and type(previous) not in (int, float)
                    or deleted and (expected is not None or auto_id in keys)
                    or not deleted and type(expected) not in (int, float)):
                raise ValueError("Invalid secret revision")
            revision = revisions[auto_id]
            if revision == expected:  # Deletion expects an absent row.
                continue
            if "previous_updated_at" not in entry or revision != previous:
                # Neither commit nor rollback is proven. Keep both values quarantined.
                unresolved[auto_id] = entry
            elif prev is None:
                keys.pop(auto_id, None)
            else:
                keys[auto_id] = prev
        if len(unresolved) != len(pending):
            version = self._save(keys, unresolved, version, revisions)
        return keys, unresolved, version

    @contextmanager
    def _stage(self, keys, pending):
        raw = keys.raw if isinstance(keys, _DamagedSecrets) else encode_json(
            {"keys": keys, "pending": pending} if pending else keys)
        if len(raw) > _SECRET_LIMIT:
            raise ValueError("Automation secret storage full")
        with private_directory(self.path.parent, create=True), Directory(self.path.parent) as directory:
            temp = ".token-" + secrets.token_hex(16)

            def publish():
                directory.same_location()
                if os.name == "nt":
                    os.replace(directory.path / temp, directory.path / self.path.name)
                else:
                    os.replace(temp, self.path.name, src_dir_fd=directory.fd, dst_dir_fd=directory.fd)
                return self._secret_version()

            try:
                write_private(self.path.with_name(temp), raw)
                yield publish
            finally:
                with suppress(FileNotFoundError):
                    directory.unlink(temp)

    def _save(self, keys, pending, version, revisions):
        # Recovery/cleanup can race another editor too. Check both sides of the journal.
        with self._stage(keys, pending) as publish, self.hub.store.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._secret_version() != version or self._revisions(db, revisions) != revisions:
                raise _error(409, "secret_revision_conflict")
            return publish()

    def manage(self, method, path, query, patch, *, epoch=None):
        is_brief = path == BRIEF
        run_match = _RUN.fullmatch(path)
        runs = _RUNS.fullmatch(path)
        item = None if is_brief else ITEM.fullmatch(path)
        if query and not runs and not is_brief:
            raise ValueError("Unexpected query")
        if is_brief:
            if method != "GET":
                raise _error(405, "method_not_allowed")
            args = extension_query(query)
            hours_str = args.get("hours", "24")
            if args.keys() - {"hours"} or not re.fullmatch("[0-9]{1,3}", hours_str) or not 1 <= int(hours_str) <= 168:
                raise ValueError("Invalid hours")
            hours = int(hours_str)
            cutoff = self.clock() - hours * 3600
            with self._lock, self.hub.store.transaction() as db:
                rules_count = db.execute("SELECT count(*) FROM automations").fetchone()[0]
                rows = db.execute("""SELECT r.run_id, r.auto_id, a.name AS auto_name, r.status,
                                            r.started_at, r.finished_at, r.summary, r.digest_json,
                                            a.target_kind, a.target_json
                                     FROM automation_runs r
                                     JOIN automations a ON a.id=r.auto_id
                                     WHERE coalesce(r.finished_at, r.started_at) >= ?
                                     ORDER BY coalesce(r.finished_at, r.started_at) DESC, r.rowid DESC
                                     LIMIT 20""", (cutoff,)).fetchall()
            brief_runs = []
            for row in rows:
                entry = {
                    "run_id": row["run_id"],
                    "auto_id": row["auto_id"],
                    "auto_name": row["auto_name"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "summary": row["summary"],
                    "target_kind": row["target_kind"],
                }
                with suppress(ValueError, RecursionError):
                    parsed_target = decode_json(row["target_json"])
                    if isinstance(parsed_target, dict):
                        entry["target"] = parsed_target
                if isinstance(row["digest_json"], str) and row["digest_json"]:
                    with suppress(ValueError, RecursionError):
                        parsed_digest = decode_json(row["digest_json"])
                        if isinstance(parsed_digest, dict):
                            entry["digest"] = parsed_digest
                brief_runs.append(entry)
            return reply({"rules_count": rules_count, "hours": hours, "runs": brief_runs})
        if method == "POST" and run_match:
            if patch:
                raise _InvalidField("automation", "Unexpected automation fields")
            return self.submit(run_match[1], self.hub.mode_epoch() if epoch is None else epoch, manual=True)
        if method == "GET" and path == ROOT:
            keys, version = self._secrets()
            with self.hub.store.transaction() as db:
                rows = db.execute("SELECT * FROM automations ORDER BY created_at DESC, id").fetchall()
                try:
                    if keys is not None and self._secret_version() != version:
                        raise _error(409, "secret_revision_conflict")
                except OSError:
                    keys = None
            return reply({"automations": [_public(row, keys) for row in rows]})
        if method == "GET" and runs:
            args = extension_query(query)
            limit, offset = args.get("limit", "50"), args.get("offset", "0")
            if (args.keys() - {"limit", "offset"} or not re.fullmatch("[0-9]{1,3}", limit)
                    or not 1 <= int(limit) <= 200 or not re.fullmatch("[0-9]{1,10}", offset)):
                raise ValueError("Invalid page")
            with self._lock, self.hub.store.transaction() as db:
                if not db.execute("SELECT 1 FROM automations WHERE id=?", (runs[1],)).fetchone():
                    raise _error(404, "not_found")
                rows = db.execute("""SELECT * FROM automation_runs WHERE auto_id=?
                                     ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?""",
                                  (runs[1], int(limit), int(offset))).fetchall()
            return reply({"runs": [_public_run(row) for row in rows]})
        if not (method == "POST" and (item or path == ROOT) or method == "DELETE" and item):
            raise _error(405, "method_not_allowed")

        auto_id = item[1] if item else patch.pop("id", secrets.token_hex(12))
        if not isinstance(auto_id, str) or not re.fullmatch(_ID, auto_id) or auto_id == "brief":
            raise _InvalidField("id", f"id must match {_ID}")
        with self._lock, self.hub.store.transaction() as db:
            old = db.execute("SELECT * FROM automations WHERE id=?", (auto_id,)).fetchone()
            if item and not old:
                raise _error(404, "not_found")
            if not item and old:
                raise _error(409, "automation_exists")
        if method == "DELETE":
            self._change(auto_id, old, None, None)
            return reply({"ok": True})

        supplied = patch.pop("secret", "")
        if supplied not in (None, "") and not _valid_secret(supplied):
            raise _InvalidField("secret", f"secret must be {_SECRET_MIN}-{_SECRET_MAX} characters without controls")
        if "target" in patch and "target_json" not in patch:
            patch["target_json"] = patch.pop("target")
        if "schedule" in patch and "schedule_json" not in patch:
            patch["schedule_json"] = patch.pop("schedule")
        if "cron" in patch:
            raise _InvalidField("cron", "cron is not supported; use trigger_kind interval or webhook")
        if patch.keys() - set(_FIELDS):
            raise _InvalidField("automation", "Unexpected automation fields")
        now = self.clock()
        rule = dict(old) if old else dict(_DEFAULTS, id=auto_id, created_at=now, last_triggered_at=None)
        # A pending revision must differ from its predecessor even with a frozen/backwards clock.
        rule.update(patch, updated_at=max(now, math.nextafter(old["updated_at"], math.inf)) if old else now)
        # A pure off switch never edits or resolves a legacy target. All other writes validate as usual.
        disabling_only = old is not None and supplied == "" and len(patch) == 1 and patch.get("enabled") is False
        if not disabling_only:
            target = _validate(rule, self.hub.local_id, now)
            if rule["target_kind"] == "thread":
                if target.get("thread_id"):
                    self._thread_target(target)  # May project a thread; no store lock here.
                else:
                    _workspace(self.hub.local, target["workspace_id"])
        keys = self._change(auto_id, old, rule, supplied)
        return reply(_public(rule, keys), 200 if old else 201)

    def _change(self, auto_id, old, rule, supplied):
        before, pending, version = self._secret_state()
        damaged = isinstance(before, _DamagedSecrets)
        if damaged and rule:
            # No implicit reset: timers, disabling and deletion only change SQLite.
            if supplied:
                if (before.raw is None or not old or old["trigger_kind"] != "webhook"
                        or rule["trigger_kind"] != "webhook"):
                    raise _error(503, _SECRET_UNAVAILABLE)
            elif rule["trigger_kind"] == "webhook" and (not old or rule["enabled"] or supplied is None):
                raise _error(503, _SECRET_UNAVAILABLE)
        if auto_id in pending and supplied == "":
            raise _error(409, "secret_revision_conflict")
        previous = {} if damaged else before
        keys = previous.copy()
        if supplied is None or not old and supplied == "":
            keys.pop(auto_id, None)
        elif supplied != "":
            keys[auto_id] = supplied
        stage = nullcontext()
        if keys != previous or auto_id in pending:
            entry = dict(prev=None if auto_id in pending else previous.get(auto_id), deleted=rule is None,
                         previous_updated_at=old["updated_at"] if old else None,
                         expected_updated_at=rule["updated_at"] if rule else None)
            stage = self._stage(keys, pending | {auto_id: entry})
        with stage as publish:
            staged = None
            try:
                with self._lock, self.hub.store.transaction() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute("SELECT * FROM automations WHERE id=?", (auto_id,)).fetchone()
                    if current != old:
                        raise _error(409, "automation_changed" if old else "automation_exists")
                    if (not damaged or publish) and self._secret_version() != version:
                        raise _error(409, "secret_revision_conflict")
                    if damaged and publish and db.execute(
                            "SELECT 1 FROM automations WHERE trigger_kind='webhook' AND id<>?", (auto_id,)).fetchone():
                        # Never erase another rule's key while repairing a corrupt map.
                        raise _error(503, _SECRET_UNAVAILABLE)
                    if rule is None:
                        db.execute("DELETE FROM automations WHERE id=?", (auto_id,))
                    elif old:
                        assignments = ", ".join(f"{k}=:{k}" for k in _FIELDS)
                        db.execute(f"UPDATE automations SET {assignments}, updated_at=:updated_at WHERE id=:id", rule)
                    else:
                        columns = ("id", *_FIELDS, "created_at", "updated_at")
                        db.execute(f"INSERT INTO automations ({','.join(columns)}) VALUES (:{',:'.join(columns)})", rule)
                    if publish:
                        staged = publish()
            except BaseException:
                if staged:
                    self._save(before, pending, staged, {auto_id: entry["previous_updated_at"]})
                raise
            if staged:
                # Already committed. On an interrupted cleanup the next reader consults SQLite.
                pending.pop(auto_id, None)
                with suppress(OSError, ValueError, AdapterError, sqlite3.Error):
                    self._save(keys, pending, staged, {auto_id: entry["expected_updated_at"]})
            return None if damaged and not publish else keys

    def _reserve(self, auto_id, headers, body, tunnel, *, manual=False):
        key = version = None
        if headers is not None:
            try:
                keys, version = self._secrets()
                if keys is not None:
                    key = keys.get(auto_id)
            except (OSError, ValueError, AdapterError, sqlite3.Error):
                raise _error(403, "forbidden") from None
        with self._lock:
            admitted = self._admit(auto_id, headers, body, tunnel, key, version, manual=manual)
            if admitted:
                run = admitted[0]
                self._running[run.run_id] = run
            return admitted

    def _admit(self, auto_id, headers, body, tunnel, key, version, *, manual=False):
        with self.hub.store.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM automations WHERE id=?", (auto_id,)).fetchone()
            now = self.clock()
            nonce = None
            if manual:
                if not row:
                    raise _error(404, "not_found")
            elif headers is not None:
                if (not row or row["enabled"] != 1 or row["trigger_kind"] != "webhook"
                        or tunnel and row["allow_tunnel"] != 1):
                    raise _error(403, "forbidden")
                if not key or self._secret_version() != version:
                    raise _error(403, "forbidden")
                nonce, expires = _verify(row, key, headers, body, now)
            elif not row or row["enabled"] != 1 or row["trigger_kind"] != "interval":
                return None
            last = row["last_triggered_at"]
            if not manual and headers is None and not _is_due(row, now):
                return None  # Another poller or an owner edit won the race.

            db.execute("DELETE FROM webhook_nonces WHERE expires_at <= ?", (now,))
            if headers is not None and db.execute("SELECT count(*) FROM webhook_nonces").fetchone()[0] >= _NONCE_LIMIT:
                raise _error(429, "nonce_store_full")
            if headers is not None and nonce is not None:
                # At exactly ts+300 the signature is still valid but its nonce
                # can already have been swept. Check receipts over its entire window.
                if expires == now and db.execute("""SELECT 1 FROM automation_runs
                        WHERE auto_id=? AND started_at>=? AND dedupe_key=?""",
                        (auto_id, now - 600, nonce)).fetchone():
                    raise _error(409, "replay_detected")
                try:
                    db.execute("INSERT INTO webhook_nonces VALUES (?, ?, ?)", (auto_id, nonce, expires))
                except sqlite3.IntegrityError:
                    raise _error(409, "replay_detected") from None
            if not manual and last is not None and now - last < row["cooldown_s"]:
                raise _error(429, "cooldown")
            running = db.execute("SELECT count(*) FROM automation_runs WHERE auto_id=? AND status='running'",
                                 (auto_id,)).fetchone()[0]
            draining = sum(run.auto_id == auto_id for run in self._draining.values())
            if running + draining >= row["max_concurrent"]:
                raise _error(429, "max_concurrent")
            recent = db.execute("SELECT count(*) FROM automation_runs WHERE auto_id=? AND started_at>?",
                                (auto_id, now - 3600)).fetchone()[0]
            if recent >= row["max_runs_per_hour"]:
                raise _error(429, "max_runs_per_hour")

            run_id = secrets.token_hex(6)
            task_id = f"auto-{auto_id[:8].lower()}-{run_id}" if row["target_kind"] == "thread" else None
            run = _Run(run_id, auto_id, task_id, now + row["timeout_s"])
            if not manual:
                db.execute("UPDATE automations SET last_triggered_at=? WHERE id=?", (now, auto_id))
            dedupe_key = "manual" if manual else nonce
            db.execute("""INSERT INTO automation_runs(run_id,auto_id,worktree_task_id,dedupe_key,started_at)
                          VALUES (?,?,?,?,?)""", (run_id, auto_id, run.worktree_task_id, dedupe_key, now))
        return run, row, key

    def submit(self, auto_id, epoch, *, headers=None, body=b"", tunnel=False, manual=False):
        with self.hub.write_scope(expected_epoch=epoch, allow_demo=False):
            admitted = self._reserve(auto_id, headers, body, tunnel, manual=manual)
            if admitted is None:
                return
            run, rule, key = admitted
            room = rule["target_kind"] == "room"
            dispatch = self.room_dispatch if room else None
            if room and dispatch is None:
                self._finish(run, "failed", "room_runner_unavailable")
                raise _error(501, "room_runner_unavailable")
            try:
                target = decode_json(rule["target_json"])
                schedule = _parse_schedule(rule["schedule_json"])
                if not room:
                    _require_local(target, self.hub.local_id)  # Reject legacy remote rules before acknowledging.
                    _workspace(self.hub.local, target.get("workspace_id"))
                mentions = _template_mentions(rule["prompt_template"]) if room else None
                prompt = _render(rule, body, key)
                if not room:
                    run.prompt = prompt
                    run.epoch = epoch
                    run.effective_adapter = target.get("adapter_id")
                Thread(target=self._execute, args=(run, epoch, target, prompt, dispatch, mentions, schedule),
                       name="hyperade-automation-run", daemon=True).start()
            except _InvalidThreadTarget as exc:
                self._finish(run, "failed", exc.code)
                raise
            except Exception:
                self._finish(run, "failed")
                raise _error(503, "dispatch_failed") from None
            return reply({"run_id": run.run_id, "status": "running"}, 202)

    def _guard(self, run):
        if self.clock() >= run.deadline:
            raise TimeoutError
        if self.hub.closed.is_set():
            raise _error(503, "hub_closing")
        with self.hub.store.transaction() as db:
            if not db.execute("""SELECT 1 FROM automation_runs r JOIN automations a ON a.id=r.auto_id
                                 WHERE r.run_id=? AND r.status='running'
                                   AND (a.enabled=1 OR r.dedupe_key='manual')""",
                              (run.run_id,)).fetchone():
                raise _error(409, "run_cancelled")

    def _thread_target(self, target):
        hub = self.hub
        _require_local(target, hub.local_id)
        node_id, adapter = target["node_id"], target["adapter_id"]
        base = f"/api/nodes/{node_id}/agents/{adapter}"
        node, path = hub.route_node("POST", base + "/turns", "")
        if node is None:
            raise _error(404, "target_unavailable")
        workspace = target.get("workspace_id")
        if not workspace:
            tid = target.get("thread_id")
            if not tid:
                raise _error(400, "workspace_required")
            if isinstance(node, EmbeddedNode):
                detail_path = path.removesuffix("/turns") + "/threads/" + quote(tid, safe="")
                _, detail = hub.read_agent(node_id, node, detail_path)
                if not detail:
                    raise _error(404, "thread_not_found")
                workspace = detail.get("workspace_id")
                if not workspace and node.app.list_workspaces(adapter):
                    # Never let an adapter silently fall back to a default checkout.
                    raise _error(409, "workspace_required")
        root, git = _workspace(node, workspace)
        if workspace and not root:
            raise _error(404, "workspace_not_found")
        if git and target.get("thread_id"):
            raise _InvalidThreadTarget("target.thread_id", "A Git worktree requires a new thread",
                                       "thread_id_incompatible_with_worktree")
        return node, path, workspace, root, git

    def _local_online_adapters(self):
        node = self.hub.local
        catalog = getattr(node, "adapters", None)
        if not isinstance(catalog, dict):
            return []
        online = []
        for aid, meta in catalog.items():
            if not isinstance(aid, str) or not aid:
                continue
            if not isinstance(meta, dict) and callable(getattr(meta, "health", None)):
                try:
                    meta = meta.health()
                except Exception:
                    continue
            if isinstance(meta, dict) and meta.get("online") is not False:
                online.append(aid)
        return online

    def _resolve_thread_workspace(self, target):
        node_id, adapter, tid = target.get("node_id"), target.get("adapter_id"), target.get("thread_id")
        if not (node_id and adapter and tid):
            return None
        try:
            detail_path = f"/api/nodes/{node_id}/agents/{adapter}/threads/{quote(tid, safe='')}"
            node, route = self.hub.route_node("GET", detail_path, "")
            if node is None or not isinstance(node, EmbeddedNode):
                return None
            _, detail = self.hub.read_agent(node_id, node, route)
            ws = detail.get("workspace_id") if isinstance(detail, dict) else None
            return ws if isinstance(ws, str) and ws.strip() else None
        except Exception:
            return None

    def _pick_fallback_adapter(self, primary_adapter, sched):
        online = [aid for aid in self._local_online_adapters() if aid != primary_adapter]
        if not online:
            return None
        preferred = sched.get("fallback_adapter_id") if isinstance(sched, dict) else None
        if isinstance(preferred, str) and preferred and preferred != primary_adapter and preferred in online:
            return preferred
        for aid in _FALLBACK_PRIORITY:
            if aid in online:
                return aid
        return online[0]

    def _read_live_excerpt(self, node_id, adapter_id, thread_id):
        if not (node_id and adapter_id and thread_id):
            return None
        try:
            tid = quote(thread_id, safe="")
            path = f"/api/nodes/{node_id}/agents/{adapter_id}/threads/{tid}"
            node, target = self.hub.route_node("GET", path, "")
            if node is None or node is not self.hub.local or not isinstance(node, EmbeddedNode):
                return None
            response, detail = self.hub.read_agent(node_id, node, target)
            if not response or response[0] != 200 or not isinstance(detail, dict):
                return None
            return _excerpt_from_messages(detail.get("messages"))
        except Exception:
            return None

    def _thread(self, run, epoch, target, prompt):
        hub = self.hub
        node, path, workspace, root, git = self._thread_target(target)
        node_id, adapter = target["node_id"], target["adapter_id"]
        run.effective_adapter = adapter
        args = {k: target[k] for k in ("thread_id", "workspace_id", "model", "effort") if target.get(k)}
        if workspace:
            args["workspace_id"] = workspace
            memory = load_workspace_memory(root, inject_memory=target.get("inject_memory", False))
            if memory:
                prompt += "\n\n" + memory
            if git:
                self._guard(run)
                # NodeApp calls create_worktree(root, data_dir, task_id=...) and registers
                # the result with this adapter. Never fall back to the source on failure.
                tree = node.app.worktrees(adapter, workspace, "create", task_id=run.worktree_task_id)
                if not tree.get("workspace_id") or tree["workspace_id"] == workspace:
                    raise _error(409, "worktree_unavailable")
                args["workspace_id"] = tree["workspace_id"]
        self._guard(run)
        request_id = run.request_id
        raw = encode_json(dict(args, prompt=prompt, request_id=request_id))
        headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        start_seq = hub.log.cursor()
        self._begin_dispatch(run)
        status, _, data = hub.task_request(node_id, node, path, headers, raw, expected_epoch=epoch)
        if status in (408, 504):
            raise TimeoutError
        if not 200 <= status < 300:
            err_code = err_msg = None
            with suppress(ValueError, RecursionError):
                parsed = decode_json(data)
                if isinstance(parsed, dict):
                    err_code = parsed.get("error") or parsed.get("code")
                    err_msg = parsed.get("message") or parsed.get("detail")
            if status == 429 or classify_quota_failure(err_code, err_msg).is_quota_error:
                raise _error(429, "rate_limited")
            if status == 503 or (isinstance(err_code, str) and err_code in _DISPATCH_FALLBACK_CODES):
                code = err_code if isinstance(err_code, str) and err_code in _DISPATCH_FALLBACK_CODES else "adapter_offline"
                raise _error(status, code)
            raise _error(status, "dispatch_failed")
        receipt = object_body(data)
        if receipt.get("status") == "timeout":
            raise TimeoutError
        if (not receipt.get("thread_id") or receipt.get("accepted") is False
                or receipt.get("status") in ("aborted", "cancelled", "failed", "stopped")):
            raise _error(502, "invalid_receipt")
        # The receipt is NOT a completion. Pin this exact turn, not the next
        # command sent to the same thread. Task IDs survive thread.updated aliases.
        with hub.store.transaction() as db:
            binding = db.execute("""SELECT r.task_id, r.turn_count, r.turn_id FROM task_receipts r
                                    JOIN tasks t ON t.id=r.task_id
                                    WHERE t.node_id=? AND t.adapter_id=? AND r.request_id=?""",
                                 (node_id, adapter, request_id)).fetchone()
            if not binding:
                raise _error(502, "unconfirmed_receipt")
        self._bind(run, task=_Turn(binding["task_id"], binding["turn_count"], receipt["thread_id"],
                                   binding["turn_id"], start_seq))

    def _execute(self, run, epoch, target, prompt, room_dispatch, mentions, schedule=None):
        try:
            with self.hub.write_scope(expected_epoch=epoch, allow_demo=False):
                self._guard(run)
                if room_dispatch is None:
                    try:
                        self._thread(run, epoch, target, prompt)
                        return
                    except Exception as exc:
                        if (not run.fallback_used and self.clock() < run.deadline
                                and isinstance(schedule, dict) and schedule.get("fallback_on_429") is True
                                and _is_dispatch_fallback_error(exc)):
                            primary = target.get("adapter_id")
                            fallback = self._pick_fallback_adapter(primary, schedule)
                            if fallback:
                                resolved_ws = target.get("workspace_id") or self._resolve_thread_workspace(target)
                                fb_target = _fallback_target(target, fallback, resolved_workspace=resolved_ws)
                                if fb_target.get("workspace_id") or fb_target.get("thread_id"):
                                    with self._lock:
                                        if self._running.get(run.run_id) is not run:
                                            raise TimeoutError
                                        run.fallback_used = True
                                        run.fallback_from = primary
                                        run.effective_adapter = fallback
                                        run.task = None
                                        run.projection = None
                                        if run.worktree_task_id and not run.worktree_task_id.endswith("-fb"):
                                            run.worktree_task_id = f"{run.worktree_task_id}-fb"
                                    self._thread(run, epoch, fb_target, prompt)
                                    return
                        raise
                args = (target["room_id"], prompt, run.run_id)
                self._begin_dispatch(run)
                try:
                    inspect.signature(room_dispatch).bind(*args, mentions=mentions)
                except (TypeError, ValueError):
                    result = room_dispatch(*args)  # Legacy three-argument dispatcher.
                else:
                    result = room_dispatch(*args, mentions=mentions)
                if isinstance(result, dict) and result.get("status") == "timeout":
                    raise TimeoutError
                if result is False or isinstance(result, dict) and (
                        result.get("ok") is False or result.get("status") == "failed"):
                    raise _error(502, "dispatch_failed")
                if isinstance(result, dict) and result.get("async") is True:
                    if result["room_id"] != target["room_id"] or type(result["room_epoch"]) is not int:
                        raise _error(502, "invalid_receipt")
                    self._bind(run, room=_RoomRun(result["room_id"], result["room_epoch"],
                                                  result.get("root_id") or "run-" + run.run_id))
                    return
                self._finish(run, "ok")
        except Exception as exc:
            if not self.hub.closed.is_set():
                timeout = isinstance(exc, TimeoutError) or getattr(exc, "status", None) in (408, 504)
                reason = exc.code if isinstance(exc, _InvalidThreadTarget) else None
                if timeout:
                    err_code = "timeout"
                elif isinstance(exc, AdapterError) and (exc.status == 429 or exc.code == "rate_limited"):
                    err_code = "rate_limited"
                elif isinstance(exc, _InvalidThreadTarget):
                    err_code = exc.code
                elif isinstance(exc, AdapterError) and exc.code in _DISPATCH_FALLBACK_CODES:
                    err_code = exc.code
                else:
                    err_code = "dispatch_failed"
                self._finish(run, "timeout" if timeout else "failed", reason, error_code=err_code)
        finally:
            with self._lock:
                run.dispatching = False
                if run.task is None and run.room is None and self._draining.get(run.run_id) is run:
                    del self._draining[run.run_id]

    def _begin_dispatch(self, run):
        with self._lock:
            if self._running.get(run.run_id) is not run:
                raise TimeoutError
            run.dispatching = True

    def _enqueue_drain(self, run):
        run.probe_step = 5.0
        run.next_probe = self.clock() + run.probe_step
        self._draining[run.run_id] = run

    def _confirmed_room_status(self, run):
        # Check the deadline under the lock as soon as both receipt and callback exist, in either order.
        if run.room_status and self.clock() >= run.deadline:
            run.room_status = "timeout"
        return run.room_status

    def _bind(self, run, *, task=None, room=None):
        with self._lock:
            run.task, run.room, run.dispatching = task, room, False
            late = self._running.get(run.run_id) is not run
            status = self._confirmed_room_status(run)
            drain = late and not status and not self.hub.closed.is_set() and (task is not None or room is not None)
            if drain:
                self._enqueue_drain(run)
            elif late and status:
                if self._draining.get(run.run_id) is run:
                    del self._draining[run.run_id]
                return
        if status:
            self._finish(run, status, deadline_checked=True)
        elif drain:
            self._cancel(run)  # Timed out before the receipt. Hold slot until ended; do not resurrect.

    def finish_room_run(self, run_id: str, status: str, summary: str | None = None) -> None:
        """Only accept terminal state, never runner output. A callback can beat dispatch."""
        if status not in ("ok", "failed") or self.hub.closed.is_set():
            return
        with self._lock:
            run = self._running.get(run_id) or self._draining.get(run_id)
            if not run or run.worktree_task_id is not None or run.room_status is not None:
                return
            run.room_status = status  # At most one pending result per admitted room run.
            if run.room is None:
                return
            if run_id in self._draining:
                del self._draining[run_id]  # Already settled as timeout.
                return
            status = self._confirmed_room_status(run)
        self._finish(run, status, deadline_checked=True)

    def _finish(self, run, status, reason=None, *, deadline_checked=False, error_code=None):
        # Never persist adapter output, exceptions, prompts or incoming headers.
        live_excerpt = None
        if status == "ok" and run.task is not None and not self.hub.closed.is_set():
            adapter_hint = run.effective_adapter
            if not adapter_hint:
                with suppress(Exception), self.hub.store.transaction() as db:
                    trow = db.execute("SELECT target_json FROM automations WHERE id=?", (run.auto_id,)).fetchone()
                    if trow:
                        parsed = decode_json(trow["target_json"])
                        if isinstance(parsed, dict):
                            adapter_hint = parsed.get("adapter_id")
            if adapter_hint:
                live_excerpt = self._read_live_excerpt(self.hub.local_id, adapter_hint, run.task.thread_id)
        auto_meta = None
        with self._lock:
            if self._running.get(run.run_id) is not run:
                return
            with self.hub.store.transaction() as db:
                now = self.clock()
                # Commit time is not completion time for an already reconciled receipt.
                if not deadline_checked and now >= run.deadline:
                    status, reason, error_code = "timeout", None, "timeout"
                summary = f"Automation {run.run_id}: {reason or status}"
                auto_row = db.execute(
                    "SELECT name, target_kind, target_json, schedule_json FROM automations WHERE id=?",
                    (run.auto_id,),
                ).fetchone()
                digest = {}
                target_obj = {}
                target_kind = auto_row["target_kind"] if auto_row is not None else None
                if auto_row is not None and auto_row["target_json"]:
                    with suppress(ValueError, RecursionError):
                        parsed_t = decode_json(auto_row["target_json"])
                        if isinstance(parsed_t, dict):
                            target_obj = parsed_t
                bound_thread_id = (run.task.thread_id if run.task is not None else None) or target_obj.get("thread_id")
                effective_adapter = run.effective_adapter or target_obj.get("adapter_id")
                target_node_id = target_obj.get("node_id") or (self.hub.local_id if target_kind == "thread" else None)
                if target_kind == "thread":
                    if effective_adapter:
                        digest["target_adapter"] = effective_adapter
                    if target_node_id:
                        digest["node_id"] = target_node_id
                    if bound_thread_id:
                        digest["thread_id"] = bound_thread_id
                    if run.fallback_from:
                        digest["fallback_from"] = run.fallback_from
                if status != "ok":
                    code = error_code or ("timeout" if status == "timeout" else (reason or "failed"))
                    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code):
                        digest["error_code"] = code
                elif target_kind == "thread" and bound_thread_id:
                    excerpt = live_excerpt
                    if excerpt is None:
                        with suppress(Exception):
                            excerpt = _excerpt_from_db(db, target_node_id, effective_adapter, bound_thread_id, run.task)
                    if excerpt:
                        digest["excerpt"] = excerpt
                digest_json = encode_json(digest).decode() if digest else None
                changed = db.execute("""UPDATE automation_runs SET status=?, finished_at=?, summary=?, digest_json=?
                                        WHERE run_id=? AND status='running'""",
                                     (status, now, summary, digest_json, run.run_id)).rowcount
                if changed and auto_row is not None:
                    auto_meta = (
                        auto_row["name"],
                        auto_row["target_kind"],
                        auto_row["target_json"],
                        auto_row["schedule_json"],
                        run.task.thread_id if run.task is not None else None,
                        effective_adapter,
                        run.fallback_from,
                    )
            drain = status == "timeout" and (
                run.task is not None or (run.room is not None and not run.room_status) or run.dispatching
            )
            cancel_now = drain and (run.task is not None or run.room is not None)
            if drain:
                self._enqueue_drain(run)
            run.prompt = None
            del self._running[run.run_id]
        if changed and not self.hub.demo_mode and not self.hub.closed.is_set():
            notify_desktop, notify_mobile = True, True
            (auto_name, target_kind, target_json, schedule_json,
             bound_thread_id, effective_adapter, fallback_from) = auto_meta or ("", None, None, None, None, None, None)
            if schedule_json is not None:
                sched = _parse_schedule(schedule_json) or {}
                notify_desktop = bool(sched.get("notify_desktop", True))
                notify_mobile = bool(sched.get("notify_mobile", False))
            if notify_mobile:
                try:
                    self.hub.notify_store.dispatch_event({
                        "type": "turn.completed" if status == "ok" else "turn.failed",
                        "node_id": "hub", "adapter_id": "automation",
                        "payload": {"turn_id": run.run_id, "title": "HyperADE automation", "summary": summary},
                    })
                except Exception:
                    pass  # The run is final even if the notification queue is unavailable.
            if auto_meta is not None and getattr(self.hub, "log", None) is not None:
                payload = {
                    "auto_id": run.auto_id,
                    "auto_name": auto_name[:200],
                    "run_id": run.run_id,
                    "status": status,
                    "target_kind": target_kind,
                    "notify_desktop": bool(notify_desktop),
                }
                with suppress(ValueError, RecursionError):
                    target = decode_json(target_json) if target_json else {}
                    if isinstance(target, dict):
                        if target_kind == "thread":
                            if target.get("node_id"):
                                payload["node_id"] = target["node_id"]
                            adapter_val = effective_adapter or target.get("adapter_id")
                            if adapter_val:
                                payload["adapter_id"] = adapter_val
                                payload["target_adapter"] = adapter_val
                            if fallback_from:
                                payload["fallback_from"] = fallback_from
                            thread_id = bound_thread_id or target.get("thread_id")
                            if thread_id:
                                payload["thread_id"] = thread_id
                        elif target_kind == "room" and target.get("room_id"):
                            payload["room_id"] = target["room_id"]
                try:
                    self.hub.log.add({
                        "type": "automation.run_finished",
                        "ts": utc_now(),
                        "node_id": "hub",
                        "adapter_id": "system",
                        "payload": payload,
                    })
                except Exception:
                    pass
        if cancel_now:
            self._cancel(run)

    def _cancel(self, run):
        # Stop requests can synchronously publish terminal events. Hold neither lock.
        if run.room:
            if self.room_cancel is not None:
                with suppress(Exception):
                    self.room_cancel(run.room.room_id, run.run_id, run.room.room_epoch)
            return
        try:
            ended = self._stop_thread(run)
        except Exception:
            return  # Conflicts or unknown delivery: keep the slot until the turn ends.
        if ended:
            with self._lock:
                if self._draining.get(run.run_id) is run:
                    del self._draining[run.run_id]

    def _stop_thread(self, run):
        """Return True only if this exact turn is already gone, not just on stop ACK."""
        with self.hub.store.transaction() as db:
            row = self._turn_row(db, run)
        if (not row or row["node_id"] != self.hub.local_id or row["turn_count"] != run.task.turn_count
                or row["state"] in _TERMINAL_STATES):
            return True
        tid = quote(row["thread_id"], safe="")
        path = f"/api/nodes/{row['node_id']}/agents/{row['adapter_id']}/threads/{tid}/stop"
        node, target = self.hub.route_node("POST", path, "")
        if node is None or node is not self.hub.local:
            return True
        instance = getattr(node.app if isinstance(node, EmbeddedNode) else node, "instance_id", None)
        if instance and row["node_instance_id"] and instance != row["node_instance_id"]:
            return True
        if row["turn_seq"] is None:
            return False  # A legacy receipt cannot safely stop a recycled thread.
        raw = encode_json({"expected_turn_seq": row["turn_seq"]})
        headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        status, _, data = node.request("POST", target, headers, raw)
        if not 200 <= status < 300:
            return False  # 404/409 (e.g. thread_busy, steer stale_turn_seq, mid-cancel) never prove termination.
        result = object_body(data)
        return result.get("running") is False or result.get("status") in (
            "completed", "failed", "cancelled", "canceled", "interrupted", "aborted", "stopped")

    def _probe_thread(self, run):
        """Actively reconcile a long-draining thread outside locks when a terminal event was dropped."""
        with self.hub.store.transaction() as db:
            row = self._turn_row(db, run)
        if (not row or row["node_id"] != self.hub.local_id or row["turn_count"] != run.task.turn_count
                or row["state"] in _TERMINAL_STATES):
            return True
        tid = quote(row["thread_id"], safe="")
        path = f"/api/nodes/{row['node_id']}/agents/{row['adapter_id']}/threads/{tid}"
        node, target = self.hub.route_node("GET", path, "")
        if node is None or node is not self.hub.local:
            return False
        try:
            response, detail = self.hub.read_agent(row["node_id"], node, target)
        except Exception:
            return False
        if not response or response[0] != 200 or not isinstance(detail, dict):
            return False
        d_inst = detail.get("node_instance_id")
        if d_inst and row["node_instance_id"] and d_inst != row["node_instance_id"]:
            return False
        d_seq = detail.get("turn_seq")
        if row["turn_seq"] is not None and (type(d_seq) is not int or d_seq < row["turn_seq"]):
            return False
        return detail.get("running") is False

    def reconcile_stale_runs(self):
        with self._lock:
            with self.hub.store.transaction() as db:
                db.execute("""UPDATE automation_runs SET status='failed', finished_at=?, summary='hub_restarted'
                              WHERE status='running'""", (self.clock(),))
            self._running.clear()
            self._draining.clear()

    def observe_turn(self, key, *, replacing=False):
        """Gateway holds its publication lock. Snapshot the committed task, not the raw event."""
        if not (self._running or self._draining) or key[0] != self.hub.local_id:
            return
        with suppress(sqlite3.Error), self._lock, self.hub.store.transaction() as db:
            row = db.execute("""SELECT t.id, t.turn_count, t.state, r.request_id FROM tasks t
                                JOIN task_receipts r ON r.task_id=t.id AND r.turn_count=t.turn_count
                                JOIN task_runs tr ON tr.task_id=t.id
                                WHERE t.node_id=? AND t.adapter_id=? AND (t.thread_id=? OR tr.initial_thread_id=?)
                                  AND t.revoked=0 AND r.request_id LIKE 'automation-%'""", (*key, key[2])).fetchone()
            if row and (replacing or row["state"] in _TERMINAL_STATES):
                raw_req = row["request_id"]
                run_id = raw_req.removeprefix("automation-").removesuffix("-fb")
                run = self._running.get(run_id) or self._draining.get(run_id)
                # Replacing the thread or seeing a duplicate must not re-date an earlier terminal.
                if run and raw_req == run.request_id and (not run.projection or run.projection[2] not in _TERMINAL_STATES):
                    run.projection = (row["id"], row["turn_count"], row["state"], self.clock())

    @staticmethod
    def _turn_row(db, run):
        turn = run.task
        return db.execute("""SELECT t.node_id, t.node_generation, t.adapter_id, t.thread_id, t.workspace_id,
                                    t.state, t.turn_count, t.last_error,
                                    r.turn_id, r.node_instance_id, r.turn_seq, r.request_id
                             FROM tasks t JOIN task_receipts r ON r.task_id=t.id
                             WHERE t.id=? AND r.turn_count=? AND t.revoked=0 AND r.request_id=?""",
                          (turn.task_id, turn.turn_count, run.request_id)).fetchone()

    @classmethod
    def _turn_quota_failure(cls, db, run):
        turn = run.task
        if turn is None:
            return False
        row = cls._turn_row(db, run)
        if not row:
            return False
        if row["last_error"] and classify_quota_failure(None, row["last_error"]).is_quota_error:
            return True
        scope = row["node_id"], row["adapter_id"], turn.thread_id, row["thread_id"]
        turn_id = turn.turn_id or row["turn_id"]
        events = db.execute("""SELECT payload_json FROM events
                               WHERE node_id=? AND adapter_id=? AND thread_id IN (?,?) AND node_generation=? AND seq>?
                                 AND type='turn.failed'
                               ORDER BY seq DESC LIMIT 5""",
                            (*scope, row["node_generation"], turn.start_seq)).fetchall()
        for event in events:
            with suppress(ValueError, RecursionError):
                payload = json.loads(event["payload_json"]).get("payload", {})
                if not isinstance(payload, dict):
                    continue
                ev_turn = payload.get("turn_id") or payload.get("turnId")
                if turn_id and ev_turn and ev_turn != turn_id:
                    continue
                code, msg = _payload_failure_info(payload)
                if classify_quota_failure(code, msg).is_quota_error:
                    return True
        return False

    @classmethod
    def _turn_status(cls, db, run):
        turn = run.task
        row = cls._turn_row(db, run)
        if not row:
            return "failed"
        advanced = row["turn_count"] != turn.turn_count
        if not advanced and row["state"] not in _TERMINAL_STATES:
            return None
        projected = run.projection and run.projection[:2] == (turn.task_id, turn.turn_count)
        if projected and run.projection[3] >= run.deadline:
            return "timeout"
        scope = row["node_id"], row["adapter_id"], turn.thread_id, row["thread_id"]
        # Inbox cleanup cancels still-open items *because* of a turn end. That isn't an answer.
        decisions = db.execute("""SELECT request_id, status, reason FROM decision_items WHERE source='adapter'
                                  AND node_id=? AND adapter_id=? AND thread_id IN (?,?) AND epoch=?""",
                               (*scope, turn.turn_count))
        settled = set()
        for request_id, status, reason in decisions:
            if (status in ("pending", "resolving", "needs_reconcile")
                    or status == "cancelled" and reason in ("turn.completed", "turn.failed", "turn.stopped")):
                return "failed"
            settled.add(request_id)
        if not advanced:
            return "ok" if row["state"] == "DONE" else "failed"
        if projected:
            # tasks.start aborts an unfinished predecessor before incrementing turn_count.
            return "ok" if run.projection[2] == "DONE" else "failed"

        # Missing snapshot: never use the newest task_runs.started_seq as the next turn's boundary.
        turn_id = turn.turn_id or row["turn_id"]
        events = db.execute("""SELECT type, payload_json FROM events
                               WHERE node_id=? AND adapter_id=? AND thread_id IN (?,?) AND node_generation=? AND seq>?
                               AND type IN ('turn.started','turn.approval_required','turn.question',
                                            'turn.completed','turn.failed','turn.stopped') ORDER BY seq""",
                            (*scope, row["node_generation"], turn.start_seq))
        for event in events:
            payload = json.loads(event["payload_json"]).get("payload", {})
            if (row["node_instance_id"] and payload.get("node_instance_id")
                    and row["node_instance_id"] != payload["node_instance_id"]):
                continue
            ev_turn = payload.get("turn_id") or payload.get("turnId")
            if event["type"] == "turn.started":
                if ev_turn and db.execute("""SELECT 1 FROM task_receipts WHERE task_id=? AND node_instance_id=?
                                             AND turn_id=? AND turn_count<=?""",
                                          (turn.task_id, row["node_instance_id"], ev_turn, turn.turn_count)).fetchone():
                    continue
                if not ev_turn and (payload.get("request_id") == row["request_id"]
                                    or payload.get("epoch") == turn.turn_count
                                    or row["turn_seq"] is not None and payload.get("turn_seq") == row["turn_seq"]):
                    continue
                break
            if ev_turn and ev_turn != turn_id:
                continue
            if event["type"] in ("turn.approval_required", "turn.question"):
                request_id = payload.get("request_id") or payload.get("approval_id")
                if not isinstance(request_id, str) or request_id not in settled:
                    return "failed"
                continue
            if turn.turn_id and not ev_turn:
                continue
            failed = event["type"] != "turn.completed" or payload.get("status") in (
                "failed", "cancelled", "canceled", "interrupted", "aborted", "stopped")
            return "failed" if failed else "ok"
        return "failed"

    @staticmethod
    def _room_inactive(db, room, *, draining=False):
        row = db.execute("SELECT status, epoch, phase FROM rooms WHERE id=?", (room.room_id,)).fetchone()
        return (not row or row["status"] != "active" or row["epoch"] != room.room_epoch
                or draining and row["phase"] == "idle")

    def tick(self, epoch=None):
        if epoch is None:
            epoch = self.hub.mode_epoch()
        finished, probe, fb_candidates, fallbacks = [], [], [], []
        with self.hub.write_scope(expected_epoch=epoch, allow_demo=False):
            with self._lock, self.hub.store.transaction() as db:
                now = self.clock()
                for run in self._running.values():
                    if run.task and (status := self._turn_status(db, run)):
                        if status == "failed":
                            is_quota = self._turn_quota_failure(db, run)
                            if is_quota and not run.fallback_used and now < run.deadline and run.prompt is not None:
                                auto_row = db.execute(
                                    "SELECT target_kind, target_json, schedule_json FROM automations WHERE id=?",
                                    (run.auto_id,),
                                ).fetchone()
                                sched = _parse_schedule(auto_row["schedule_json"]) if auto_row else None
                                if (auto_row and auto_row["target_kind"] == "thread"
                                        and isinstance(sched, dict) and sched.get("fallback_on_429") is True):
                                    turn_row = self._turn_row(db, run)
                                    target = decode_json(auto_row["target_json"])
                                    primary = (turn_row["adapter_id"] if turn_row else None) or run.effective_adapter or target.get("adapter_id")
                                    resolved_ws = turn_row["workspace_id"] if turn_row else None
                                    fb_candidates.append((
                                        run, run.epoch if run.epoch is not None else epoch,
                                        target, primary, resolved_ws, run.prompt, sched,
                                    ))
                                    continue
                            finished.append((run, status, "rate_limited" if is_quota else None))
                        else:
                            finished.append((run, status, None))
                    elif run.room and run.room_status:
                        finished.append((run, run.room_status, None))
                    elif now >= run.deadline:
                        finished.append((run, "timeout", "timeout"))
                    elif run.room and self._room_inactive(db, run.room):
                        finished.append((run, "failed", None))
                for run_id, run in list(self._draining.items()):
                    if (run.task and self._turn_status(db, run) is not None
                            or run.room and self._room_inactive(db, run.room, draining=True)):
                        del self._draining[run_id]
                    elif run.task and now >= run.next_probe:
                        probe.append(run)
                        run.next_probe = now + run.probe_step
                        run.probe_step = min(run.probe_step * 2.0, 60.0)
                candidates = db.execute(
                    """SELECT id, interval_s, last_triggered_at, created_at, schedule_json
                       FROM automations WHERE enabled=1 AND trigger_kind='interval'
                       AND (schedule_json IS NOT NULL OR coalesce(last_triggered_at, created_at)+interval_s <= ?)""",
                    (now,),
                ).fetchall()
                due = [row["id"] for row in candidates if _is_due(row, now)]
            for run, fb_epoch, target, primary, resolved_ws, fb_prompt, fb_sched in fb_candidates:
                fallback = self._pick_fallback_adapter(primary, fb_sched)
                fb_target = None
                if fallback:
                    ws = target.get("workspace_id") or resolved_ws or self._resolve_thread_workspace(target)
                    candidate_target = _fallback_target(target, fallback, resolved_workspace=ws)
                    if candidate_target.get("workspace_id") or candidate_target.get("thread_id"):
                        fb_target = candidate_target
                if not fb_target:
                    finished.append((run, "failed", "rate_limited"))
                    continue
                with self._lock:
                    if self._running.get(run.run_id) is not run or run.fallback_used:
                        continue
                    if self.clock() >= run.deadline:
                        finished.append((run, "timeout", "timeout"))
                        continue
                    run.fallback_used = True
                    run.fallback_from = primary
                    run.effective_adapter = fallback
                    run.task = None
                    run.projection = None
                    run.dispatching = True
                    if run.worktree_task_id and not run.worktree_task_id.endswith("-fb"):
                        run.worktree_task_id = f"{run.worktree_task_id}-fb"
                    fallbacks.append((run, fb_epoch, fb_target, fb_prompt, fb_sched))
            for run in probe:
                if self._probe_thread(run):
                    with self._lock:
                        if self._draining.get(run.run_id) is run:
                            del self._draining[run.run_id]
            for run, fb_epoch, fb_target, fb_prompt, fb_sched in fallbacks:
                try:
                    Thread(target=self._execute, args=(run, fb_epoch, fb_target, fb_prompt, None, None, fb_sched),
                           name="hyperade-automation-fallback", daemon=True).start()
                except Exception:
                    self._finish(run, "failed", deadline_checked=True, error_code="dispatch_failed")
            for run, status, err_code in finished:
                self._finish(run, status, deadline_checked=True, error_code=err_code)
            for auto_id in due:
                try:
                    self.submit(auto_id, epoch)
                except AdapterError:
                    continue  # A tripped breaker or unavailable target must not starve other rules.

    def start(self, *, stop_event=None):
        self.stop()
        epoch = self.hub.mode_epoch()
        stop = self.stop_event = stop_event or Event()

        def poll():
            while not stop.wait(1) and not self.hub.closed.is_set():
                try:
                    self.tick(epoch)
                except AdapterError:
                    return  # Hub closed or mode changed.
                except sqlite3.Error:
                    continue

        Thread(target=poll, name="hyperade-automations", daemon=True).start()

    def stop(self):
        self.stop_event.set()


def _drain_overflow(handler, size):
    handler._body_read = True  # The generic rejection path must not try a second read.
    handler.close_connection = True
    # Discard at most a bounded prefix even for larger declarations. Closing with
    # a full receive buffer can otherwise reset the TCP stream before the 413.
    size = min(size, 512 << 10)
    deadline = monotonic() + 1.0
    with suppress(OSError):
        while size:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            handler.connection.settimeout(remaining)
            # At most one socket read before checking the absolute deadline again.
            chunk = handler.rfile.read1(min(size, 16 << 10))
            if not chunk:
                break
            size -= len(chunk)


def handle_webhook(handler, hub, auto_id, *, tunnel, epoch):
    if hub.demo_mode or "Authorization" in handler.headers:
        raise _error(403, "forbidden")
    # Inspect original HTTPMessage lists before selecting any signature. Never
    # collapse duplicates (including differently cased names) into one value.
    raw = {name: handler.headers.get_all(name, []) for name in (*_CUSTOM, *_GITHUB)}
    if handler.headers.defects or any(len(values) > 1 for values in raw.values()):
        raise ValueError("Duplicate webhook header")
    try:
        # No network I/O under a write lease or DB lock. Admission rechecks
        # the rule and key after reading the untrusted body.
        with hub.write_scope(expected_epoch=epoch, allow_demo=False):
            with hub.store.transaction() as db:
                allowed = db.execute("""SELECT webhook_mode FROM automations WHERE id=? AND trigger_kind='webhook'
                                        AND enabled=1 AND (?=0 OR allow_tunnel=1)""", (auto_id, tunnel)).fetchone()
        if not allowed or tunnel and handler._tunnel_exp(handler.server.tunnel_access) is None:
            raise _error(403, "forbidden")
        size = handler._length()
        if size > WEBHOOK_LIMIT:
            _drain_overflow(handler, size)
            raise _error(413, "payload_too_large")
        expected = _CUSTOM if allowed[0] == "custom_v2" else _GITHUB
        mixed = any(values for name, values in raw.items() if name not in expected)
        headers = {}
        if not mixed and "X-HyperADE-Signature" not in handler.headers:
            headers = {name: raw[name][0] for name in expected if raw[name]}
        body = handler._body(WEBHOOK_LIMIT)
        return hub.automations.submit(auto_id, epoch, headers=headers, body=body, tunnel=tunnel)
    except (OSError, sqlite3.Error):
        raise _error(503, "automation_unavailable") from None


def handle_management(handler, hub, path, url, *, scoped, epoch):
    if scoped is not None or hub.demo_mode:
        raise _error(403, "forbidden")
    if url.path != path or handler.requestline.split()[1] != handler.path:
        raise ValueError("Unexpected automation path")
    patch = None
    if handler.command == "POST":
        if _RUN.fullmatch(path):
            size = handler._length()
            if size == 0:
                handler._body_read = True
                patch = {}
            else:
                handler._require_json()
                patch = object_body(handler._body(64 << 10))
        else:
            handler._require_json()
            patch = object_body(handler._body(64 << 10))
    try:
        with hub.write_scope(expected_epoch=epoch, allow_demo=False):
            return hub.automations.manage(handler.command, path, url.query, patch, epoch=epoch)
    except _InvalidField as exc:
        return reply({"error": exc.code, "field": exc.field, "message": exc.reason}, exc.status)
    except (OSError, sqlite3.Error):
        raise _error(503, "automation_unavailable") from None
