"""Antigravity ACP prompt lifecycle and local history projection."""

import math
import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from time import time
from typing import ClassVar
from uuid import uuid4

from hyperade_adapter_base import AdapterError, EventHub, IdempotencyLedger
from hyperade_adapter_base.discovery import find_cli

from .store import TranscriptStore
from .transport import UNCERTAIN, AcpClient

UPDATES = {"agent_message_chunk", "agent_thought_chunk", "tool_call", "tool_call_update"}


class AgyAcpAdapter:
    id = "agy-acp"
    display_name = "Antigravity ACP"
    capabilities: ClassVar[dict[str, bool]] = {
        "steer": False, "approvals": False, "media": True, "models": True, "workspaces": True,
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

    def health(self):
        conn = self.client.conn
        return {"adapter_id": self.id,
                "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "connected": bool(not self.closed and conn and conn.ready and conn.alive)}

    def list_workspaces(self):
        return self.store.list_workspaces()

    def _detail(self, tid, rows, stamp):
        with self.lock:
            session, active = self.sessions.get(tid), self.active.get(tid)
            if session is None and rows is None:
                raise AdapterError(404, "not_found", "Unknown Antigravity session")
            rows = rows or []
            if session:
                live = list(session["messages"])
                if active and active[2]:
                    live.append({"role": "assistant", "text": "".join(active[2])})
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
                    "running": bool(active and active[0].alive), "messages": rows}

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
        content = [{"type": "text", "text": req.prompt}]
        for part in req.attachments:
            if not isinstance(part, dict) or part.get("type") not in ("image", "audio", "resource", "resource_link"):
                raise AdapterError(400, "invalid_request", "Expected an ACP attachment content block")
            content.append(part)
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
                session.update(conn=conn, stamp=time(), config=result)
                self.sessions[tid] = session
        for category, value in (("model", req.model), ("thought_level", req.effort)):
            if value is None:
                continue
            config = session["config"] or {}
            option = next((row for row in config.get("configOptions") or []
                           if row.get("category") == category), None)
            if option:
                result = conn.call("session/set_config_option", {
                    "sessionId": tid, "configId": option["id"], "value": value,
                }, self.timeout)
                session["config"] = dict(config, **result)
            elif category == "model" and config.get("models"):
                conn.call("session/set_model", {"sessionId": tid, "modelId": value}, self.timeout)
            else:
                raise AdapterError(400, "unsupported", f"ACP did not advertise {category} selection")
        turn = uuid4().hex
        with self.lock:
            if self.closed:
                raise AdapterError(503, "offline", "Antigravity ACP is closed")
            future = conn.begin("session/prompt", {"sessionId": tid, "prompt": content})
            self.active[tid] = (conn, turn, [])
            session["messages"].append({"role": "user", "text": req.prompt.strip()})
            session["stamp"] = time()
            self.events.publish("turn.started", {"turn_id": turn}, thread_id=tid)
            self.events.publish("thread.updated", {"running": True}, thread_id=tid)
        Thread(target=self._finish, args=(tid, conn, turn, future), daemon=True).start()
        return {"thread_id": tid, "turn_id": turn, "status": "running"}

    def _update(self, conn, tid, update):
        kind = update.get("sessionUpdate")
        with self.lock:
            active = self.active.get(tid)
            if self.closed or not active or active[0] is not conn or kind not in UPDATES:
                return
            delta = (update.get("content") or {}).get("text")
            if kind == "agent_message_chunk" and isinstance(delta, str):
                active[2].append(delta)
            self.events.publish("turn.delta", dict(update, delta=delta, turn_id=active[1]), thread_id=tid)

    def _lost(self, conn):
        with self.lock:
            for session in self.sessions.values():
                if session["conn"] is conn:
                    session["conn"] = None

    def _finish(self, tid, conn, turn, future):
        try:
            result = conn.wait(future, self.prompt_timeout)
            if not isinstance(result, dict) or not isinstance(result.get("stopReason"), str):
                raise AdapterError(502, "protocol_error", "Missing ACP stop reason")
            kind, payload = "turn.completed", {"status": result["stopReason"]}
        except AdapterError as exc:
            kind, payload = "turn.failed", {"status": "failed", "code": exc.code, "message": str(exc)}
        with self.lock:
            _, _, parts = self.active.pop(tid)
            session = self.sessions[tid]
            if text := "".join(parts).strip():
                session["messages"].append({"role": "assistant", "text": text})
            session["stamp"] = time()
            if not self.closed:
                self.events.publish(kind, dict(payload, turn_id=turn), thread_id=tid)
                self.events.publish("thread.updated", {"running": False}, thread_id=tid)

    def steer_or_stop(self, thread_id, action, text=""):
        if action == "steer":
            raise AdapterError(400, "unsupported", "ACP does not support steer")
        if action != "stop":
            raise AdapterError(400, "invalid_request", "Expected stop or steer")
        with self.lock:
            active = self.active.get(thread_id)
            if not active or not active[0].alive:
                raise AdapterError(404, "not_found", "No active ACP prompt")
            active[0].cancel(thread_id)
        return {"status": "cancellation_requested"}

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
