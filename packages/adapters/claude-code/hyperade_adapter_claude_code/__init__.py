from copy import deepcopy
from dataclasses import dataclass, field
import os
import subprocess as sp
from pathlib import Path
from threading import Event, Lock, Thread
from uuid import uuid4
from hyperade_adapter_base import AdapterError, EventHub, IdempotencyLedger, TurnRequest
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli, prepare_cli_change, require_launch_executable
from hyperade_adapter_base.probe import probe_auth_status
from hyperade_adapter_base.media import encode_prompt, media_descriptor, prompt_with_files
from hyperade_adapter_base.models import curated_models
from hyperade_adapter_base.process import (bounded_lines, close_process_tree, start_process_group,
                                            terminate_process, windows_command as _windows_command)
from hyperade_adapter_base.protocol import PartialMessage, TurnContent, TurnMeta, safe_text, turn_meta
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from ._projection import LINE_LIMIT, Projection, blocks, frame, obj, offset, stamp, title, workspace
@dataclass
class _Turn:
    process: object
    thread: dict
    initial: str
    request_id: str | None
    turn_id: str
    model: str | None
    effort: str | None
    cancelled: bool = False
    done: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    reply: list[str] = field(default_factory=list)
    partial: PartialMessage = field(default_factory=PartialMessage)
    content: TurnContent = field(default_factory=TurnContent)
    meta: TurnMeta = field(default_factory=dict)

