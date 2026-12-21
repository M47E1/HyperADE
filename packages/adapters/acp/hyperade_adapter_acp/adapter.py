"""ACP prompt lifecycle with pluggable thread history."""

from copy import deepcopy
from dataclasses import dataclass, field
import os
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from time import monotonic, time
from typing import ClassVar
from uuid import uuid4

from hyperade_adapter_base import EXECUTION_POLICIES, AdapterError, EventHub, IdempotencyLedger, TurnRequest, normalize_turn_request
from hyperade_adapter_base.blocks import TurnBlocks, output_text
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli, plain_executable
from hyperade_adapter_base.probe import LOGIN, READY, login_required, missing, probe_error, receipt, stop_probe_on
from hyperade_adapter_base.local import LocalThreads, adapter_data, approval_choice, thread_page, thread_summary
from hyperade_adapter_base.media import IMAGE_BUDGET, prompt_images
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_protocol import validate_adapter_id

from .permissions import always_ask, permission_action
from .transport import UNCERTAIN, AcpClient

UPDATES = {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}
_USAGE_FIELDS = (
    ("input_tokens", ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens")),
    ("output_tokens", ("output_tokens", "outputTokens", "completion_tokens", "completionTokens")),
)
_USAGE_CONTAINERS = ("usage", "tokenUsage", "token_usage", "metrics", "meta", "_meta")


def _extract_usage(source):
    if not isinstance(source, dict):
        return {}
    candidates = []
    for key in _USAGE_CONTAINERS:
        nested = source.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
            for inner in _USAGE_CONTAINERS[:4]:
                if isinstance(nested.get(inner), dict):
                    candidates.append(nested[inner])
    candidates.append(source)
    metrics = {}
    for mapping in candidates:
        for field_name, keys in _USAGE_FIELDS:
            if field_name not in metrics:
                for key in keys:
                    value = mapping.get(key)
                    if type(value) is int and value >= 0:
                        metrics[field_name] = value
                        break
    return metrics
_READ_ONLY_GATED = frozenset({"gemini-cli", "opencode"})
_MODES = {
    "claude-acp": {"read_only": "plan", "workspace_auto": "acceptEdits", "full_access": "bypassPermissions"},
    "agy-acp": {p: p for p in EXECUTION_POLICIES if p != "default"},
}


def _probe_client(aid, client, timeout):
    started = monotonic()
    if client.closed or not client.argv or not client.argv[0]:
        return missing(aid, started)
    try:
        if not getattr(client.connect(timeout), "needs_login", False):
            return receipt(aid, started, READY, "ACP 协议已握手就绪")
    except Exception as exc:
        if getattr(exc, "code", "") != "auth_required" and not login_required(getattr(exc, "message", "")):
            return probe_error(aid, started, exc)
    return receipt(aid, started, LOGIN, "ACP 尚未登录，请先在目标节点登录")


def probe_acp_command(command, args, timeout=8.0, *, cancel=None):
    exe = plain_executable(command)
    client = AcpClient([exe, *args], lambda *_: None, timeout=timeout, explicit=command)
    try:
        with stop_probe_on(cancel):
            return _probe_client("custom-acp", client, timeout)
    finally:
        client.close()


def _option(config, category):
    return next((row for row in config.get("configOptions") or []
                 if isinstance(row, dict) and row.get("category") == category), {})


def _choices(option):
    for row in option.get("options") or []:
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("value"), str) and row["value"]:
            yield row["value"], row.get("name") or row["value"]
        else:
            for item in row.get("options") or []:
                if isinstance(item, dict) and isinstance(item.get("value"), str) and item["value"]:
                    yield item["value"], item.get("name") or item["value"]


def _catalog(config):
    model, effort = _option(config, "model"), _option(config, "thought_level")
    candidates = list(_choices(model))
    default = model.get("currentValue")
    if not candidates and isinstance(old := config.get("models"), dict):
        default = old.get("currentModelId")
        candidates = [(row["modelId"], row.get("name") or row["modelId"])
                      for row in old.get("availableModels") or []
                      if isinstance(row, dict) and isinstance(row.get("modelId"), str) and row["modelId"]]
    if candidates:
        levels = [key for key, _ in _choices(effort)]
        return model_catalog([model_row(key, label, levels, effort.get("currentValue"))
                              for key, label in candidates], default)
    return None


