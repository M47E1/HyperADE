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
from hyperade_adapter_base.process import (stream_prompt, close_process_tree, start_process_group,
                                            terminate_process, windows_command as _windows_command)
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from ._projection import LINE_LIMIT, Projection, Reply, frame, obj, offset, parts, stamp, title, workspace
@dataclass
class _Turn:
    process: object
    thread: dict
    initial: str
    request_id: str | None
    model: str | None
    effort: str | None
    blocks: Reply
    cancelled: bool = False
    done: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    reply: list[str] = field(default_factory=list)
    partial: dict[tuple[int, str], list[str]] = field(default_factory=dict)
    block: int | None = None
    message_id: str | None = None

class ClaudeCodeAdapter:
    id, display_name = "claude-code", "Claude Code"
    capabilities = {"steer": True, "approvals": False, "media": True, "models": True, "workspaces": True}
    def __init__(self, *, node_id="local", cli_path=None, projects_dir=None, default_cwd=None,
                 spawn=None, permission_mode=None, exit_timeout=5.0):
        self._explicit_cli = cli_path
        self._cli, self._system = self._find_cli(), Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
        self._default = os.path.abspath(default_cwd or os.getcwd())
        self._disk = Projection(projects_dir if projects_dir is not None else Path.home() / ".claude/projects")
        self._permission, self._spawn, self._exit_timeout = permission_mode, spawn or sp.Popen, exit_timeout
        self._hub, self._ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self._lock, self._submit, self._active, self._aliases = Lock(), Lock(), {}, {}
        self._recent, self._closed, self._created = {}, False, WorkspaceCatalog(workspace)
        self.register_workspace = self._created.register
        self.unregister_workspace = self._created.unregister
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
        item = {key: value for key, value in row.items() if key not in ("cwd", "messages")}
        item["workspace_id"] = (workspace(row["cwd"]) or {}).get("id")
        return item
    def list_threads(self, *, cursor=None, limit=40):
        start, disk = offset(cursor, limit), self._disk.read()
        with self._lock:
            rows = sorted(self._merged(disk).values(), key=lambda r: (r["updated_at"], r["id"]), reverse=True)
            page = [self._view(row) for row in rows[start:start + limit]]
        end = start + len(page)
        return {"threads": page, "next_cursor": str(end) if end < len(rows) else None, "has_more": end < len(rows)}
    def thread_key(self, thread_id):
        with self._lock:
            sid = self._aliases.get(thread_id, thread_id)
            return next((alias for alias, target in self._aliases.items() if target == sid), sid)
    def get_thread(self, thread_id):
        disk = self._disk.read(self._aliases.get(thread_id, thread_id))
        with self._lock:
            row = self._merged(disk).get(self._aliases.get(thread_id, thread_id))
            if row is None:
                raise AdapterError(404, "not_found", "Claude Code session not found")
            view = dict(self._view(row), messages=deepcopy(row["messages"]))
            if (run := self._active.get(row["id"])) and (run.reply or run.blocks):
                view["messages"].append(run.blocks.message("".join(run.reply), model=run.model, effort=run.effort))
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
        if len(req.attachments) > 8:
            raise AdapterError(400, "invalid_request", "Too many attachments")
        paths = [media_descriptor(part)["path"] for part in req.attachments]
        prompt = encode_prompt(prompt_with_files(req.prompt, paths))
        disk = self._disk.read(self._aliases.get(req.thread_id, req.thread_id))
        with self._submit:
            return self._start(req, disk, prompt)
    def _start(self, req, disk, prompt):
        with self._lock:
            cached = self._ledger.get(req.request_id) if req.request_id else None
            if cached is not None:
                return dict(cached)
            resume = self._aliases.get(req.thread_id, req.thread_id)
            key = resume if resume is not None else str(uuid4())
            if key in self._active:
                raise AdapterError(409, "conflict", "A turn is already running on this session")
            rows = self._merged(disk)
            previous = rows.get(key, {})
            cwd = previous.get("cwd") or self._default
            if req.workspace_id is not None:
                try:
                    cwd = self._workspaces(rows)[req.workspace_id]["path"]
                except KeyError as exc:
                    raise AdapterError(404, "not_found", "Claude Code workspace not found") from exc
            history = previous.get("messages", [])
            row = {"id": key, "title": previous.get("title") or title(req.prompt), "cwd": cwd,
                   "running": True, "updated_at": stamp(), "truncated": previous.get("truncated", False) or len(history) > 127,
                   "messages": history[-127:] + [{"role": "user", "text": req.prompt}]}
        try:
            argv = self._command(key, resume, req)
            child = start_process_group(self._spawn, argv, cwd=cwd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE)
        except (OSError, ValueError) as exc:
            raise AdapterError(503, "unavailable", "Could not start Claude Code CLI") from exc
        with self._lock:
            closed = self._closed
            if not closed and key not in self._active and key not in self._aliases:
                blocks = Reply(self._hub, key, uuid4().hex)
                run = self._active[key] = _Turn(child, row, key, req.request_id, req.model, req.effort, blocks)
                self._recent[key] = row
                reply = {"accepted": True, "status": "running", "thread_id": key,
                         "turn_id": blocks.turn_id, "request_id": req.request_id}
                if req.request_id:
                    self._ledger.put(req.request_id, reply)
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
        self._hub.publish(kind, {"request_id": run.request_id, "initial_thread_id": run.initial,
                                 "turn_id": run.blocks.turn_id, **payload},
                          thread_id=run.thread["id"])
    def _identify(self, run, key):
        old = run.thread["id"]
        if not isinstance(key, str) or not key.strip() or key == old:
            return
        if key in self._active or key in self._aliases:
            raise ValueError("Conflicting CLI session id")
        self._aliases = {alias: key if target == old else target for alias, target in self._aliases.items()}
        self._aliases[old] = key
        self._active[key] = self._active.pop(old)
        self._recent[key] = self._recent.pop(old)
        run.thread["id"] = run.blocks.thread_id = key
        self._emit(run, "thread.updated")
    def _delta(self, run, kind, text):
        run.blocks.text(text, kind)
        if kind == "text" and text:
            run.reply.append(text)
            run.thread["updated_at"] = stamp()
            self._emit(run, "turn.delta", text=text)
    def _frame(self, run, row):
        kind = row.get("type")
        if kind == "result" or kind == "system" and row.get("subtype") == "init":
            self._identify(run, row.get("session_id"))
            if run.model is None and isinstance(row.get("model"), str):
                run.model = row["model"]
            if isinstance(row.get("session_id"), str) and row["session_id"]:
                run.ready.set()
        event, message = obj(row.get("event")), obj(row.get("message"))
        if kind == "stream_event":
            subtype, index = event.get("type"), event.get("index")
            if (subtype == "message_start" and isinstance(msg := event.get("message"), dict)
                    and ("id" not in msg or isinstance(msg["id"], str) and msg["id"])):
                run.partial.clear()
                run.block, run.message_id = None, msg.get("id")
            if subtype not in ("content_block_start", "content_block_delta") or type(index) is not int or index < 0:
                return
            block = obj(event.get("content_block" if subtype == "content_block_start" else "delta"))
            if block.get("type") not in ("text", "text_delta", "thinking", "thinking_delta", "tool_use", "tool_result"): return
            field = block["type"].removesuffix("_delta")
            if field in ("text", "thinking") and not isinstance(block.get(field), str): return
            run.block, content = index, [block]
        elif kind == "result" and not row.get("is_error") and not run.reply:
            content = parts(row.get("result"))
        else:
            content = parts(message.get("content")) if kind in ("assistant", "user") else [row]
        match = not row.get("parent_tool_use_id") and (not run.message_id or message.get("id") in (run.message_id, None))
        separator = ""
        for index, part in enumerate(content, (run.block or 0) if len(content) == 1 else 0):
            name = part.get("type")
            if name not in ("text", "text_delta", "thinking", "thinking_delta"):
                run.blocks.tool_part(part, row)
                continue
            name = name.removesuffix("_delta")
            if kind == "user" or not isinstance(text := part.get(name), str) or not text:
                continue
            chunks = run.partial.setdefault((index, name), [])
            prefix = "".join(chunks) if kind == "assistant" and match else ""
            if text.startswith(prefix):
                suffix = text[len(prefix):]
                if kind == "stream_event" or prefix:
                    chunks.append(suffix)
                elif name == "text":
                    suffix = separator + suffix
                self._delta(run, name, suffix)
                if name == "text":
                    separator = "\n"
    def _read(self, run, prompt):
        child, error = run.process, None
        def receive(raw):
            nonlocal error
            row = frame(raw)
            with self._lock:
                if not run.cancelled:
                    self._frame(run, row)
            if row.get("type") == "result" and row.get("is_error"):
                error = "Claude Code reported a turn error"
        try:
            code, failed = stream_prompt(child, prompt, LINE_LIMIT, receive, exit_timeout=self._exit_timeout)
            error = error or (f"Claude Code exited with status {code}" if code else None)
            if failed:
                error = error or "Could not send prompt to Claude Code"
        except (OSError, ValueError, sp.TimeoutExpired):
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
            if self._active.get(key) is not run or run.cancelled != cancelled:
                return
            self._active.pop(key)
            run.blocks.finish()
            text = "".join(run.reply)
            if text or run.blocks:
                run.thread["messages"].append(run.blocks.message(text, model=run.model, effort=run.effort))
            run.thread.update(running=False, updated_at=stamp())
            self._recent[key] = self._recent.pop(key)
            for old in list(self._recent)[:-128]:
                if old not in self._active:
                    self._recent.pop(old)
            self._aliases = {alias: target for alias, target in self._aliases.items() if target in self._recent}
            if error:
                self._emit(run, "turn.failed", error=error, cancelled=cancelled)
            else:
                self._emit(run, "turn.completed", text=text, status="cancelled" if cancelled else "completed")
            run.done.set()
            run.ready.set()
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
            result = self._start(req, self._disk.read(req.thread_id), prompt)
            return {"ok": True, "mode": "restart", "thread_id": thread_id, "turn_id": result["turn_id"]}
    def answer_approval(self, *args, **kwargs):
        raise AdapterError(400, "unsupported", "Claude Code adapter does not support interactive approvals")
    def stream_events(self, *, since_seq=0):
        return self._hub.stream(since_seq=since_seq)
    def close(self):
        with self._lock:
            if self._closed:
                return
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
