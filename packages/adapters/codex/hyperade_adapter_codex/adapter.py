"""Codex app-server projection of the shared adapter contract."""

import json
import os
import stat
import subprocess
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from typing import ClassVar
from uuid import uuid4

from hyperade_adapter_base import (
    AdapterError,
    EventHub,
    IdempotencyLedger,
    strict_json_loads,
)
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli
from hyperade_adapter_base.discovery import launch_executable
from hyperade_adapter_base.probe import ERROR, LOGIN, READY, acquire_probe_lock, check_probe_cancelled, login_required, missing, receipt
from hyperade_adapter_base.media import IMAGE_MIMES, media_descriptor, prompt_with_files
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.protocol import TurnContent, bounded_message_blocks, safe_call_id, safe_text, tool_output, turn_meta
from hyperade_adapter_base.workspaces import WorkspaceCatalog

from .rpc import MAX_LINE, RpcConnection

APPROVALS = {
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/tool/requestUserInput",
}
UNCERTAIN = {"disconnected", "timed_out", "protocol_error"}
MAX_DELTA_EVENT, MAX_STRUCTURED_EVENT = 32 << 10, 256 << 10
_SSE_OVERHEAD = 4096  # Envelope, bounded thread ID and SSE framing.
_SUMMARY_FIELDS = ("threadId", "turnId", "turn_id", "itemId", "request_id", "method", "status", "code")
_TOOL_ITEMS = {"commandExecution", "mcpToolCall", "dynamicToolCall"}


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _wire_text(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and value.strip() and _json_size(value) <= 1024


def _receipt_field(reply, key, field, default=None):
    record = reply.get(key) if isinstance(reply, dict) else None
    value = record.get(field, default) if isinstance(record, dict) else None
    if not _wire_text(value):
        raise AdapterError(502, "protocol_error", f"Invalid Codex {key}.{field} receipt")
    return value


def _summary_fields(payload):
    return {key: payload[key] for key in _SUMMARY_FIELDS if _wire_text(payload.get(key))}


def _bounded_payload(payload):
    if _json_size(payload) <= MAX_STRUCTURED_EVENT - _SSE_OVERHEAD:
        return payload
    return dict(_summary_fields(payload), truncated=True)


def _delta_payloads(params):
    text = params.get("delta")
    if not isinstance(text, str):
        raise ValueError("Invalid Codex delta")
    payload = dict(params, turn_id=params.get("turnId"))
    limit = MAX_DELTA_EVENT - _SSE_OVERHEAD
    if len(text) <= limit and _json_size(payload) <= limit:
        yield payload
        return
    small = _summary_fields(payload)
    budget = limit - _json_size(dict(small, delta=""))
    start, width = 0, budget
    while start < len(text):
        piece = text[start:start + width]
        size = _json_size(piece)
        if size > budget:
            width = max(1, len(piece) * budget // size)
            continue
        yield dict(small, delta=piece)
        start += len(piece)
    if not text:
        yield dict(small, delta="")


def _codex_blocks(item, *, completed):
    if not isinstance(item, dict) or not isinstance(kind := item.get("type"), str):
        return
    if kind == "agentMessage" and completed:
        if isinstance(text := item.get("text"), str) and text:
            yield dict(kind="text", text=safe_text(text))
    elif kind == "reasoning" and completed:
        for field in ("summary", "content"):
            chunks = item.get(field)
            if isinstance(chunks, list) and (text := "\n".join(s for s in chunks if isinstance(s, str))):
                yield dict(kind="thinking", text=safe_text(text), **turn_meta(duration_ms=item.get("durationMs")))
                break  # Prefer the user-facing summary over raw reasoning.
    elif kind in _TOOL_ITEMS:
        cid = item.get("id")
        if not isinstance(cid, str) or not cid:
            return
        status = item.get("status")
        if not completed or status in ("inProgress", "pending"):
            outcome = "running"
        elif (status in ("failed", "declined", "interrupted", "cancelled") or item.get("success") is False
              or (type(item.get("exitCode")) is int and item["exitCode"] != 0)):
            outcome = "error"
        else:
            outcome = "ok"
        name = item.get("tool")
        block = dict(kind="tool_call", call_id=safe_call_id(cid), status=outcome,
                     name=safe_text(name, 1024) if isinstance(name, str) and name else kind)
        if completed:
            output = (item.get("aggregatedOutput") if kind == "commandExecution"
                      else item.get("contentItems") if kind == "dynamicToolCall" else item.get("result"))
            block.update(tool_output(output if output is not None else item.get("error")))
            block.update(turn_meta(duration_ms=item.get("durationMs")))
        yield block
    elif kind == "fileChange" and completed and item.get("status") in (None, "completed"):
        changes = item.get("changes")
        for change in changes if isinstance(changes, list) else ():
            if not isinstance(change, dict) or not isinstance(path := change.get("path"), str) or not path:
                continue
            action = change.get("kind")
            if not isinstance(action, dict):
                continue
            status = action.get("type")
            moved = action.get("move_path") or action.get("movePath")
            if isinstance(moved, str) and moved:
                path, status = moved, "rename"
            if isinstance(status, str) and (wire := {"add": "A", "update": "M", "delete": "D", "rename": "R"}.get(status)):
                yield dict(kind="file_change", path=safe_text(path, 4096), status=wire)


def _codex_meta(turn):
    return turn_meta(model=turn.get("model"), effort=turn.get("effort"), duration_ms=turn.get("durationMs"))


class CodexAdapter:
    id = "codex"
    display_name = "Codex"
    capabilities: ClassVar[dict[str, bool]] = {
        "steer": True, "approvals": True, "media": True, "models": True, "workspaces": True,
    }

    def __init__(self, node_id="local", *, exe=None, codex_home=None, workspace_roots=None, spawn=None, timeout=15):
        self._explicit_exe = exe
        self.exe = find_cli("codex", exe)
        self.home = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self.spawn, self.timeout = spawn or subprocess.Popen, timeout
        if codex_home is not None:
            self.spawn = partial(self.spawn, env=dict(os.environ, CODEX_HOME=str(self.home.absolute())))
        self.conn, self.closed = None, False
        self.connect_lock, self.state_lock, self.submit_lock = Lock(), Lock(), Lock()
        self.events, self.ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self.active, self.approvals, self.finished = {}, {}, OrderedDict()
        self.content = {}
        self.pages, self.generation, self.workspace_ids = {}, 0, {}
        roots = workspace_roots if workspace_roots is not None else os.environ.get("CODEX_WORKSPACE_ROOTS", "").split(os.pathsep)
        self.roots = tuple(os.path.abspath(p) for p in roots if p)
        self.thread_roots, self.model_cache = {}, None
        self.workspaces = WorkspaceCatalog()
        self.register_workspace = self.workspaces.register

    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        with self.submit_lock, self.connect_lock:
            with self.state_lock:
                if self.closed or self.active:
                    return False
                value = self._explicit_exe if explicit is UNCHANGED else explicit
                exe = find_cli("codex", value)
                if before_apply is not None:
                    before_apply()
                conn = None
                if exe != self.exe:
                    conn, self.conn = self.conn, None
                    self.model_cache = None
                    self._invalidate()
                self.exe, self._explicit_exe = exe, value
            if conn:
                conn.close()
            return True

    set_executable = refresh_executable
    commit_executable = refresh_executable

    def probe(self, timeout=8.0):
        started = monotonic()
        if not self.health()["online"]:
            return missing(self.id, started)
        deadline = started + timeout
        try:
            conn = self._connection(deadline=deadline)
            try:
                result = conn.call("account/read", {"refreshToken": False}, best_effort=True, deadline=deadline)
            except AdapterError as exc:
                if exc.code != "unsupported":
                    raise
                result = conn.call("model/list", {"limit": 1}, best_effort=True, deadline=deadline)
            if not isinstance(result, dict):
                return receipt(self.id, started, ERROR, "Codex 返回了无效的握手结果")
            if not (login_required(result) or
                    (result.get("requiresOpenaiAuth") is True and result.get("account") is None)):
                return receipt(self.id, started, READY, "Codex app-server 已握手就绪")
        except Exception as exc:
            if not login_required(getattr(exc, "message", "")):
                return receipt(self.id, started, ERROR, "Codex app-server 握手失败或超时")
        return receipt(self.id, started, LOGIN, "Codex 尚未登录，请运行 codex login")

    def health(self):
        conn = self.conn
        return {"adapter_id": self.id, "steer_mode": "native",
                "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "connected": bool(not self.closed and conn and conn.ready and conn.alive)}

    def _connection(self, *, deadline=None):
        if not (self.connect_lock.acquire() if deadline is None else
                acquire_probe_lock(self.connect_lock, deadline - monotonic())):
            raise AdapterError(504, "timed_out", "Codex connection is busy")
        try:
            if self.closed or not launch_executable(self.exe, self._explicit_exe):
                raise AdapterError(503, "offline", "Codex is not available")
            if self.conn and not self.conn.alive:
                self.conn.close()
                self.conn = None
            if self.conn is None:
                exe = launch_executable(self.exe, self._explicit_exe)
                if not exe:
                    raise AdapterError(503, "offline", "Codex executable is no longer a plain local file")
                check_probe_cancelled()
                self.conn = RpcConnection.connect(
                    exe, self.spawn, self._message, self._lost, self.timeout, deadline=deadline)
                Thread(target=self._discover_models, args=(self.conn,), daemon=True).start()
            return self.conn
        finally:
            self.connect_lock.release()

    def list_models(self):
        with self.state_lock:
            return deepcopy(self.model_cache) if self.model_cache else curated_models(self.id)

    def _discover_models(self, conn):
        try:
            result = conn.call("model/list", {"limit": 100}, best_effort=True)
        except AdapterError:
            return
        rows = result.get("data") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            return
        models, default = [], None
        for row in rows:
            if not isinstance(row, dict) or row.get("hidden"):
                continue
            model = row.get("model") or row.get("id")
            if not isinstance(model, str) or not model:
                continue
            effort_rows = row.get("supportedReasoningEfforts")
            levels = [level["reasoningEffort"] for level in (effort_rows if isinstance(effort_rows, list) else [])
                      if isinstance(level, dict) and isinstance(level.get("reasoningEffort"), str)]
            label = row.get("displayName")
            models.append(model_row(model, label if isinstance(label, str) and label else model,
                                    levels, row.get("defaultReasoningEffort")))
            if row.get("isDefault") is True:
                default = model
        if models:
            with self.state_lock:
                if self.conn is conn and not self.closed:
                    self.model_cache = model_catalog(models, default)

    def list_workspaces(self):
        with self.state_lock:
            rows = [*self.roots, *self.thread_roots]
        try:
            path = self.home / ".codex-global-state.json"
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                with path.open("rb") as source:
                    current = os.fstat(source.fileno())
                    if os.path.samestat(info, current) and current.st_nlink == 1:
                        local = strict_json_loads(source.read(MAX_LINE + 1), max_bytes=MAX_LINE)
                        if isinstance(local, dict):
                            items = local.get("local-projects", [])
                            if isinstance(items, dict):
                                rows.extend(dict(value, path=path) if isinstance(value, dict)
                                            else path for path, value in items.items())
                            elif isinstance(items, list):
                                rows.extend(items)
        except (OSError, ValueError):
            pass
        conn = self.conn
        if not self.closed and conn and conn.ready and conn.alive:
            try:
                result = conn.call("project/list", {}, best_effort=True)
                if isinstance(result, list):
                    rows.extend(result)
                elif isinstance(result, dict):
                    rows.extend(result.get("projects") or result.get("data") or [])
            except AdapterError:
                pass
        projects = {}
        rows.extend(self.workspaces.list())
        for row in rows:
            row = {"path": row} if isinstance(row, str) else row
            path = (row.get("path") or row.get("cwd")) if isinstance(row, dict) else None
            if isinstance(path, str) and os.path.isabs(path):
                projects[os.path.normcase(os.path.normpath(path))] = {
                    "id": str(row.get("id") or path),
                    "name": str(row.get("name") or Path(path).name or path), "path": path,
                }
        ids = {key: row["id"] for key, row in projects.items()}
        with self.state_lock:
            if self.workspace_ids != ids:
                self.workspace_ids = ids
                self._invalidate()
        return list(projects.values())

    def _summary(self, thread):
        tid, path = thread["id"], thread.get("cwd") or ""
        if os.path.isabs(path) and path not in self.thread_roots:
            if len(self.thread_roots) >= 256:
                self.thread_roots.pop(next(iter(self.thread_roots)))
            self.thread_roots[path] = None
        stamp = thread.get("updatedAt")
        if isinstance(stamp, (int, float)):
            stamp = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        return {"id": tid, "title": thread.get("name") or thread.get("title") or "Untitled",
                "updated_at": stamp or "", "preview": thread.get("preview") or "",
                "running": tid in self.active or (thread.get("status") or {}).get("type") == "active",
                "workspace_id": self.workspace_ids.get(os.path.normcase(os.path.normpath(path)), path or None)}

    def list_threads(self, *, cursor=None, limit=40):
        if type(limit) is not int or limit < 1 or (cursor is not None and not isinstance(cursor, str)):
            raise AdapterError(400, "invalid_request", "Invalid pagination")
        conn, key = self._connection(), (cursor, limit)
        with self.state_lock:
            cached = self.pages.get(key)
            if cached and cached[0] > monotonic():
                return deepcopy(cached[1])
            generation = self.generation
        result = conn.call("thread/list", {"sortKey": "updated_at", "sortDirection": "desc",
                                          "limit": limit, "cursor": cursor})
        with self.state_lock:
            next_cursor = result.get("nextCursor")
            page = {"threads": [self._summary(row) for row in result["data"]],
                    "next_cursor": next_cursor, "has_more": next_cursor is not None}
            if generation == self.generation:
                if len(self.pages) >= 64:
                    self.pages.pop(next(iter(self.pages)))
                self.pages[key] = (monotonic() + 5, page)
            return deepcopy(page)

    def get_thread(self, thread_id):
        conn, params = self._connection(), {"threadId": thread_id}
        thread = conn.call("thread/read", params)["thread"]
        turns, seen = [], set()
        try:
            while True:
                page = conn.call("thread/turns/list", dict(params, sortDirection="asc",
                                                         limit=20, itemsView="full"))
                turns.extend(page["data"])
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                if cursor in seen:
                    raise AdapterError(502, "protocol_error", "Repeated turn cursor")
                seen.add(cursor)
                params["cursor"] = cursor
        except AdapterError as exc:
            if exc.code != "unsupported":
                raise
            turns = conn.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]["turns"]
        messages = []
        for turn in turns:
            content, meta = TurnContent(), _codex_meta(turn)
            last_assistant = None
            for item in turn.get("items", []):
                if item["type"] == "userMessage":
                    text = "\n".join(part["text"] for part in item["content"] if part["type"] == "text")
                    messages.append({"role": "user", "text": text})
                elif item["type"] == "agentMessage":
                    text = item["text"]
                    if content.blocks:
                        content.add(dict(kind="text", text=safe_text(text)))
                    messages.append(last_assistant := content.message(text, meta))
                    content = TurnContent()
                else:
                    for block in _codex_blocks(item, completed=True):
                        content.add(block)
            if content.blocks:
                if last_assistant is None:
                    messages.append(content.message("", meta))
                else:
                    last_assistant.setdefault("blocks", [{"kind": "text", "text": safe_text(last_assistant["text"])}])
                    last_assistant["blocks"] = bounded_message_blocks(last_assistant["blocks"] + content.blocks)
        with self.state_lock:
            return dict(self._summary(thread), messages=messages, pending_approvals=deepcopy([
                row[3] for row in self.approvals.values() if row[1] == thread_id and row[0].alive
            ]))

    def start_turn(self, req):
        if not isinstance(req.prompt, str) or not req.prompt.strip():
            raise AdapterError(400, "invalid_request", "Prompt must not be blank")
        images, paths = [], []
        for part in req.attachments:
            if not isinstance(part, dict):
                raise AdapterError(400, "invalid_request", "Expected a Codex image attachment")
            if "media_id" in part:
                media = media_descriptor(part)
                if media["mime"] in IMAGE_MIMES:
                    images.append({"type": "localImage", "path": media["path"]})
                else:
                    paths.append(media["path"])
                continue
            kind = part.get("type")
            key = {"image": "url", "localImage": "path"}.get(kind)
            if not key or not isinstance(part.get(key), str) or not part[key]:
                raise AdapterError(400, "invalid_request", "Expected a Codex image attachment")
            images.append({"type": kind, key: part[key]})
        inputs = [{"type": "text", "text": prompt_with_files(req.prompt, paths)}, *images]
        with self.submit_lock:
            previous = self.ledger.get(req.request_id) if req.request_id else None
            if isinstance(previous, AdapterError):
                raise AdapterError(previous.status, previous.code, str(previous))
            if previous is not None:
                return dict(previous)
            conn, params = self._connection(), {}
            if req.workspace_id is not None:
                for workspace in self.list_workspaces():
                    if req.workspace_id in (workspace["id"], workspace["path"]):
                        params["cwd"] = workspace["path"]
                        break
                else:
                    raise AdapterError(400, "invalid_request", "Unknown workspace")
            dispatched = False
            try:
                if req.thread_id:
                    thread = conn.call("thread/resume", dict(params, threadId=req.thread_id, excludeTurns=True))
                else:
                    thread = conn.call("thread/start", params)
                tid = _receipt_field(thread, "thread", "id")
                params = dict(params, threadId=tid, input=inputs)
                for key in ("model", "effort"):
                    if (value := getattr(req, key)) is not None:
                        params[key] = value
                # Reserve the request ID before handing the write to the transport.
                # Any unexpected failure must leave a non-replayable record behind.
                if req.request_id:
                    self.ledger.put(req.request_id, AdapterError(
                        503, "disconnected", "Codex turn receipt is uncertain"))
                dispatched = True
                reply = conn.call("turn/start", params)
                turn = _receipt_field(reply, "turn", "id")
                status = _receipt_field(reply, "turn", "status", "inProgress")
            except AdapterError as exc:
                if req.request_id and (dispatched or exc.code in UNCERTAIN):
                    self.ledger.put(req.request_id, AdapterError(exc.status, exc.code, str(exc)))
                raise
            result = {"thread_id": tid, "turn_id": turn, "status": status}
            if req.request_id:
                self.ledger.put(req.request_id, result)
            with self.state_lock:
                if not self.closed:
                    self._started(conn, tid, turn)
                    if not conn.alive and self.active.get(tid) == (conn, turn):
                        self._ended(conn, tid, turn, "failed", {"code": "disconnected"})
            return dict(result)

    def steer_or_stop(self, thread_id, action, text=""):
        if action not in ("steer", "stop") or (
            action == "steer" and (not isinstance(text, str) or not text.strip())
        ):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.state_lock:
            active = self.active.get(thread_id)
            self._invalidate()
        if not active or not active[0].alive:
            raise AdapterError(404, "not_found", "No active turn on this connection")
        conn, turn = active
        if action == "stop":
            return conn.call("turn/interrupt", {"threadId": thread_id, "turnId": turn})
        return conn.call("turn/steer", {"threadId": thread_id, "expectedTurnId": turn,
                                       "input": [{"type": "text", "text": text}]})

    def answer_approval(self, thread_id, request_id, decision):
        with self.state_lock:
            key = str(request_id)
            entry = self.approvals.get(key)
            if not entry or entry[1] != thread_id or not entry[0].alive:
                raise AdapterError(404, "not_found", "No pending approval on this connection")
            conn, _, wire_id, payload = entry
            if payload["method"] == "item/tool/requestUserInput":
                if not isinstance(decision, dict) or not all(
                    isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("answers"), list)
                    and all(isinstance(a, str) for a in v["answers"]) for k, v in decision.items()
                ):
                    raise AdapterError(400, "invalid_request", "Expected question IDs mapped to answers")
                result = {"answers": {k: {"answers": v["answers"]} for k, v in decision.items()}}
            else:
                if not isinstance(decision, str) or decision not in ("accept", "decline", "cancel"):
                    raise AdapterError(400, "invalid_request", "Expected accept, decline or cancel")
                result = {"decision": decision}
            del self.approvals[key]
            self._invalidate()
        conn.send({"id": wire_id, "result": result})

    def _invalidate(self):
        self.pages.clear()
        self.generation += 1

    def _updated(self, tid):
        self._invalidate()
        self.events.publish("thread.updated", {"running": tid in self.active}, thread_id=tid)

    def _started(self, conn, tid, turn):
        if (conn.identity, tid, turn) not in self.finished and self.active.get(tid) != (conn, turn):
            self.active[tid] = (conn, turn)
            self.content[tid] = TurnContent()
            self.events.publish("turn.started", {"turn_id": turn}, thread_id=tid)
            self._updated(tid)

    def _ended(self, conn, tid, turn, status, payload):
        key = (conn.identity, tid, turn)
        if key in self.finished:
            return
        self.finished[key] = None
        if len(self.finished) > 512:
            self.finished.popitem(last=False)
        if self.active.get(tid) == (conn, turn):
            del self.active[tid]
            self.content.pop(tid, None)
        for req, entry in list(self.approvals.items()):
            if entry[:2] == (conn, tid) and entry[3].get("turnId") == turn:
                del self.approvals[req]
        kind = "turn.completed" if status == "completed" else "turn.failed"
        if isinstance(native := payload.get("turn"), dict) and isinstance(items := native.get("items"), list):
            # Native tool outputs must not bypass redaction/capping in the legacy terminal event.
            payload = dict(payload, turn=dict(native, items=[item for item in items if isinstance(item, dict)
                                                              and item.get("type") in ("agentMessage", "userMessage")]))
        self.events.publish(kind, _bounded_payload(dict(payload, turn_id=turn, status=status)), thread_id=tid)
        self._updated(tid)

    def _message(self, conn, msg):
        method, p = msg["method"], msg.get("params") or {}
        tid = p.get("threadId") or (p.get("thread") or {}).get("id")
        if "id" in msg and (method not in APPROVALS or not _wire_text(tid)):
            conn.send({"id": msg["id"], "error": {"code": -32601, "message": "Method not supported"}})
            return
        if tid is not None and not _wire_text(tid):
            raise ValueError("Invalid Codex thread ID")
        if "id" not in msg and method == "item/agentMessage/delta" and tid:
            for payload in _delta_payloads(p):
                with self.state_lock:
                    if self.closed or not conn.alive:
                        return
                    self.events.publish("turn.delta", payload, thread_id=tid)
            return
        with self.state_lock:
            if self.closed or not conn.alive:
                return
            if "id" in msg:
                key = uuid4().hex
                payload = _bounded_payload(dict(p, request_id=key, method=method))
                self.approvals[key] = (conn, tid, msg["id"], payload)
                self.events.publish("turn.approval_required", payload, thread_id=tid)
                self._updated(tid)
            elif method == "serverRequest/resolved":
                for key, entry in list(self.approvals.items()):
                    if entry[:3] == (conn, tid, p.get("requestId")):
                        del self.approvals[key]
                        self._updated(tid)
            elif method == "turn/started" and tid:
                self._started(conn, tid, _receipt_field(p, "turn", "id"))
            elif method in ("item/started", "item/completed", "thread/tokenUsage/updated") and tid:
                turn = p.get("turnId")
                if self.active.get(tid) != (conn, turn):
                    return
                if method == "thread/tokenUsage/updated":
                    usage = p.get("tokenUsage")
                    last = usage.get("last") if isinstance(usage, dict) else None
                    if isinstance(last, dict) and (meta := turn_meta(input_tokens=last.get("inputTokens"),
                                                                    output_tokens=last.get("outputTokens"))):
                        self.events.publish("turn.metrics", {"turn_id": turn, "meta": meta}, thread_id=tid)
                else:
                    for block in _codex_blocks(p.get("item"), completed=method == "item/completed"):
                        self.content[tid].publish(self.events, tid, turn, block)
            elif method == "turn/completed" and tid:
                turn = _receipt_field(p, "turn", "id")
                status = _receipt_field(p, "turn", "status")
                if tid not in self.active:
                    self._started(conn, tid, turn)
                if self.active.get(tid) == (conn, turn) and (meta := _codex_meta(p["turn"])):
                    self.events.publish("turn.metrics", {"turn_id": turn, "meta": meta}, thread_id=tid)
                self._ended(conn, tid, turn, status, p)
            elif method == "error" and not p.get("willRetry"):
                if tid and _wire_text(p.get("turnId")):
                    self._ended(conn, tid, p["turnId"], "failed", p)
                else:
                    self.events.publish("turn.failed", _bounded_payload(p), thread_id=tid)
            elif method.startswith("thread/") and tid:
                self._updated(tid)

    def _lost(self, conn, code):
        with self.state_lock:
            if self.closed:
                return
            self._invalidate()
            for tid, (owner, turn) in list(self.active.items()):
                if owner is conn:
                    self._ended(conn, tid, turn, "failed", {"code": code})
            for key, entry in list(self.approvals.items()):
                if entry[0] is conn:
                    del self.approvals[key]

    def stream_events(self, *, since_seq=0):
        return self.events.stream(since_seq)

    def close(self):
        with self.connect_lock:
            with self.state_lock:
                if self.closed:
                    return
                self.closed = True
                self.active.clear()
                self.content.clear()
                self.approvals.clear()
            if self.conn:
                self.conn.close()
                self.conn = None
            self.events.close()