@dataclass
class _ActiveTurn:
    conn: object
    id: str
    model: str | None
    effort: str | None
    blocks: TurnBlocks
    execution_policy: str
    workspace_root: Path
    worktree_env: tuple = field(repr=False)
    parts: list[str] = field(default_factory=list)
    kinds: dict[str, str] = field(default_factory=dict)
    changes: dict[str, dict[str, str]] = field(default_factory=dict)
    done: Event = field(default_factory=Event)
    stopping: bool = False
    error: AdapterError | None = None
    metrics: dict[str, int] = field(default_factory=dict)

    def message(self, *, final=False):
        text = "".join(self.parts)
        return self.blocks.message(text.strip() if final else text, model=self.model, effort=self.effort, **self.metrics)

    def tool(self, update):
        key = update.get("toolCallId")
        if not isinstance(key, str) or not key:
            return
        content = update.get("content")
        if update.get("kind"):
            self.kinds[key] = update["kind"]
        kind, title = self.kinds.get(key), update.get("title")
        status = {"completed": "ok", "failed": "error"}.get(update.get("status"), "running")
        self.blocks.tool(key, kind or title, status, summary=title,
                         output=output_text(content) or output_text(update.get("rawOutput")),
                         duration_ms=update.get("durationMs"))
        changes = self.changes.setdefault(key, {})
        action = {"edit": "M", "delete": "D", "move": "R"}.get(kind)
        if action:
            for location in update.get("locations") or ():
                if isinstance(location, dict) and isinstance(path := location.get("path"), str):
                    changes[path] = action
        for part in content if isinstance(content, list) else ():
            if isinstance(part, dict) and part.get("type") == "diff" and isinstance(path := part.get("path"), str):
                changes[path] = "D" if part.get("newText", "") is None else "A" if part.get("oldText", "") is None else "M"
        if status == "ok":
            for path, action in changes.items():
                self.blocks.file(path, action)
        if status != "running":
            del self.changes[key]
            self.kinds.pop(key, None)


