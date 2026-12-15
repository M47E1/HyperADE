"""Antigravity ACP prompt lifecycle and local history projection."""

from base64 import b64encode
from copy import deepcopy
from dataclasses import dataclass, field
import math
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from time import time
from typing import ClassVar
from uuid import uuid4

from hyperade_adapter_base import AdapterError, EventHub, IdempotencyLedger, TurnRequest
from hyperade_adapter_base.discovery import find_cli
from hyperade_adapter_base.media import IMAGE_MIMES, media_descriptor, prompt_with_files
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.workspaces import WorkspaceCatalog

from .store import TranscriptStore
from .transport import UNCERTAIN, AcpClient

UPDATES = {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}
# Base64 plus JSON overhead must fit the transport's 4 MiB line budget.
IMAGE_BUDGET = 2 << 20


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
    steering: bool = False
    error: AdapterError | None = None


class AgyAcpAdapter:
    id = "agy-acp"
    display_name = "Antigravity ACP"
    capabilities: ClassVar[dict[str, bool]] = {
        "steer": True, "approvals": False, "media": True, "models": True, "workspaces": True,
    }

    def __init__(self, node_id="local", *, exe=None, app_data_dir=None, brain_dir=None,
                 workspace_roots=None, spawn=None, timeout=15, prompt_timeout=300, skip_permissions: bool = False):
        app_data = Path(app_data_dir or Path.home() / ".gemini" / "antigravity")
        roots = workspace_roots if workspace_roots is not None else (
            os.environ.get("AGY_WORKSPACE_ROOTS") or os.getcwd()).split(os.pathsep)
        self.exe = find_cli("agy", exe)
        self.store = TranscriptStore(brain_dir or app_data / "brain", filter(None, roots))
        self.client = AcpClient(self.exe, app_data, self._update, spawn=spawn, timeout=timeout,
                                skip_permissions=skip_permissions, on_lost=self._lost)
        self.timeout, self.prompt_timeout = timeout, prompt_timeout
        self.events, self.ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self.sessions, self.active = {}, {}
        self.lock, self.submit_lock, self.closed = Lock(), Lock(), False
        self.workspaces = WorkspaceCatalog()
        self.register_workspace = self.workspaces.register
        self.model_cache = None

    def health(self):
        conn = self.client.conn
        return {"adapter_id": self.id, "steer_mode": "restart",
                "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "connected": bool(not self.closed and conn and conn.ready and conn.alive)}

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
                raise AdapterError(404, "not_found", "Unknown Antigravity session")
            rows = rows or []
            if session:
                live = list(session["messages"])
                if active and active.parts:
                    live.append({"role": "assistant", "text": "".join(active.parts)})
                overlap = 0
                for disk, local in zip(rows[session["anchor"]:], live):
                    if disk != local:
                        break
                    overlap += 1
                rows.extend(dict(row) for row in live[overlap:])
                stamp = max(stamp, session["stamp"])
            title = next((row["text"].splitlines()[0] for row in rows if row["role"] == "user"), "Untitled")
            return {"id": tid, "title": title[:120], "preview": rows[-1]["text"][:240] if rows else "",
                    "updated_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                    "workspace_id": session["workspace"] if session else None,
                    "running": bool(active and active.conn.alive), "messages": rows}

    def list_threads(self, *, cursor=None, limit=40):
        try:
            stamp, tid = cursor.split(":", 1) if cursor is not None else ("inf", "")
            bound = (float(stamp), tid)
            if type(limit) is not int or limit < 1 or (
                cursor is not None and (not tid or not math.isfinite(bound[0]))
            ):
                raise ValueError()
        except (AttributeError, ValueError, TypeError) as exc:
            raise AdapterError(400, "invalid_request", "Invalid pagination") from exc
        stamps = self.store.timestamps()
        with self.lock:
            for tid, session in self.sessions.items():
                stamps[tid] = max(stamps.get(tid, 0), session["stamp"])
        keys = sorted(((t, tid) for tid, t in stamps.items() if (t, tid) < bound), reverse=True)
        page = []
        for stamp, tid in keys[:limit]:
            try:
                row = self._detail(tid, self.store.read(tid)[0], stamp)
            except AdapterError:
                continue
            del row["messages"]
            page.append(row)
        more = len(keys) > limit
        next_cursor = f"{keys[limit - 1][0]}:{keys[limit - 1][1]}" if more else None
        return {"threads": page, "next_cursor": next_cursor, "has_more": more}

    def get_thread(self, thread_id):
        if not isinstance(thread_id, str):
            raise AdapterError(404, "not_found", "Unknown Antigravity session")
        rows, stamp = self.store.read(thread_id)
        return self._detail(thread_id, rows, stamp)

    def start_turn(self, req):
        if not isinstance(req.prompt, str) or not req.prompt.strip():
            raise AdapterError(400, "invalid_request", "Prompt must not be blank")
        content, paths, budget = [], [], IMAGE_BUDGET
        for part in req.attachments:
            if isinstance(part, dict) and "media_id" in part:
                media = media_descriptor(part)
                if media["mime"] in IMAGE_MIMES and media["size"] <= budget:
                    try:
                        path = Path(media["path"])
                        before = path.lstat()
                        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                                or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            raise OSError("Unsafe media file")
                        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                     | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
                        with os.fdopen(fd, "rb") as source:
                            actual = os.fstat(source.fileno())
                            if actual.st_nlink != 1 or not os.path.samestat(actual, before):
                                raise OSError("Media file changed")
                            raw = source.read(budget + 1)
                    except OSError as exc:
                        raise AdapterError(404, "media_not_found", "Uploaded media not found") from exc
                    if len(raw) != media["size"]:
                        raise AdapterError(404, "media_not_found", "Uploaded media changed")
                    budget -= len(raw)
                    content.append({"type": "image", "data": b64encode(raw).decode("ascii"), "mimeType": media["mime"]})
                else:
                    paths.append(media["path"])
                continue
            if not isinstance(part, dict) or part.get("type") not in ("image", "audio", "resource", "resource_link"):
                raise AdapterError(400, "invalid_request", "Expected an ACP attachment content block")
            content.append(part)
        content.insert(0, {"type": "text", "text": prompt_with_files(req.prompt, paths)})
        with self.submit_lock:
            previous = self.ledger.get(req.request_id) if req.request_id else None
            if isinstance(previous, AdapterError):
                raise AdapterError(previous.status, previous.code, str(previous))
            if previous is not None:
                return dict(previous)
            try:
                receipt = self._start(req, content)
            except AdapterError as exc:
                if req.request_id and exc.code in UNCERTAIN:
                    self.ledger.put(req.request_id, AdapterError(exc.status, exc.code, str(exc)))
                raise
            if req.request_id:
                self.ledger.put(req.request_id, receipt)
            return dict(receipt)

    def _start(self, req, content):
        tid = req.thread_id
        rows = self.store.read(tid)[0] if tid else None
        with self.lock:
            session = self.sessions.get(tid)
            if tid and session is None and rows is None:
                raise AdapterError(404, "not_found", "Unknown Antigravity session")
            if tid in self.active:
                raise AdapterError(409, "session_busy", "Session already has a prompt")
        roots = {row["id"]: row["path"] for row in self.list_workspaces()}
        workspace = req.workspace_id or (session["workspace"] if session else None) or next(iter(roots), None)
        if workspace not in roots or (session and session["workspace"] != workspace):
            raise AdapterError(400, "invalid_request", "Unknown or different workspace")
        conn = self.client.connection()
        if session is None or session["conn"] is not conn:
            params = {"cwd": roots[workspace], "mcpServers": []}
            if tid:
                result = conn.call("session/load", dict(params, sessionId=tid), self.timeout)
            else:
                result = conn.call("session/new", params, self.timeout)
                tid = result.get("sessionId") if isinstance(result, dict) else None
                if not isinstance(tid, str) or not tid:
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
                raise AdapterError(503, "offline", "Antigravity ACP is closed")
            future = conn.begin("session/prompt", {"sessionId": tid, "prompt": content})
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
            delta = (update.get("content") or {}).get("text")
            if kind == "agent_message_chunk" and isinstance(delta, str):
                active.parts.append(delta)
            self.events.publish("turn.delta", dict(update, delta=delta, turn_id=active.id), thread_id=tid)

    def _lost(self, conn):
        with self.lock:
            for session in self.sessions.values():
                if session["conn"] is conn:
                    session["conn"] = None

    def _finish(self, tid, run, future):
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
                if run.steering and error.code == "cancelled":
                    kind, payload = "turn.completed", {"status": "cancelled"}
                else:
                    run.error = error
                    kind, payload = "turn.failed", {"status": "failed", "code": error.code, "message": str(error)}
            self.active.pop(tid)
            session = self.sessions[tid]
            if text := "".join(run.parts).strip():
                session["messages"].append({"role": "assistant", "text": text})
            session["stamp"] = time()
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
                if active.steering:
                    raise AdapterError(409, "session_busy", "ACP cancellation is pending")
                active.conn.cancel(thread_id)
                active.steering = restart
            if not restart:
                return {"status": "cancellation_requested"}
            if not active.done.wait(self.timeout):
                raise AdapterError(504, "timed_out", "ACP did not confirm cancellation")
            if active.error is not None:
                raise active.error
            req = TurnRequest(text, thread_id=thread_id, model=active.model, effort=active.effort)
            result = self._start(req, [{"type": "text", "text": text}])
            return {"ok": True, "mode": "restart", "thread_id": thread_id, "turn_id": result["turn_id"]}

    def answer_approval(self, thread_id, request_id, decision):
        raise AdapterError(400, "unsupported", "ACP approval replies are not supported")

    def stream_events(self, *, since_seq=0):
        return self.events.stream(since_seq)

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.events.close()
        self.client.close()
