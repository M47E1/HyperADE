from copy import deepcopy
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
from threading import Event, Lock, Thread
from uuid import uuid4

from hyperade_adapter_base import AdapterError, EventHub, IdempotencyLedger, TurnRequest
from ._projection import LINE_LIMIT, Projection, blocks, frame, obj, offset, stamp, title, workspace

def _windows_command(argv, system):
    cli, *args = argv
    suffix = Path(cli).suffix.lower()
    if suffix not in (".cmd", ".bat", ".ps1"):
        return argv
    if any(not re.fullmatch(r"[\w.:/@+\[\]-]+", arg, re.ASCII) for arg in args):
        raise AdapterError(400, "invalid_request", "Unsafe argument for a Windows launcher")
    if suffix == ".ps1":
        return [str(system / "WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                "-ExecutionPolicy", "Bypass", "-File", cli, *args]
    if re.search(r'["%!^&|<>\x00-\x1f]', cli):
        raise AdapterError(400, "invalid_request", "Unsafe Windows batch launcher path")
    # cmd parses a raw command line, not Windows CRT argv quoting.
    return f'{sp.list2cmdline([str(system / "cmd.exe")])} /d /v:off /s /c ""{cli}" {" ".join(args)}"'

def _lines(pipe):
    while raw := pipe.readline(LINE_LIMIT + 2):
        if len(raw.rstrip(b"\r\n")) <= LINE_LIMIT and (len(raw) < LINE_LIMIT + 2 or raw.endswith(b"\n")):
            yield raw.rstrip(b"\r\n")
        elif not raw.endswith(b"\n"):
            while (raw := pipe.readline(65536)) and not raw.endswith(b"\n"):
                pass

@dataclass
class _Turn:
    process: object
    thread: dict
    initial: str
    request_id: str | None
    cancelled: bool = False
    done: Event = field(default_factory=Event)
    reply: list[str] = field(default_factory=list)
    partial: dict[int, list[str]] = field(default_factory=dict)
    block: int | None = None
    message_id: str | None = None

class ClaudeCodeAdapter:
    id = "claude-code"
    display_name = "Claude Code"
    capabilities = {"steer": False, "approvals": False, "media": False, "models": True, "workspaces": True}

    def __init__(self, *, node_id="local", cli_path=None, projects_dir=None, default_cwd=None,
                 spawn=None, permission_mode=None):
        found = cli_path
        if not found:
            found = shutil.which("claude") if os.name != "nt" else next((p
                for name in ("claude.exe", "claude.cmd", "claude.ps1") for root in os.get_exec_path()
                if os.path.isabs(root) and (p := shutil.which(os.path.join(root, name)))), None)
        self._cli = os.path.abspath(found) if found else None
        self._default = os.path.abspath(default_cwd) if default_cwd is not None else os.getcwd()
        self._disk = Projection(projects_dir if projects_dir is not None else Path.home() / ".claude/projects")
        self._system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        self._permission, self._spawn = permission_mode, spawn or sp.Popen
        self._online = bool(self._cli and (spawn is not None or os.path.isfile(self._cli)))
        self._wrapper = os.name == "nt" and bool(self._cli) and Path(self._cli).suffix.lower() in (".cmd", ".bat", ".ps1")
        self._hub, self._ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self._lock, self._submit, self._active, self._aliases = Lock(), Lock(), {}, {}
        self._recent, self._closed = {}, False

    def health(self):
        return {"online": self._online, "adapter_id": self.id, "cli_path": self._cli}
    def _merged(self, disk):
        return disk | {key: row for key, row in self._recent.items()
                       if row["running"] or key not in disk or row["updated_at"] >= disk[key]["updated_at"]}
    def _workspaces(self, rows):
        return {item["id"]: item for path in [self._default, *(r["cwd"] for r in rows.values())]
                if (item := workspace(path)) is not None}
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
    def get_thread(self, thread_id):
        disk = self._disk.read()
        with self._lock:
            row = self._merged(disk).get(self._aliases.get(thread_id, thread_id))
            if row is None:
                raise AdapterError(404, "not_found", "Claude Code session not found")
            view = dict(self._view(row), messages=deepcopy(row["messages"]))
            if (run := self._active.get(row["id"])) and run.reply:
                view["messages"].append({"role": "assistant", "text": "".join(run.reply)})
            return view
    def _command(self, thread_id, req):
        argv = [self._cli, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        for flag, value in (("--resume", thread_id), ("--model", req.model), ("--effort", req.effort),
                            ("--permission-mode", self._permission)):
            if value is not None:
                if not isinstance(value, str) or not value.strip() or value.startswith("-") or any(ord(c) < 32 for c in value):
                    raise AdapterError(400, "invalid_request", f"Invalid value for {flag}")
                argv.extend((flag, value))
        return _windows_command(argv, self._system) if self._wrapper else argv
    def start_turn(self, req: TurnRequest):
        if not isinstance(req.prompt, str) or not req.prompt.strip():
            raise AdapterError(400, "invalid_request", "A nonblank prompt is required")
        if req.attachments:
            raise AdapterError(400, "unsupported", "Claude Code adapter does not support attachments")
        try:
            prompt = req.prompt.encode("utf-8")
        except UnicodeError as exc:
            raise AdapterError(400, "invalid_request", "Prompt must be valid Unicode") from exc
        disk = self._disk.read()
        with self._submit:
            return self._start(req, disk, prompt)
    def _start(self, req, disk, prompt):
        with self._lock:
            cached = self._ledger.get(req.request_id) if req.request_id else None
            if cached is not None:
                return dict(cached)
            if self._closed or not self._online:
                raise AdapterError(503, "unavailable", "Claude Code CLI is unavailable")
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
            argv = self._command(resume, req)
            row = {"id": key, "title": previous.get("title") or title(req.prompt), "cwd": cwd,
                   "running": True, "updated_at": stamp(), "messages": previous.get("messages", [])[-127:] +
                   [{"role": "user", "text": req.prompt}]}
        try:
            child = self._spawn(argv, cwd=cwd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE)
        except (OSError, ValueError) as exc:
            raise AdapterError(503, "unavailable", "Could not start Claude Code CLI") from exc
        with self._lock:
            closed = self._closed
            if not closed and key not in self._active and key not in self._aliases:
                run = self._active[key] = _Turn(child, row, key, req.request_id)
                self._recent[key] = row
                reply = {"accepted": True, "status": "running", "thread_id": key, "request_id": req.request_id}
                if req.request_id:
                    self._ledger.put(req.request_id, reply)
                self._emit(run, "turn.started")
                Thread(target=self._read, args=(run, prompt), daemon=True).start()
                return dict(reply)
        child.stdin.close()
        try:
            self._terminate(child)
        finally:
            for pipe in (child.stdout, child.stderr):
                pipe.close()
        if closed:
            raise AdapterError(503, "unavailable", "Claude Code CLI is unavailable")
        raise AdapterError(409, "conflict", "A turn is already running on this session")
    def _emit(self, run, kind, **payload):
        self._hub.publish(kind, {"request_id": run.request_id, "initial_thread_id": run.initial, **payload},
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
        run.thread["id"] = key
        self._emit(run, "thread.updated")
    def _delta(self, run, text):
        if isinstance(text, str) and text:
            run.reply.append(text)
            run.thread["updated_at"] = stamp()
            self._emit(run, "turn.delta", text=text)
    def _frame(self, run, row):
        kind = row.get("type")
        if kind == "result" or kind == "system" and row.get("subtype") == "init":
            self._identify(run, row.get("session_id"))
        if kind == "stream_event":
            event = obj(row.get("event"))
            subtype, index = event.get("type"), event.get("index", 0)
            if subtype == "message_start":
                run.partial.clear()
                run.block = None
                run.message_id = obj(event.get("message")).get("id")
            elif type(index) is int and subtype in ("content_block_start", "content_block_delta"):
                part = obj(event.get("content_block" if subtype.endswith("start") else "delta"))
                if part.get("type") in ("text", "text_delta") and isinstance(text := part.get("text"), str):
                    run.block = index
                    run.partial.setdefault(index, []).append(text)
                    self._delta(run, text)
        elif kind == "assistant":
            message = obj(row.get("message"))
            match = not row.get("parent_tool_use_id") and (not run.message_id or message.get("id") in (run.message_id, None))
            content = message.get("content")
            for index, text in blocks(content):
                if isinstance(content, list) and len(content) == 1 and run.block is not None:
                    index = run.block
                prefix = "".join(run.partial.get(index, ())) if match else ""
                if text.startswith(prefix):
                    self._delta(run, text[len(prefix):])
                    if prefix:
                        run.partial[index] = [text]
        elif kind == "result" and not row.get("is_error") and not run.reply:
            self._delta(run, row.get("result"))
    def _read(self, run, prompt):
        child, error, input_failed = run.process, None, Event()
        def write():
            try:
                with child.stdin:
                    child.stdin.write(prompt)
            except (OSError, ValueError):
                input_failed.set()
        def drain():
            try:
                with child.stderr:
                    while child.stderr.read(4096):
                        pass
            except OSError:
                pass
        writer = Thread(target=write, daemon=True)
        writer.start()
        Thread(target=drain, daemon=True).start()
        try:
            with child.stdout:
                for raw in _lines(child.stdout):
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
                self._terminate(child)
        finally:
            self._finish(run, error)
    def _finish(self, run, error, *, cancelled=False):
        with self._lock:
            key = run.thread["id"]
            if self._active.get(key) is not run or run.cancelled != cancelled:
                return
            self._active.pop(key)
            text = "".join(run.reply)
            if text:
                run.thread["messages"].append({"role": "assistant", "text": text})
            run.thread.update(running=False, updated_at=stamp())
            self._recent[key] = self._recent.pop(key)
            for old in list(self._recent)[:-128]:
                if old not in self._active:
                    self._recent.pop(old)
            self._aliases = {alias: target for alias, target in self._aliases.items() if target in self._recent}
            if error:
                self._emit(run, "turn.failed", error=error, cancelled=cancelled)
            else:
                self._emit(run, "turn.completed", text=text)
            run.done.set()
    def _terminate(self, child):
        if self._wrapper and self._spawn is sp.Popen and child.poll() is None:
            try:
                sp.run([str(self._system / "taskkill.exe"), "/pid", str(child.pid), "/t", "/f"],
                       stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=2)
            except (OSError, sp.TimeoutExpired):
                pass
        try:
            child.terminate()
            try:
                child.wait(timeout=2)
            except sp.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        except (ProcessLookupError, sp.TimeoutExpired):
            pass
    def _cancel(self, run):
        try:
            self._terminate(run.process)
        finally:
            self._finish(run, "Claude Code turn cancelled", cancelled=True)
    def steer_or_stop(self, thread_id, action, text=""):
        if action == "steer":
            raise AdapterError(400, "unsupported", "Claude Code adapter does not support mid-turn steer")
        if action != "stop":
            raise AdapterError(400, "invalid_action", "Expected stop or steer")
        with self._lock:
            run = self._active.get(self._aliases.get(thread_id, thread_id))
            if run is None or run.cancelled:
                raise AdapterError(404, "not_found", "No running Claude Code turn")
            run.cancelled = True
        self._cancel(run)
        return {"ok": True, "thread_id": run.thread["id"]}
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
