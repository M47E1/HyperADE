"""Owner-managed automations. Signed input can trigger a rule, never select its target."""

from dataclasses import dataclass
import hmac
import re
import secrets
import sqlite3
from threading import Event, Thread
from time import time
from urllib.parse import quote

from hyperade_adapter_base import AdapterError
from hyperade_drop.fs import is_plain_local
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_ops_dx.export_thread import _redact
from hyperade_ops_dx.memory_files import load_workspace_memory
from hyperade_protocol import decode_json, encode_json, validate_adapter_id, validate_node_id
from hyperade_protocol.extensions import extension_query

from .local import EmbeddedNode, object_body
from .remote import reply

ROOT = "/api/automations"
_ID = r"[a-z0-9][a-z0-9_-]{0,47}"
ITEM = re.compile(ROOT + "/(" + _ID + ")")
_RUNS = re.compile(ITEM.pattern + "/runs")
WEBHOOK = re.compile("/api/webhooks/(" + _ID + ")")
WEBHOOK_LIMIT = 256 << 10
_SECRET_LIMIT = 1 << 20
_NONCE_LIMIT = 10000
_CUSTOM = ("X-HyperADE-Signature-V2", "X-HyperADE-Timestamp", "X-HyperADE-Nonce")
_GITHUB = ("X-Hub-Signature-256", "X-GitHub-Delivery")
_SIGNATURE = re.compile(r"sha256=[a-f0-9]{64}")
_PLACEHOLDER = re.compile(r"\{\{(auto_name|event|body_preview)\}\}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_DEFAULTS = dict(enabled=False, interval_s=None, webhook_mode=None, allow_tunnel=False,
                 cooldown_s=60, max_concurrent=1, max_runs_per_hour=10, timeout_s=1800)
_FIELDS = (*_DEFAULTS, "name", "trigger_kind", "target_kind", "target_json", "prompt_template")


def _error(status, code):
    return AdapterError(status, code, code)


def _valid_secret(value):
    return isinstance(value, str) and 16 <= len(value) <= 512 and not _CONTROL.search(value)


def _integer(value, low, high=2**63 - 1):
    return type(value) is int and low <= value <= high


def _validate(rule, local_id):
    if (not isinstance(rule.get("name"), str) or not rule["name"].strip()
            or len(rule["name"]) > 200 or _CONTROL.search(rule["name"])
            or not isinstance(rule.get("prompt_template"), str) or not rule["prompt_template"].strip()
            or len(rule["prompt_template"].encode()) > 8192
            or not _integer(rule["cooldown_s"], 0) or not _integer(rule["max_concurrent"], 1, 16)
            or not _integer(rule["max_runs_per_hour"], 1, 1000) or not _integer(rule["timeout_s"], 10, 86400)):
        raise ValueError("Invalid automation")
    for key in ("enabled", "allow_tunnel"):
        if type(rule[key]) is not bool and not _integer(rule[key], 0, 1):
            raise ValueError("Expected boolean")
    interval, mode = rule["interval_s"], rule["webhook_mode"]
    if not (rule.get("trigger_kind") == "interval" and _integer(interval, 60) and mode is None
            or rule.get("trigger_kind") == "webhook" and interval is None and mode in ("custom_v2", "github")):
        raise ValueError("Invalid trigger")

    target = rule.get("target_json")
    if isinstance(target, str):
        target = decode_json(target)
    if not isinstance(target, dict):
        raise ValueError("Expected target")
    if rule.get("target_kind") == "room":
        if (target.keys() != {"room_id"} or not isinstance(target["room_id"], str)
                or not re.fullmatch("[a-z0-9_-]+", target["room_id"])):
            raise ValueError("Invalid room target")
    elif rule.get("target_kind") == "thread":
        validate_node_id(target.setdefault("node_id", local_id))
        validate_adapter_id(target.get("adapter_id"))
        if (target.keys() - {"node_id", "adapter_id", "workspace_id", "thread_id", "model", "effort", "inject_memory"}
                or not (target.get("thread_id") or target.get("workspace_id"))
                or type(target.get("inject_memory", False)) is not bool
                or target.get("inject_memory") and target["node_id"] != local_id):
            raise ValueError("Invalid thread target")
        for key in ("workspace_id", "thread_id", "model", "effort"):
            value = target.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip() or _CONTROL.search(value)):
                raise ValueError("Invalid target field")
    else:
        raise ValueError("Invalid target kind")
    rule["target_json"] = encode_json(target).decode()