class ClaudeCodeAdapter:
    id, display_name = "claude-code", "Claude Code"
    capabilities = {"steer": True, "approvals": False, "media": True, "models": True, "workspaces": True}
    def __init__(self, *, node_id="local", cli_path=None, projects_dir=None, default_cwd=None,
                 spawn=None, permission_mode=None):
        self._explicit_cli = cli_path
        self._cli, self._system = self._find_cli(), Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
        self._default = os.path.abspath(default_cwd or os.getcwd())
        self._disk = Projection(projects_dir if projects_dir is not None else Path.home() / ".claude/projects")
        self._permission, self._spawn = permission_mode, spawn or sp.Popen
        self._hub, self._ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self._lock, self._submit, self._active, self._aliases = Lock(), Lock(), {}, {}
        self._recent, self._closed, self._created = {}, False, WorkspaceCatalog(workspace)
        self.register_workspace = self._created.register
    def _find_cli(self): return find_cli("claude", self._explicit_cli, windows_suffixes=(".exe", ".cmd", ".ps1"))
    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        with self._submit, self._lock:
            if self._closed or self._active: return False
            self._cli, self._explicit_cli = prepare_cli_change("claude", self._explicit_cli, explicit, before_apply,
                                                              windows_suffixes=(".exe", ".cmd", ".ps1"))
            return True
    set_executable = commit_executable = refresh_executable
    def probe(self, timeout=8.0): return probe_auth_status(
        self.id, [self._cli] if self.health()["online"] else [], timeout, spawn=self._spawn, explicit=self._explicit_cli)
    def health(self):
        return dict(online=bool(not self._closed and self._cli and os.path.isfile(self._cli)),
                    adapter_id=self.id, cli_path=self._cli, steer_mode="restart")
    def list_models(self):
        return curated_models(self.id)
    def _merged(self, disk):
        return disk | {key: row for key, row in self._recent.items()
                       if row["running"] or key not in disk or row["updated_at"] >= disk[key]["updated_at"]}
    def _workspaces(self, rows):
        found = {item["id"]: item for path in [self._default, *(r["cwd"] for r in rows.values())]
                 if (item := workspace(path)) is not None}
        return found | {item["id"]: item for item in self._created.list()}
    def list_workspaces(self):
        disk = self._disk.read()
        with self._lock:
            return list(self._workspaces(self._merged(disk)).values())
    @staticmethod
    def _view(row):
        return dict({key: value for key, value in row.items() if key not in ("cwd", "messages")},
                    workspace_id=(workspace(row["cwd"]) or {}).get("id"))
    def list_threads(self, *, cursor=None, limit=40):
        start, disk = offset(cursor, limit), self._disk.read()
        with self._lock:
            rows = sorted(self._merged(disk).values(), key=lambda r: (r["updated_at"], r["id"]), reverse=True)
            end = min(start + limit, len(rows))
            return {"threads": [self._view(row) for row in rows[start:end]],
                    "next_cursor": str(end) if end < len(rows) else None, "has_more": end < len(rows)}
    def thread_key(self, thread_id):
        with self._lock:
            sid = self._aliases.get(thread_id, thread_id)
            return next((alias for alias, target in self._aliases.items() if target == sid), sid)
    def get_thread(self, thread_id):
        disk = self._disk.read()
        with self._lock:
            row = self._merged(disk).get(self._aliases.get(thread_id, thread_id))
            if row is None:
                raise AdapterError(404, "not_found", "Claude Code session not found")
            view = dict(self._view(row), messages=deepcopy(row["messages"]))
            if (run := self._active.get(row["id"])) and (run.reply or run.content.blocks):
                view["messages"].append(run.content.message("".join(run.reply), run.meta))
            return view
    def _command(self, key, resume, req):
        exe = require_launch_executable(self._cli if not self._closed else None, self._explicit_cli,
                                        "Claude Code CLI is unavailable", code="unavailable")
        argv = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        for flag, value in (("--resume" if resume else "--session-id", key), ("--model", req.model), ("--effort", req.effort),
                            ("--permission-mode", self._permission)):
            if value is not None:
                if not isinstance(value, str) or not value.strip() or value.startswith("-") or any(ord(c) < 32 for c in value):
                    raise AdapterError(400, "invalid_request", f"Invalid value for {flag}")
                argv.extend((flag, value))
        return _windows_command(argv, self._system) if os.name == "nt" and Path(argv[0]).suffix.lower() in (".cmd", ".bat", ".ps1") else argv
    def start_turn(self, req: TurnRequest):
        if not isinstance(req.prompt, str) or not req.prompt.strip():
            raise AdapterError(400, "invalid_request", "A nonblank prompt is required")
        if len(req.attachments) > 8: raise AdapterError(400, "invalid_request", "Too many attachments")
        prompt = encode_prompt(prompt_with_files(req.prompt, [media_descriptor(p)["path"] for p in req.attachments]))
        disk = self._disk.read()
        with self._submit: return self._start(req, disk, prompt)
    def _start(self, req, disk, prompt):
        with self._lock:
            if req.request_id and (cached := self._ledger.get(req.request_id)) is not None:
                return dict(cached)
            resume = self._aliases.get(req.thread_id, req.thread_id)
            key = resume if resume is not None else str(uuid4())
            if key in self._active:
                raise AdapterError(409, "conflict", "A turn is already running on this session")
            rows = self._merged(disk)
            previous = rows.get(key, {})
            cwd = previous.get("cwd") or self._default
            if req.workspace_id is not None:
                selected = self._workspaces(rows).get(req.workspace_id)
                if selected is None: raise AdapterError(404, "not_found", "Claude Code workspace not found")
                cwd = selected["path"]
            row = {"id": key, "title": previous.get("title") or title(req.prompt), "cwd": cwd,
                   "running": True, "updated_at": stamp(), "messages": previous.get("messages", [])[-127:] +
                   [{"role": "user", "text": req.prompt}]}
        try:
            argv = self._command(key, resume, req)
            child = start_process_group(self._spawn, argv, cwd=cwd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE)
        except (OSError, ValueError) as exc:
            raise AdapterError(503, "unavailable", "Could not start Claude Code CLI") from exc
        with self._lock:
            closed = self._closed
            if not closed and key not in self._active and key not in self._aliases:
                run = self._active[key] = _Turn(child, row, key, req.request_id, uuid4().hex, req.model, req.effort)
                self._recent[key] = row
                reply = {"accepted": True, "status": "running", "thread_id": key,
                         "turn_id": run.turn_id, "request_id": req.request_id}
                if req.request_id: self._ledger.put(req.request_id, reply)
                self._emit(run, "turn.started")
                Thread(target=self._read, args=(run, prompt), daemon=True).start()
                return dict(reply)
        child.stdin.close()
        try:
            terminate_process(child, 2)
        finally:
            for pipe in (child.stdout, child.stderr):
                pipe.close()
        if closed:
            raise AdapterError(503, "unavailable", "Claude Code CLI is unavailable")
        raise AdapterError(409, "conflict", "A turn is already running on this session")
    def _emit(self, run, kind, **payload):
        self._hub.publish(kind, dict(request_id=run.request_id, initial_thread_id=run.initial, turn_id=run.turn_id,
                                     **payload), thread_id=run.thread["id"])
    def _identify(self, run, key):
        old = run.thread["id"]
        if not isinstance(key, str) or not key.strip() or key == old: return
        if key in self._active or key in self._aliases:
            raise ValueError("Conflicting CLI session id")
        self._aliases = {alias: key if target == old else target for alias, target in self._aliases.items()}
        self._aliases[old] = key
        self._active[key], self._recent[key] = self._active.pop(old), self._recent.pop(old)
        run.thread["id"] = key
        self._emit(run, "thread.updated")
    def _delta(self, run, text):
        if isinstance(text, str) and text:
            run.reply.append(text)
            run.thread["updated_at"] = stamp()
            self._emit(run, "turn.delta", text=text)
            self._block(run, {"kind": "text", "text": safe_text(text)})
    def _block(self, run, block):
        run.content.publish(self._hub, run.thread["id"], run.turn_id, block)
    def _tool(self, run, part):
        self._block(run, run.content.native_tool_snapshot(part))
    def _frame(self, run, row):
        kind, top = row.get("type"), not row.get("parent_tool_use_id")
        if kind == "result" or kind == "system" and row.get("subtype") == "init":
            sid = row.get("session_id")
            self._identify(run, sid)
            if run.model is None and isinstance(row.get("model"), str): run.model = row["model"]
            if isinstance(sid, str) and sid: run.ready.set()
        if kind == "stream_event":
            event = obj(row.get("event"))
            subtype, index = event.get("type"), event.get("index", 0)
            if subtype == "message_start":
                message = obj(event.get("message"))
                run.partial.begin(message.get("id"), top_level=top)
                if top and isinstance(message.get("model"), str): run.model = message["model"]
            elif type(index) is int:
                part = obj(event.get("content_block" if subtype == "content_block_start" else "delta"))
                if subtype in ("content_block_start", "content_block_delta") and part.get("type") in ("text", "text_delta"):
                    self._delta(run, run.partial.text_delta(index, part.get("text")))
                elif top and part.get("type") in ("thinking", "thinking_delta"):
                    run.partial.thought_delta(index, part.get("thinking"))
                elif top and subtype == "content_block_stop":
                    self._block(run, run.partial.finish_thought(index))
                elif top and subtype == "content_block_start":
                    self._tool(run, part)
        elif kind in ("assistant", "user"):
            message = obj(row.get("message"))
            mid, content, pending = message.get("id"), message.get("content"), run.partial.message_id
            if top and isinstance(content, list):
                for part in content:
                    part = obj(part)
                    if part.get("type") == "thinking" and kind == "assistant":
                        self._block(run, run.partial.thought(mid or run.partial.thought_message_id, part.get("thinking")))
                    else: self._tool(run, part)
            if kind == "assistant":
                for index, text in blocks(content):
                    self._delta(run, run.partial.text_suffix(index, text, single=isinstance(content, list) and len(content) == 1,
                                                             matches=top and (not pending or mid in (pending, None))))
        elif kind == "result":
            usage = obj(row.get("usage"))
            run.meta = turn_meta(model=run.model, effort=run.effort, duration_ms=row.get("duration_ms"),
                                 input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
            if not row.get("is_error") and not run.reply: self._delta(run, row.get("result"))
    def _read(self, run, prompt):
        child, error, input_failed = run.process, None, Event()
        def write():
            try:
                with child.stdin as pipe: pipe.write(prompt)
            except (OSError, ValueError):
                input_failed.set()
        def drain():
            try:
                with child.stderr as pipe:
                    while pipe.read(4096): pass
            except OSError:
                pass
        writer = Thread(target=write, daemon=True)
        writer.start()
        Thread(target=drain, daemon=True).start()
        try:
            with child.stdout:
                for raw in bounded_lines(child.stdout, LINE_LIMIT):
                    row = frame(raw)
                    with self._lock:
                        if not run.cancelled:
                            self._frame(run, row)
                    if row.get("type") == "result" and row.get("is_error"):
                        error = "Claude Code reported a turn error"
            code = child.wait()
            writer.join(0.2)
            error = error or (f"Claude Code exited with status {code}" if code else None)
            if input_failed.is_set():
                error = error or "Could not send prompt to Claude Code"
        except (OSError, ValueError):
            error = "Claude Code stream interrupted"
            if not run.cancelled:
                terminate_process(child, 2)
        finally:
            try:
                close_process_tree(child, 2)
            finally:
                self._finish(run, error)
    def _finish(self, run, error, *, cancelled=False):
        with self._lock:
            key = run.thread["id"]
            if self._active.get(key) is not run or run.cancelled != cancelled: return
            self._active.pop(key)
            text = "".join(run.reply)
            meta = run.meta or turn_meta(model=run.model, effort=run.effort)
            if text or run.content.blocks:
                run.thread["messages"].append(run.content.message(text, meta))
            run.thread.update(running=False, updated_at=stamp())
            self._recent[key] = self._recent.pop(key)
            for old in list(self._recent)[:-128]:
                if old not in self._active: self._recent.pop(old)
            self._aliases = {alias: target for alias, target in self._aliases.items() if target in self._recent}
            if meta: self._hub.publish("turn.metrics", {"turn_id": run.turn_id, "meta": meta}, thread_id=key)
            if error: self._emit(run, "turn.failed", error=error, cancelled=cancelled)
            else: self._emit(run, "turn.completed", text=text, status="cancelled" if cancelled else "completed")
            for flag in (run.done, run.ready): flag.set()
    def _cancel(self, run, *, restart=False):
        stopped = False
        try:
            stopped = terminate_process(run.process, 2)
        finally:
            error = (None if restart and stopped else
                     "Claude Code turn cancelled" if stopped else "Could not stop Claude Code turn")
            self._finish(run, error, cancelled=True)
        return stopped
    def steer_or_stop(self, thread_id, action, text=""):
        restart = action == "steer"
        if action not in ("stop", "steer") or (restart and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_action", "Expected stop or steer with text")
        prompt = encode_prompt(text) if restart else None
        with self._submit:
            with self._lock:
                run = self._active.get(self._aliases.get(thread_id, thread_id))
                if run is None or run.cancelled:
                    raise AdapterError(404, "not_found", "No running Claude Code turn")
            if restart and not run.ready.wait(5):
                raise AdapterError(409, "session_not_ready", "Claude Code has not initialized this session")
            with self._lock:
                if run.cancelled or self._active.get(run.thread["id"]) is not run:
                    raise AdapterError(404, "not_found", "No running Claude Code turn")
                run.cancelled = True
            if not self._cancel(run, restart=restart):
                raise AdapterError(504, "timed_out", "Could not stop Claude Code turn")
            if not restart:
                return {"ok": True, "thread_id": run.thread["id"]}
            req = TurnRequest(text, thread_id=run.thread["id"], model=run.model, effort=run.effort)
            result = self._start(req, self._disk.read(), prompt)
            return {"ok": True, "mode": "restart", "thread_id": thread_id, "turn_id": result["turn_id"]}
    def answer_approval(self, *args, **kwargs):
        raise AdapterError(400, "unsupported", "Claude Code adapter does not support interactive approvals")
    def stream_events(self, *, since_seq=0):
        return self._hub.stream(since_seq=since_seq)
    def close(self):
        with self._lock:
            if self._closed: return
            self._closed = True
            runs = list(self._active.values())
            stopping = [run for run in runs if not run.cancelled]
            for run in stopping:
                run.cancelled = True
        for run in stopping:
            self._cancel(run)
        for run in runs:
            run.done.wait()
        self._hub.close()