class AcpAdapter:
    capabilities: ClassVar[dict[str, bool]] = {
        "steer": True, "approvals": True, "media": True, "models": True, "workspaces": True,
    }

    def __init__(self, node_id="local", *, adapter_id, display_name, cli_name, cli_args=(), exe=None,
                 history_store=None, data_dir=None, workspace_roots=None, spawn=None,
                 timeout=15, prompt_timeout=300, skip_permissions=False,
                 cli_suffixes=(".exe", ".cmd", ".bat", ".ps1")):
        self.id, self.display_name = validate_adapter_id(adapter_id), display_name
        if exe is None and Path(cli_name).is_absolute():
            exe = cli_name
        self._launch = cli_name, exe, cli_suffixes
        self.exe = find_cli(cli_name, exe, windows_suffixes=cli_suffixes)
        self.store = history_store if history_store is not None else LocalThreads(
            data_dir or adapter_data(node_id, self.id), workspace_roots)
        self.local_store = self.store if history_store is None else None
        self.capabilities = dict(type(self).capabilities, approvals=skip_permissions is not True)
        self.policy_support = (dict.fromkeys(EXECUTION_POLICIES, "enforced") if self.id in _MODES else
                               dict(default="enforced", read_only="prompt_only", workspace_auto="prompt_only",
                                    full_access="unsupported"))
        if self.id in _READ_ONLY_GATED:
            self.policy_support["read_only"] = "enforced"
        if skip_permissions:
            self.policy_support["read_only"] = "prompt_only"
        self.permissions = {}
        self.client = AcpClient([self.exe, *cli_args], self._update, spawn=spawn, timeout=timeout, explicit=exe,
                                on_lost=self._lost, on_permission=self._permission)
        self.timeout, self.prompt_timeout = timeout, prompt_timeout
        self.events, self.ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self.sessions, self.active = {}, {}
        self.lock, self.submit_lock, self.closed = RLock(), Lock(), False
        self.workspaces = WorkspaceCatalog()
        self.register_workspace = self.workspaces.register
        self.model_cache, self._needs_login = None, False

    def unregister_workspace(self, root):
        self.workspaces.unregister(root)
        with self.submit_lock, self.client.lock, self.lock:
            pool = self.client.connections
            idle = [pool.pop(k) for k, c in list(pool.items()) if getattr(c, "worktree_root", None) == Path(root)
                    and all(run.conn is not c for run in self.active.values())]
        for conn in idle: conn.close()

    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        if not self.submit_lock.acquire(blocking=False):
            return False
        if not self.client.lock.acquire(blocking=False):
            self.submit_lock.release()
            return False
        try:
            with self.lock:
                if self.closed or self.active:
                    return False
                name, old, suffixes = self._launch
                value = old if explicit is UNCHANGED else explicit
                exe = find_cli(name, value, windows_suffixes=suffixes)
                if before_apply is not None:
                    before_apply()
                connections = {}
                if exe != self.exe:
                    connections, self.client.connections = self.client.connections, {}
                    self.sessions.clear()
                    self.model_cache, self._needs_login = None, False
                self._launch = name, value, suffixes
                self.client.explicit = value
                self.exe = self.client.argv[0] = exe
            for conn in connections.values():
                conn.close()
            return True
        finally:
            self.client.lock.release()
            self.submit_lock.release()

    set_executable = refresh_executable
    commit_executable = refresh_executable

    def probe(self, timeout=8.0):
        return _probe_client(self.id, self.client, timeout) if self.health()["online"] else missing(self.id, monotonic())

    def health(self):
        return {"adapter_id": self.id, "steer_mode": "restart", "policy_support": self.policy_support.copy(),
                "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "connected": not self.closed and any(c.ready and c.alive for c in tuple(self.client.connections.values())),
                **({"needs_login": True} if self._needs_login else {})}

    def reset_login_status(self):
        # Discard the cached observation, not the CLI session. The next real
        # operation can report auth_required again.
        self._needs_login = False

    def list_workspaces(self):
        return list({row["id"]: row for row in self.store.list_workspaces() + self.workspaces.list()}.values())

    def list_models(self):
        with self.lock:
            return deepcopy(self.model_cache) if self.model_cache else curated_models(self.id)

    def _config(self, session, config):
        # Called under self.lock, including for config updates from the reader.
        session["config"] = config
        if catalog := _catalog(config):
            self.model_cache = catalog

    def _detail(self, tid, *, summary=False):
        with self.lock:
            record = self.local_store.record(tid, summary=summary) if self.local_store else None
            if self.local_store:
                rows, stamp = (record["messages"], record["stamp"]) if record else (None, 0)
            else:
                rows, stamp = self.store.read(tid)
            session, active = self.sessions.get(tid), self.active.get(tid)
            if session is None and rows is None:
                raise AdapterError(404, "not_found", "Unknown ACP session")
            rows = list(rows or ())
            if session:
                live = list(session["messages"]) if summary else deepcopy(session["messages"])
                if active and (active.parts or active.blocks):
                    live.append(active.message())
                # Native text histories may omit an entire tool-only reply.
                pos = session["anchor"]
                merged = []
                for i, local in enumerate(live):
                    if (pos < len(rows) and rows[pos]["role"] == local["role"]
                            and rows[pos]["text"] in (local["text"], session["sent"].get(i))):
                        merged.append(rows[pos] | local)
                        pos += 1
                    elif local["role"] == "assistant" and not local["text"] and local.get("blocks"):
                        merged.append(local)
                    else:
                        break
                rows = rows[:session["anchor"]] + merged + rows[pos:] + live[len(merged):]
                stamp = max(stamp, session["stamp"])
            workspace = session["workspace"] if session else record["workspace"] if record else None
            result = thread_summary(tid, rows, stamp, workspace, bool(active and active.conn.alive))
            result["pending_approvals"] = [deepcopy(payload) for thread, _, _, payload in self.permissions.values()
                                           if thread == tid and result["running"]]
            return result

    def list_threads(self, *, cursor=None, limit=40):
        stamps = self.store.timestamps()
        with self.lock:
            for tid, session in self.sessions.items():
                stamps[tid] = max(stamps.get(tid, 0), session["stamp"])
        return thread_page(stamps, lambda tid: self._detail(tid, summary=True), cursor, limit)

    def get_thread(self, thread_id):
        if not isinstance(thread_id, str):
            raise AdapterError(404, "not_found", "Unknown ACP session")
        return self._detail(thread_id)

    def start_turn(self, req):
        req = normalize_turn_request(req)
        if self.policy_support[req.execution_policy] == "unsupported":
            raise AdapterError(400, "unsupported_policy", "Unsupported ACP execution policy")
        with self.submit_lock:
            previous = self.ledger.get(req.request_id) if req.request_id else None
            if isinstance(previous, AdapterError):
                raise AdapterError(previous.status, previous.code, str(previous))
            if previous is not None:
                return dict(previous)
            try:
                receipt = self._start(req)
            except AdapterError as exc:
                if exc.code == "auth_required":
                    self._needs_login = True
                if req.request_id and exc.code in UNCERTAIN:
                    self.ledger.put(req.request_id, AdapterError(exc.status, exc.code, str(exc)))
                raise
            self._needs_login = False
            if req.request_id:
                self.ledger.put(req.request_id, receipt)
            return dict(receipt)

    def _start(self, req):
        tid = req.thread_id
        record = self.local_store.record(tid) if tid and self.local_store else None
        rows = record["messages"] if record else self.store.read(tid)[0] if tid else None
        with self.lock:
            session = self.sessions.get(tid)
            if tid and session is None and rows is None:
                raise AdapterError(404, "not_found", "Unknown ACP session")
            if tid in self.active:
                raise AdapterError(409, "session_busy", "Session already has a prompt")
        roots = {row["id"]: row["path"] for row in self.list_workspaces()}
        saved_workspace = session["workspace"] if session else record["workspace"] if record else None
        workspace = req.workspace_id or saved_workspace or next(iter(roots), None)
        if workspace not in roots or (saved_workspace and saved_workspace != workspace):
            raise AdapterError(400, "invalid_request", "Unknown or different workspace")
        policy = req.execution_policy
        mode = _MODES.get(self.id, {}).get(policy)
        isolated = mode or (policy == "read_only" and self.id in _READ_ONLY_GATED)
        conn = self.client.connection(policy=policy if isolated else "default", extra_env=req.worktree_env)
        conn.worktree_root = Path(roots[workspace]) if req.worktree_env else None
        prompt, items = prompt_images(req.prompt, req.attachments, allow_images=conn.image,
                                      native_types=("image", "audio", "resource", "resource_link"))
        if self.policy_support[policy] == "prompt_only" or (policy == "read_only" and mode is None):
            instruction = ("Read only. Do not write files or run mutating commands." if policy == "read_only"
                           else "Edit only inside this worktree. Ask before destructive or external actions.")
            prompt = instruction + "\n\n" + prompt
        if session is None or session["conn"] is not conn:
            params = {"cwd": roots[workspace], "mcpServers": []}
            if tid:
                result = conn.call("session/load", dict(params, sessionId=tid), self.timeout)
            else:
                result = conn.call("session/new", params, self.timeout)
                tid = result.get("sessionId") if isinstance(result, dict) else None
                if not isinstance(tid, str) or not tid or len(tid) > 1024 or tid in self.sessions:
                    raise AdapterError(502, "protocol_error", "Missing ACP session ID")
            if session is None:
                session = {"messages": [], "sent": {}, "workspace": workspace, "anchor": len(rows or [])}
            with self.lock:
                if self.closed or not conn.alive:
                    raise AdapterError(503, "disconnected", "ACP connection is closed")
                session.update(conn=conn, stamp=time())
                self._config(session, result if isinstance(result, dict) else {})
                self.sessions[tid] = session
        if mode:
            try:
                conn.call("session/set_mode", {"sessionId": tid, "modeId": mode}, self.timeout)
            except AdapterError as exc:
                if exc.code != "unsupported":
                    raise
        for category, value in (("model", req.model), ("thought_level", req.effort)):
            if value is None:
                continue
            with self.lock:
                config = session["config"]
                option = _option(config, category)
            if category == "model" and value == "default":
                catalog = _catalog(config)
                if not catalog or not any(m["id"] == value for m in catalog["models"]):
                    continue
            if option:
                result = conn.call("session/set_config_option", {
                    "sessionId": tid, "configId": option["id"], "value": value,
                }, self.timeout)
                if isinstance(result, dict) and result:
                    with self.lock:
                        self._config(session, session["config"] | result)
            elif category == "model" and config.get("models"):
                conn.call("session/set_model", {"sessionId": tid, "modelId": value}, self.timeout)
            else:
                raise AdapterError(400, "unsupported", f"ACP did not advertise {category} selection")
        turn = uuid4().hex
        with self.lock:
            if self.closed:
                raise AdapterError(503, "offline", "ACP adapter is closed")
            future = conn.begin("session/prompt", {"sessionId": tid, "prompt": [{"type": "text", "text": prompt}, *items]})
            config = session["config"]
            models = config.get("models")
            model = (_option(config, "model").get("currentValue")
                     or (models.get("currentModelId") if isinstance(models, dict) else None))
            effort = _option(config, "thought_level").get("currentValue")
            run = self.active[tid] = _ActiveTurn(conn, turn, req.model or model, req.effort or effort,
                                                TurnBlocks(self.events, tid, turn), policy, Path(roots[workspace]),
                                                req.worktree_env)
            if not self.local_store and prompt != req.prompt:
                session["sent"][len(session["messages"])] = prompt.strip()
            session["messages"].append({"role": "user", "text": req.prompt.strip()})
            session["stamp"] = time()
            self.events.publish("turn.started", {"turn_id": turn}, thread_id=tid)
            self.events.publish("thread.updated", {"running": True}, thread_id=tid)
        Thread(target=self._finish, args=(tid, run, future), daemon=True).start()
        return {"thread_id": tid, "turn_id": turn, "status": "running"}

    def _emit_metrics(self, tid, run, source):
        metrics = _extract_usage(source)
        if metrics and any(run.metrics.get(k) != v for k, v in metrics.items()):
            run.metrics.update(metrics)
            if not self.closed:
                self.events.publish("turn.metrics", dict(metrics, turn_id=run.id), thread_id=tid)

    def _update(self, conn, tid, update):
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        with self.lock:
            session = self.sessions.get(tid)
            if (kind == "config_option_update" and session and session["conn"] is conn
                    and isinstance(update.get("configOptions"), list)):
                self._config(session, dict(session["config"], configOptions=update["configOptions"]))
                return
            active = self.active.get(tid)
            if self.closed or not active or active.conn is not conn:
                return
            self._emit_metrics(tid, active, update)
            if kind not in UPDATES:
                return
            if kind in ("agent_message_chunk", "agent_thought_chunk"):
                content = update.get("content")
                delta = content.get("text") if isinstance(content, dict) else None
                if kind == "agent_message_chunk" and isinstance(delta, str):
                    active.parts.append(delta)
                active.blocks.text(delta, "text" if kind == "agent_message_chunk" else "thinking")
                payload = dict(update, delta=delta)
            else:
                active.tool(update)
                # Keep the legacy update signal, not native inputs or unredacted results.
                payload = {"sessionUpdate": kind, "toolCallId": update.get("toolCallId"),
                           "status": update.get("status"), "delta": None}
            self.events.publish("turn.delta", dict(payload, turn_id=active.id), thread_id=tid)

    def _lost(self, conn):
        with self.lock:
            for tid, run in self.active.items():
                if run.conn is conn:
                    self._cancel_permissions(tid, send=False)
            for session in self.sessions.values():
                if session["conn"] is conn:
                    session["conn"] = None

    def _finish(self, tid, run, future):
        result = None
        try:
            result = run.conn.wait(future, self.prompt_timeout)
            if not isinstance(result, dict) or not isinstance(result.get("stopReason"), str):
                raise AdapterError(502, "protocol_error", "Missing ACP stop reason")
            kind, payload = "turn.completed", {"status": result["stopReason"]}
        except AdapterError as exc:
            error = exc
        else:
            error = None
        with self.lock:
            if error:
                if run.stopping and error.code == "cancelled":
                    kind, payload = "turn.completed", {"status": "cancelled"}
                else:
                    run.error = error
                    payload = {"status": "failed", "code": error.code, "message": str(error)}
                    retry_after = getattr(error, "retry_after_s", None)
                    if error.code == "rate_limited" and retry_after is not None:
                        payload["retry_after_s"] = retry_after
                        payload["retry_at"] = round(time() + retry_after, 3)
                    kind = "turn.failed"
            elif result is not None:
                self._emit_metrics(tid, run, result)
            self._cancel_permissions(tid)
            self.active.pop(tid)
            session = self.sessions[tid]
            if self.closed:
                run.blocks.hub = None
            run.blocks.finish()
            message = run.message(final=True)
            if message["text"] or "blocks" in message:
                session["messages"].append(message)
            session["stamp"] = time()
            if self.local_store:
                base, _ = self.local_store.read(tid)
                rows = (base or []) + session["messages"]
                if self.local_store.write(dict(id=tid, messages=rows, stamp=session["stamp"],
                                               workspace=session["workspace"], native=tid)):
                    session["messages"] = []
                    session["anchor"] = len(rows)
            if not self.closed:
                self.events.publish(kind, dict(payload, turn_id=run.id), thread_id=tid)
                self.events.publish("thread.updated", {"running": False}, thread_id=tid)
            run.done.set()

    def steer_or_stop(self, thread_id, action, text=""):
        restart = action == "steer"
        if action not in ("stop", "steer") or (restart and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.submit_lock:
            with self.lock:
                active = self.active.get(thread_id)
                if not active or not active.conn.alive:
                    raise AdapterError(404, "not_found", "No active ACP prompt")
                if active.stopping:
                    raise AdapterError(409, "session_busy", "ACP cancellation is pending")
                active.stopping = True
                self._cancel_permissions(thread_id)
                active.conn.cancel(thread_id)
            if not restart:
                return {"status": "cancellation_requested"}
            if not active.done.wait(self.timeout):
                raise AdapterError(504, "timed_out", "ACP did not confirm cancellation")
            if active.error is not None:
                raise active.error
            req = TurnRequest(text, thread_id=thread_id, model=active.model, effort=active.effort,
                              execution_policy=active.execution_policy, worktree_env=active.worktree_env)
            result = self._start(req)
            receipt = {"ok": True, "mode": "restart", "thread_id": thread_id, "turn_id": result["turn_id"]}
            if active.execution_policy != "default":
                receipt.update(execution_policy=active.execution_policy,
                               policy_enforcement=self.policy_support[active.execution_policy])
            return receipt

    def _permission(self, conn, peer_id, params):
        if not isinstance(params, dict) or type(peer_id) not in (int, str):
            return False
        tid, tool, options = (params.get(k) for k in ("sessionId", "toolCall", "options"))
        if not isinstance(tid, str) or not isinstance(tool, dict):
            return False
        with self.lock:
            run = self.active.get(tid)
            if (not isinstance(options, list) or not options or not all(
                    isinstance(o, dict) and isinstance(o.get("optionId"), str) and o["optionId"] for o in options)):
                if run and run.execution_policy == "read_only":
                    conn.reply_permission(peer_id)
                    return True
                return False
            if (self.closed or not run or run.conn is not conn or run.stopping
                    or not self.capabilities["approvals"] and not always_ask(tool)):
                conn.reply_permission(peer_id)
                return True
            if any(p[:3] == (tid, conn, peer_id) for p in self.permissions.values()):
                return True
            if self.policy_support[run.execution_policy] == "enforced":
                action = permission_action(run.execution_policy, run.workspace_root, tool)
                if action:
                    choice = next((o["optionId"] for o in options if o.get("kind") == action), None)
                    if choice:
                        conn.reply_permission(peer_id, choice)
                        return True
                    if action == "reject_once":
                        conn.reply_permission(peer_id)
                        return True
            rid = uuid4().hex
            payload = {
                "turn_id": run.id, "request_id": rid, "summary": tool.get("title") or "ACP tool permission",
                "tool_call": tool, "options": options,
            }
            self.permissions[rid] = (tid, conn, peer_id, payload)
            self.events.publish("turn.approval_required", payload, thread_id=tid)
        return True

    def _cancel_permissions(self, tid, *, send=True):
        for rid, (thread, conn, peer, _) in tuple(self.permissions.items()):
            if tid is None or thread == tid:
                del self.permissions[rid]
                if send and conn.alive:
                    try:
                        conn.reply_permission(peer)
                    except AdapterError:
                        pass
                self.events.publish("thread.updated", {"resolved_approval_id": rid}, thread_id=thread)

    def answer_approval(self, thread_id, request_id, decision):
        with self.lock:
            pending = self.permissions.get(request_id)
            if not self.capabilities["approvals"] and not pending:
                raise AdapterError(400, "unsupported", "ACP approvals are disabled")
            if not pending or pending[0] != thread_id:
                raise AdapterError(404, "not_found", "Unknown ACP approval")
            _, conn, peer, payload = pending
            options = payload["options"]
            action, choice = approval_choice(decision)
            if action == "select" and not any(o["optionId"] == choice for o in options):
                raise AdapterError(400, "invalid_request", "Unknown ACP permission option")
            if action in ("accept", "decline"):
                prefix = "allow_" if action == "accept" else "reject_"
                # A plain decision never changes future permissions. None cancels this prompt.
                choice = next((o["optionId"] for o in options if o.get("kind") == prefix + "once"), None)
            conn.reply_permission(peer, choice)
            del self.permissions[request_id]
            self.events.publish("thread.updated", {"resolved_approval_id": request_id}, thread_id=thread_id)
        return {"ok": True}

    def stream_events(self, *, since_seq=0):
        return self.events.stream(since_seq)

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            pending = bool(self.permissions)
            active = tuple(self.active.values())
            self._cancel_permissions(None)
            self.events.close()
        if pending:
            for conn in {run.conn for run in active}:
                conn.flush()
        self.client.close()
        for run in active:
            run.done.wait(1)