def _public(row, keys):
    item = dict(row)
    item["target"] = decode_json(item.pop("target_json"))
    return dict(item, enabled=bool(item["enabled"]), allow_tunnel=bool(item["allow_tunnel"]),
                secret={"configured": item["id"] in keys})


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


def _render(rule, body, key):
    values = {"auto_name": rule["name"], "event": rule["trigger_kind"], "body_preview": ""}
    if body and "{{body_preview}}" in rule["prompt_template"]:
        text = body.decode("utf-8", errors="replace").replace(key, "[REDACTED]")
        preview = _redact(text).encode()[:2048].decode(errors="ignore")
        values["body_preview"] = "[Untrusted webhook data]\n" + preview
    # One pass: never interpret braces in an inserted value.
    return _PLACEHOLDER.sub(lambda match: values[match[1]], rule["prompt_template"])


@dataclass
class _Run:
    run_id: str
    worktree_task_id: str
    deadline: float
    task: tuple | None = None


class Automations:
    """Bind room_dispatch(room_id, prompt, run_id) to the room runner.

    A successful return acknowledges dispatch. Raise on failure/timeout; no
    runner output is forwarded to the sender or the notification queue.
    """

    def __init__(self, hub, *, clock=None, room_dispatch=None):
        self.hub = hub
        self.clock = clock or time
        self.room_dispatch = room_dispatch
        self.path = hub.data / ".hyperade-private" / "automations-secrets.json"
        self.stop_event = Event()
        self._running = {}  # Only accessed under StateStore.transaction(), never holds input or secrets.

    def _secrets(self):
        try:
            self.path.parent.lstat()
            with private_directory(self.path.parent):
                raw = read_private(self.path, max_bytes=_SECRET_LIMIT)
        except FileNotFoundError:
            return {}
        keys = decode_json(raw, max_bytes=_SECRET_LIMIT)
        if not isinstance(keys, dict) or any(not re.fullmatch(_ID, k) or not _valid_secret(v) for k, v in keys.items()):
            raise ValueError("Invalid automation secrets")
        return keys

    def _save(self, keys):
        raw = encode_json(keys)
        if len(raw) > _SECRET_LIMIT:
            raise ValueError("Automation secret storage full")
        with private_directory(self.path.parent, create=True):
            write_private(self.path, raw)

    def manage(self, method, path, query, patch):
        runs = _RUNS.fullmatch(path)
        item = ITEM.fullmatch(path)
        if query and not runs:
            raise ValueError("Unexpected query")
        with self.hub.store.transaction() as db:
            if method == "GET" and runs:
                args = extension_query(query)
                limit, offset = args.get("limit", "50"), args.get("offset", "0")
                if (args.keys() - {"limit", "offset"} or not re.fullmatch("[0-9]{1,3}", limit)
                        or not 1 <= int(limit) <= 200 or not re.fullmatch("[0-9]{1,10}", offset)):
                    raise ValueError("Invalid page")
                if not db.execute("SELECT 1 FROM automations WHERE id=?", (runs[1],)).fetchone():
                    raise _error(404, "not_found")
                rows = db.execute("""SELECT * FROM automation_runs WHERE auto_id=?
                                     ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?""",
                                  (runs[1], int(limit), int(offset)))
                return reply({"runs": [dict(row) for row in rows]})
            if method == "GET" and path == ROOT:
                keys = self._secrets()
                rows = db.execute("SELECT * FROM automations ORDER BY created_at DESC, id")
                return reply({"automations": [_public(row, keys) for row in rows]})
            if not (method == "POST" and (item or path == ROOT) or method == "DELETE" and item):
                raise _error(405, "method_not_allowed")

            # Serialize secret rotation/deletion with webhook verification and admission.
            db.execute("BEGIN IMMEDIATE")
            auto_id = item[1] if item else patch.pop("id", secrets.token_hex(12))
            if not isinstance(auto_id, str) or not re.fullmatch(_ID, auto_id):
                raise ValueError("Invalid automation ID")
            old = db.execute("SELECT * FROM automations WHERE id=?", (auto_id,)).fetchone()
            if item and not old:
                raise _error(404, "not_found")
            if not item and old:
                raise _error(409, "automation_exists")
            if method == "DELETE":
                keys = self._secrets()
                db.execute("DELETE FROM automations WHERE id=?", (auto_id,))
                if keys.pop(auto_id, None) is not None:
                    self._save(keys)
                return reply({"ok": True})

            supplied = patch.pop("secret", "")
            if supplied not in (None, "") and not _valid_secret(supplied):
                raise ValueError("Invalid webhook secret")
            if "target" in patch and "target_json" not in patch:
                patch["target_json"] = patch.pop("target")
            if patch.keys() - set(_FIELDS):
                raise ValueError("Unexpected automation fields")
            now = self.clock()
            rule = dict(old) if old else dict(_DEFAULTS, id=auto_id, created_at=now, last_triggered_at=None)
            rule.update(patch, updated_at=now)
            _validate(rule, self.hub.local_id)
            keys = self._secrets()
            if old:
                assignments = ", ".join(f"{k}=:{k}" for k in _FIELDS)
                db.execute(f"UPDATE automations SET {assignments}, updated_at=:updated_at WHERE id=:id", rule)
            else:
                columns = ("id", *_FIELDS, "created_at", "updated_at")
                db.execute(f"INSERT INTO automations ({','.join(columns)}) VALUES (:{',:'.join(columns)})", rule)
            if supplied is None or not old and supplied == "":
                if keys.pop(auto_id, None) is not None:
                    self._save(keys)
            elif supplied != "":
                keys[auto_id] = supplied
                self._save(keys)
            return reply(_public(rule, keys), 200 if old else 201)

    def _reserve(self, auto_id, headers, body, tunnel):
        with self.hub.store.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM automations WHERE id=?", (auto_id,)).fetchone()
            now = self.clock()
            key = nonce = None
            if headers is not None:
                if (not row or row["enabled"] != 1 or row["trigger_kind"] != "webhook"
                        or tunnel and row["allow_tunnel"] != 1):
                    raise _error(403, "forbidden")
                try:
                    key = self._secrets().get(auto_id)
                except (OSError, ValueError):
                    raise _error(403, "forbidden") from None
                if not key:
                    raise _error(403, "forbidden")
                nonce, expires = _verify(row, key, headers, body, now)
            elif not row or row["enabled"] != 1 or row["trigger_kind"] != "interval":
                return None
            last = row["last_triggered_at"]
            if headers is None and now - (row["created_at"] if last is None else last) < row["interval_s"]:
                return None  # Another poller or an owner edit won the race.

            db.execute("DELETE FROM webhook_nonces WHERE expires_at <= ?", (now,))
            if headers is not None and db.execute("SELECT count(*) FROM webhook_nonces").fetchone()[0] >= _NONCE_LIMIT:
                raise _error(429, "nonce_store_full")
            if nonce is not None:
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
            if last is not None and now - last < row["cooldown_s"]:
                raise _error(429, "cooldown")
            running = db.execute("SELECT count(*) FROM automation_runs WHERE auto_id=? AND status='running'",
                                 (auto_id,)).fetchone()[0]
            if running >= row["max_concurrent"]:
                raise _error(429, "max_concurrent")
            recent = db.execute("SELECT count(*) FROM automation_runs WHERE auto_id=? AND started_at>?",
                                (auto_id, now - 3600)).fetchone()[0]
            if recent >= row["max_runs_per_hour"]:
                raise _error(429, "max_runs_per_hour")

            run_id = secrets.token_hex(6)
            run = _Run(run_id, f"auto-{auto_id[:8].lower()}-{run_id}", now + row["timeout_s"])
            db.execute("UPDATE automations SET last_triggered_at=? WHERE id=?", (now, auto_id))
            db.execute("""INSERT INTO automation_runs(run_id,auto_id,worktree_task_id,dedupe_key,started_at)
                          VALUES (?,?,?,?,?)""", (run_id, auto_id, run.worktree_task_id, nonce, now))
            self._running[run_id] = run
        return run, row, key

    def submit(self, auto_id, epoch, *, headers=None, body=b"", tunnel=False):
        with self.hub.write_scope(expected_epoch=epoch, allow_demo=False):
            admitted = self._reserve(auto_id, headers, body, tunnel)
            if admitted is None:
                return
            run, rule, key = admitted
            room = rule["target_kind"] == "room"
            dispatch = self.room_dispatch if room else None
            if room and dispatch is None:
                self._finish(run, "failed", "room_runner_unavailable")
                raise _error(501, "room_runner_unavailable")
            try:
                prompt = _render(rule, body, key)
                target = decode_json(rule["target_json"])
                Thread(target=self._execute, args=(run, epoch, target, prompt, dispatch),
                       name="hyperade-automation-run", daemon=True).start()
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
                                 WHERE r.run_id=? AND r.status='running' AND a.enabled=1""",
                              (run.run_id,)).fetchone():
                raise _error(409, "run_cancelled")

    def _thread(self, run, epoch, target, prompt):
        hub = self.hub
        node_id, adapter = target["node_id"], target["adapter_id"]
        base = f"/api/nodes/{node_id}/agents/{adapter}"
        node, path = hub.route_node("POST", base + "/turns", "")
        if node is None:
            raise _error(404, "target_unavailable")
        args = {k: target[k] for k in ("thread_id", "workspace_id", "model", "effort") if target.get(k)}
        if node_id == hub.local_id:
            workspace = args.get("workspace_id")
            if not workspace and isinstance(node, EmbeddedNode):
                detail_path = path.removesuffix("/turns") + "/threads/" + quote(args["thread_id"], safe="")
                _, detail = hub.read_agent(node_id, node, detail_path)
                if not detail:
                    raise _error(404, "thread_not_found")
                workspace = detail.get("workspace_id")
                if not workspace and node.app.list_workspaces(adapter):
                    # Never let an adapter silently fall back to a default checkout.
                    raise _error(409, "workspace_required")
            if workspace:
                root = node.workspace_path(workspace)
                if not root or not is_plain_local(root):
                    raise _error(404, "workspace_not_found")
                args["workspace_id"] = workspace
                memory = load_workspace_memory(root, inject_memory=target.get("inject_memory", False))
                if memory:
                    prompt += "\n\n" + memory
                try:
                    (root / ".git").lstat()
                except FileNotFoundError:
                    pass
                else:
                    self._guard(run)
                    # NodeApp calls create_worktree(root, data_dir, task_id=...) and registers
                    # the result with this adapter. Never fall back to the source on failure.
                    tree = node.app.worktrees(adapter, workspace, "create", task_id=run.worktree_task_id)
                    if not tree.get("workspace_id") or tree["workspace_id"] == workspace:
                        raise _error(409, "worktree_unavailable")
                    args["workspace_id"] = tree["workspace_id"]
        self._guard(run)
        request_id = "automation-" + run.run_id
        raw = encode_json(dict(args, prompt=prompt, request_id=request_id))
        headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        status, _, data = hub.task_request(node_id, node, path, headers, raw, expected_epoch=epoch)
        if status in (408, 504):
            raise TimeoutError
        if not 200 <= status < 300:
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
            binding = db.execute("""SELECT r.task_id, r.turn_count FROM task_receipts r
                                    JOIN tasks t ON t.id=r.task_id
                                    WHERE t.node_id=? AND t.adapter_id=? AND r.request_id=?""",
                                 (node_id, adapter, request_id)).fetchone()
            if not binding:
                raise _error(502, "unconfirmed_receipt")
            run.task = tuple(binding)

    def _execute(self, run, epoch, target, prompt, room_dispatch):
        try:
            with self.hub.write_scope(expected_epoch=epoch, allow_demo=False):
                self._guard(run)
                if room_dispatch is None:
                    self._thread(run, epoch, target, prompt)
                    return
                result = room_dispatch(target["room_id"], prompt, run.run_id)
                if isinstance(result, dict) and result.get("status") == "timeout":
                    raise TimeoutError
                if result is False or isinstance(result, dict) and (
                        result.get("ok") is False or result.get("status") == "failed"):
                    raise _error(502, "dispatch_failed")
                self._finish(run, "ok")
        except Exception as exc:
            if not self.hub.closed.is_set():
                timeout = isinstance(exc, TimeoutError) or getattr(exc, "status", None) in (408, 504)
                self._finish(run, "timeout" if timeout else "failed")

    def _finish(self, run, status, reason=None):
        # Never persist adapter output, exceptions, prompts or incoming headers.
        with self.hub.store.transaction() as db:
            now = self.clock()
            if now >= run.deadline:
                status, reason = "timeout", None
            summary = f"Automation {run.run_id}: {reason or status}"
            changed = db.execute("""UPDATE automation_runs SET status=?, finished_at=?, summary=?
                                    WHERE run_id=? AND status='running'""",
                                 (status, now, summary, run.run_id)).rowcount
            self._running.pop(run.run_id, None)
        if changed and not self.hub.demo_mode and not self.hub.closed.is_set():
            try:
                self.hub.notify_store.dispatch_event({
                    "type": "turn.completed" if status == "ok" else "turn.failed",
                    "node_id": "hub", "adapter_id": "automation",
                    "payload": {"turn_id": run.run_id, "title": "HyperADE automation", "summary": summary},
                })
            except Exception:
                pass  # The run is final even if the notification queue is unavailable.

    def reconcile_stale_runs(self):
        with self.hub.store.transaction() as db:
            db.execute("""UPDATE automation_runs SET status='failed', finished_at=?, summary='hub_restarted'
                          WHERE status='running'""", (self.clock(),))
            self._running.clear()

    def tick(self, epoch=None):
        if epoch is None:
            epoch = self.hub.mode_epoch()
        finished = []
        with self.hub.write_scope(expected_epoch=epoch, allow_demo=False):
            with self.hub.store.transaction() as db:
                now = self.clock()
                for run in self._running.values():
                    if now >= run.deadline:
                        finished.append((run, "timeout"))
                    elif run.task:
                        row = db.execute("""SELECT t.state FROM tasks t JOIN task_receipts r
                                            ON r.task_id=t.id AND r.turn_count=t.turn_count
                                            WHERE t.id=? AND t.turn_count=? AND t.revoked=0 AND r.request_id=?""",
                                         (*run.task, "automation-" + run.run_id)).fetchone()
                        if not row or row[0] == "ABORTED":
                            finished.append((run, "failed"))
                        elif row[0] == "DONE":
                            finished.append((run, "ok"))
                due = db.execute("""SELECT id FROM automations WHERE enabled=1 AND trigger_kind='interval'
                                    AND coalesce(last_triggered_at, created_at)+interval_s <= ?""", (now,)).fetchall()
            for run, status in finished:
                self._finish(run, status)
            for row in due:
                try:
                    self.submit(row[0], epoch)
                except AdapterError:
                    continue  # A tripped breaker or unavailable target must not starve other rules.

    def start(self, *, stop_event=None):
        self.stop()
        self.reconcile_stale_runs()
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
        if handler._length() > WEBHOOK_LIMIT:
            # Drain modest overflows without waiting on an arbitrarily large declared body.
            handler.connection.settimeout(0.5)
            handler._drain_reject(WEBHOOK_LIMIT * 2)
            raise _error(413, "payload_too_large")
        expected = _CUSTOM if allowed[0] == "custom_v2" else _GITHUB
        mixed = any(values for name, values in raw.items() if name not in expected)
        headers = {}
        if not mixed and "X-HyperADE-Signature" not in handler.headers:
            headers = {name: raw[name][0] for name in expected if raw[name]}
        body = handler._body(WEBHOOK_LIMIT)
        return hub.automations.submit(auto_id, epoch, headers=headers, body=body, tunnel=tunnel)
    except sqlite3.Error:
        raise _error(503, "automation_unavailable") from None


def handle_management(handler, hub, path, url, *, scoped, epoch):
    if scoped is not None or hub.demo_mode:
        raise _error(403, "forbidden")
    if url.path != path or handler.requestline.split()[1] != handler.path:
        raise ValueError("Unexpected automation path")
    patch = None
    if handler.command == "POST":
        handler._require_json()
        patch = object_body(handler._body(64 << 10))
    try:
        with hub.write_scope(expected_epoch=epoch, allow_demo=False):
            return hub.automations.manage(handler.command, path, url.query, patch)
    except (OSError, sqlite3.Error):
        raise _error(503, "automation_unavailable") from None
