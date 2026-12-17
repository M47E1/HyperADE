"""ACP prompt lifecycle with pluggable thread history."""

from copy import deepcopy
from dataclasses import dataclass, field
import os
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from time import monotonic, time
from typing import ClassVar
from uuid import uuid4

from hyperade_adapter_base import AdapterError, EventHub, IdempotencyLedger, TurnRequest, normalize_turn_request
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli, plain_executable
from hyperade_adapter_base.probe import ERROR, LOGIN, READY, login_required, missing, receipt, stop_probe_on
from hyperade_adapter_base.local import LocalThreads, adapter_data, approval_choice, thread_page, thread_summary
from hyperade_adapter_base.media import IMAGE_BUDGET, prompt_images
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.protocol import ThoughtBuffer, TurnContent, safe_text, text_output, turn_meta
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_protocol import validate_adapter_id

from .transport import UNCERTAIN, AcpClient

UPDATES = {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}
TOOL_STATUS = {"pending": "running", "in_progress": "running", "completed": "ok", "failed": "error"}


def _probe_client(aid, client, timeout):
    started = monotonic()
    if client.closed or not client.argv or not client.argv[0]:
        return missing(aid, started)
    try:
        if not getattr(client.connect(timeout), "needs_login", False):
            return receipt(aid, started, READY, "ACP 协议已握手就绪")
    except Exception as exc:
        if getattr(exc, "code", "") != "auth_required" and not login_required(getattr(exc, "message", "")):
            return receipt(aid, started, ERROR, "ACP 握手失败或超时")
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
    parts: list[str] = field(default_factory=list)
    done: Event = field(default_factory=Event)
    stopping: bool = False
    error: AdapterError | None = None
    content: TurnContent = field(default_factory=TurnContent)
    thought: ThoughtBuffer = field(default_factory=ThoughtBuffer)
    started: float = field(default_factory=monotonic)
    file_changes: set = field(default_factory=set)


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
                if exe != self.exe:
                    conn, self.client.conn = self.client.conn, None
                    self.sessions.clear()
                    self.model_cache, self._needs_login = None, False
                else:
                    conn = None
                self._launch = name, value, suffixes
                self.client.explicit = value
                self.exe = self.client.argv[0] = exe
            if conn is not None:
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
        conn = self.client.conn
        return {"adapter_id": self.id, "steer_mode": "restart",
                "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "connected": bool(not self.closed and conn and conn.ready and conn.alive),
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

    def _detail(self, tid, rows, stamp):
        with self.lock:
            session, active = self.sessions.get(tid), self.active.get(tid)
            if session is None and rows is None:
                raise AdapterError(404, "not_found", "Unknown ACP session")
            rows = rows or []
            if session:
                live = list(session["messages"])
                if active and (active.parts or active.content.blocks):
                    live.append(active.content.message("".join(active.parts),
                                                       turn_meta(model=active.model, effort=active.effort)))
                overlap = 0
                for disk, local in zip(rows[session["anchor"]:], live):
                    if disk != local:
                        break
                    overlap += 1
                rows.extend(dict(row) for row in live[overlap:])
                stamp = max(stamp, session["stamp"])
            record = self.local_store.record(tid) if self.local_store and not session else None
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
        return thread_page(stamps, self.get_thread, cursor, limit)

    def get_thread(self, thread_id):
        if not isinstance(thread_id, str):
            raise AdapterError(404, "not_found", "Unknown ACP session")
        with self.lock:
            rows, stamp = self.store.read(thread_id)
            return self._detail(thread_id, rows, stamp)

    def start_turn(self, req):
        req = normalize_turn_request(req)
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
        conn = self.client.connection()
        prompt, items = prompt_images(req.prompt, req.attachments, allow_images=conn.image,
                                      native_types=("image", "audio", "resource", "resource_link"))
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
                session = {"messages": [], "workspace": workspace, "anchor": len(rows or [])}
            with self.lock:
                if self.closed or not conn.alive:
                    raise AdapterError(503, "disconnected", "ACP connection is closed")
                session.update(conn=conn, stamp=time())
                self._config(session, result if isinstance(result, dict) else {})
                self.sessions[tid] = session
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
            run = self.active[tid] = _ActiveTurn(conn, turn, req.model or model, req.effort or effort)
            session["messages"].append({"role": "user", "text": req.prompt.strip()})
            session["stamp"] = time()
            self.events.publish("turn.started", {"turn_id": turn}, thread_id=tid)
            self.events.publish("thread.updated", {"running": True}, thread_id=tid)
        Thread(target=self._finish, args=(tid, run, future), daemon=True).start()
        return {"thread_id": tid, "turn_id": turn, "status": "running"}

    def _update(self, conn, tid, update):
        kind = update.get("sessionUpdate")
        with self.lock:
            session = self.sessions.get(tid)
            if (kind == "config_option_update" and session and session["conn"] is conn
                    and isinstance(update.get("configOptions"), list)):
                self._config(session, dict(session["config"], configOptions=update["configOptions"]))
                return
            active = self.active.get(tid)
            if self.closed or not active or active.conn is not conn or kind not in UPDATES:
                return
            content = update.get("content")
            delta = content.get("text") if isinstance(content, dict) else None
            if kind == "agent_thought_chunk":
                if isinstance(delta, str):
                    active.thought.add(delta)
                return
            self._flush_thought(tid, active)
            if kind == "agent_message_chunk":
                if isinstance(delta, str):
                    active.parts.append(delta)
                    self.events.publish("turn.delta", {"sessionUpdate": kind, "content": {"type": "text", "text": delta},
                                                       "delta": delta, "turn_id": active.id}, thread_id=tid)
                    if delta:
                        active.content.publish(self.events, tid, active.id, {"kind": "text", "text": safe_text(delta)})
                return
            status = update.get("status")
            normalized = TOOL_STATUS.get(status) if isinstance(status, str) else None
            parts = content if isinstance(content, list) else []
            output = update.get("rawOutput")
            if output is None:
                output = text_output([part.get("content") for part in parts if isinstance(part, dict)
                                      and part.get("type") == "content"]) or None
            block = active.content.tool_snapshot(update.get("toolCallId"), name=update.get("name"),
                                                 status=normalized, summary=update.get("title"),
                                                 duration_ms=update.get("durationMs"), output=output)
            if block is None:
                return
            cid = block["call_id"]
            active.content.publish(self.events, tid, active.id, block)
            # Keep the legacy signal but never forward rawInput, arbitrary metadata or diff bodies.
            legacy = {"sessionUpdate": kind, "toolCallId": cid, "delta": None, "turn_id": active.id}
            if normalized:
                legacy["status"] = status
            if "summary" in block:
                legacy["title"] = block["summary"]
            if "output" in block:
                legacy["rawOutput"] = block["output"]
                if block.get("truncated"):
                    legacy["truncated"] = True
            self.events.publish("turn.delta", legacy, thread_id=tid)
            for part in parts:
                if (isinstance(part, dict) and part.get("type") == "diff"
                        and isinstance(path := part.get("path"), str) and path
                        and "oldText" in part and isinstance(part.get("newText"), str)):
                    change = (cid, safe_text(path, 4096), "A" if part["oldText"] is None else "M")
                    if change not in active.file_changes:
                        active.file_changes.add(change)
                        active.content.publish(self.events, tid, active.id,
                                               dict(kind="file_change", path=change[1], status=change[2]))

    def _flush_thought(self, tid, run):
        text = run.thought.text()
        run.thought = ThoughtBuffer()
        if text and not self.closed:
            run.content.publish(self.events, tid, run.id, {"kind": "thinking", "text": text})
            self.events.publish("turn.delta", {"sessionUpdate": "agent_thought_chunk", "delta": text,
                                               "content": {"type": "text", "text": text}, "turn_id": run.id}, thread_id=tid)

    def _lost(self, conn):
        with self.lock:
            for tid, run in self.active.items():
                if run.conn is conn:
                    self._cancel_permissions(tid, send=False)
            for session in self.sessions.values():
                if session["conn"] is conn:
                    session["conn"] = None

    def _finish(self, tid, run, future):
        usage = {}
        try:
            result = run.conn.wait(future, self.prompt_timeout)
            if not isinstance(result, dict) or not isinstance(result.get("stopReason"), str):
                raise AdapterError(502, "protocol_error", "Missing ACP stop reason")
            kind, payload = "turn.completed", {"status": result["stopReason"]}
            if isinstance(result.get("usage"), dict):
                usage = result["usage"]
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
                    kind, payload = "turn.failed", {"status": "failed", "code": error.code, "message": str(error)}
            self._cancel_permissions(tid)
            self.active.pop(tid)
            session = self.sessions[tid]
            self._flush_thought(tid, run)
            meta = turn_meta(model=run.model, effort=run.effort, duration_ms=int((monotonic() - run.started) * 1000),
                             input_tokens=usage.get("inputTokens"), output_tokens=usage.get("outputTokens"))
            text = "".join(run.parts).strip()
            if text or run.content.blocks:
                session["messages"].append(run.content.message(text, meta))
            session["stamp"] = time()
            if self.local_store:
                base, _ = self.local_store.read(tid)
                rows = (base or []) + session["messages"]
                if self.local_store.write(dict(id=tid, messages=rows, stamp=session["stamp"],
                                               workspace=session["workspace"], native=tid)):
                    session["messages"] = []
                    session["anchor"] = len(rows)
            if not self.closed:
                self.events.publish("turn.metrics", {"turn_id": run.id, "meta": meta}, thread_id=tid)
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
            req = TurnRequest(text, thread_id=thread_id, model=active.model, effort=active.effort)
            result = self._start(req)
            return {"ok": True, "mode": "restart", "thread_id": thread_id, "turn_id": result["turn_id"]}

    def _permission(self, conn, peer_id, params):
        if not isinstance(params, dict) or type(peer_id) not in (int, str):
            return False
        tid, tool, options = (params.get(k) for k in ("sessionId", "toolCall", "options"))
        if (not isinstance(tid, str) or not isinstance(tool, dict) or not isinstance(options, list)
                or not options or not all(isinstance(o, dict) and isinstance(o.get("optionId"), str)
                                          and o["optionId"] for o in options)):
            return False
        with self.lock:
            run = self.active.get(tid)
            if self.closed or not run or run.conn is not conn or run.stopping or not self.capabilities["approvals"]:
                conn.reply_permission(peer_id)
                return True
            if any(p[:3] == (tid, conn, peer_id) for p in self.permissions.values()):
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
        if not self.capabilities["approvals"]:
            raise AdapterError(400, "unsupported", "ACP approvals are disabled")
        with self.lock:
            pending = self.permissions.get(request_id)
            if not pending or pending[0] != thread_id:
                raise AdapterError(404, "not_found", "Unknown ACP approval")
            _, conn, peer, payload = pending
            options = payload["options"]
            action, choice = approval_choice(decision)
            if action == "select" and not any(o["optionId"] == choice for o in options):
                raise AdapterError(400, "invalid_request", "Unknown ACP permission option")
            if action in ("accept", "decline"):
                prefix = "allow_" if action == "accept" else "reject_"
                # Never choose a persistent grant when a one-time grant was not offered.
                kinds = (prefix + "once",) if action == "accept" else (prefix + "once", prefix + "always")
                choice = next((o["optionId"] for kind in kinds for o in options if o.get("kind") == kind), None)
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
        if pending and self.client.conn:
            self.client.conn.flush()
        self.client.close()
        for run in active:
            run.done.wait(1)
