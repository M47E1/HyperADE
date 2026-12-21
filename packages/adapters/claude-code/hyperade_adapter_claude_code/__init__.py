from copy import deepcopy
from dataclasses import dataclass, field
import io, os, select
import subprocess as sp
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from uuid import uuid4
from hyperade_adapter_base import EXECUTION_POLICIES, AdapterError, EventHub, IdempotencyLedger, TurnRequest, normalize_turn_request
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli, prepare_cli_change, require_launch_executable
from hyperade_adapter_base.probe import probe_auth_status
from hyperade_adapter_base.media import encode_prompt, media_descriptor, prompt_with_files
from hyperade_adapter_base.models import curated_models
from hyperade_adapter_base.room_process import RoomHomes
from hyperade_adapter_base.text_stream import IndexedContent
from hyperade_adapter_base.process import (ProcessTurn, discard_process, launch_turn, stream_prompt, close_process_tree,
                                            claim_stops, terminate_process, windows_command as _windows_command)
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from ._projection import LINE_LIMIT, Projection, Reply, frame, is_quota_error, obj, offset, parts, retry_after_s, stamp, title, usage_metrics, workspace
if os.name == "nt": import ctypes as c, msvcrt

class _Drain(io.RawIOBase):
    """Only the CLI owns the stream lifetime, not descendants inheriting its pipes."""
    def __init__(self, child, pipe, timeout, keep=False):
        self.pipe, self.raw, self.keep, self.tail, self.eof = pipe, getattr(pipe, "raw", pipe), keep, b"", Event()
        self.poll, self.timeout, self.deadline = getattr(child, "poll", lambda: child.returncode), timeout, None
        if os.name == "nt": self.handle = c.c_void_p(msvcrt.get_osfhandle(pipe.fileno()))
        else: self.ready = select.poll(); self.ready.register(pipe, select.POLLIN)
    def readable(self): return True
    def close(self): self.eof.set(); self.pipe.close(); super().close()
    def readinto(self, buf):
        while self.deadline is None or monotonic() < self.deadline:
            if self.deadline is None and self.poll() is not None: self.deadline = monotonic() + self.timeout
            n = None
            if os.name == "nt":  # Python 3.10 cannot set Windows pipes nonblocking.
                count = c.c_ulong()
                if not c.windll.kernel32.PeekNamedPipe(self.handle, None, 0, None, c.byref(count), None): break
                if count.value: n = self.raw.readinto(buf)
                elif self.deadline is None: sleep(.01)
            elif self.ready.poll(0 if self.deadline is not None else 50): n = self.raw.readinto(buf)
            if n is not None:
                if self.keep and n: self.tail = (self.tail + bytes(memoryview(buf)[:n]))[-8192:]
                return n
            if self.deadline is not None: break  # Drained all writes preceding exit.
        self.eof.set(); return 0

@dataclass
class _Turn(ProcessTurn):
    source: IndexedContent = field(default_factory=IndexedContent)
    execution_policy: str = "default"
    worktree_env: tuple = field(default=(), repr=False)
    metrics: dict = field(default_factory=dict)
    stderr: object = None

class ClaudeCodeAdapter:
    id, display_name = "claude-code", "Claude Code"
    policy_support = dict.fromkeys(EXECUTION_POLICIES, "enforced")
    capabilities = {"steer": True, "approvals": False, "media": True, "models": True, "workspaces": True}
    def __init__(self, *, node_id="local", cli_path=None, projects_dir=None, default_cwd=None,
                 spawn=None, permission_mode=None, exit_timeout=5.0):
        self._explicit_cli = cli_path
        self._cli, self._homes = find_cli("claude", cli_path, windows_suffixes=(".exe", ".cmd", ".ps1")), RoomHomes()
        self._default = os.path.abspath(default_cwd or os.getcwd())
        self._disk = Projection(projects_dir if projects_dir is not None else Path.home() / ".claude/projects")
        self._permission, self._spawn, self._exit_timeout = permission_mode, spawn or sp.Popen, exit_timeout
        self._hub, self._ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self._lock, self._submit, self._active, self._aliases = Lock(), Lock(), {}, {}
        self._recent, self._closed, self._created = {}, False, WorkspaceCatalog(workspace)
        self.register_workspace, self.unregister_workspace = self._created.register, self._created.unregister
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
                    adapter_id=self.id, cli_path=self._cli, steer_mode="restart", policy_support=self.policy_support.copy())
    def list_models(self): return curated_models(self.id)
    def _merged(self, disk):
        return disk | {key: row for key, row in self._recent.items()
                       if row["running"] or key not in disk or row["updated_at"] >= disk[key]["updated_at"]}
    def _workspaces(self, rows):
        found = {item["id"]: item for path in [self._default, *(r["cwd"] for r in rows.values())]
                 if (item := workspace(path)) is not None}
        return found | {item["id"]: item for item in self._created.list()}
    def configured_workspaces(self): return self._workspaces({}).values()
    def list_workspaces(self):
        disk = self._disk.read()
        with self._lock: return list(self._workspaces(self._merged(disk)).values())
    @staticmethod
    def _view(row): return {k: v for k, v in row.items() if k not in ("cwd", "messages")} | {"workspace_id": (workspace(row["cwd"]) or {}).get("id")}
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
            if row is None: raise AdapterError(404, "not_found", "Claude Code session not found")
            view = dict(self._view(row), messages=deepcopy(row["messages"]))
            if (run := self._active.get(row["id"])) and (run.reply or run.blocks):
                view["messages"].append(run.blocks.message("".join(run.reply), model=run.model, effort=run.effort, **run.metrics))
            return view
    def _command(self, key, resume, req):
        exe = require_launch_executable(self._cli if not self._closed else None, self._explicit_cli,
                                        "Claude Code CLI is unavailable", code="unavailable")
        argv = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        permission = {"default": self._permission, "read_only": "plan", "workspace_auto": "acceptEdits",
                      "full_access": "bypassPermissions"}[req.execution_policy]
        for flag, value in (("--resume" if resume else "--session-id", key), ("--model", req.model), ("--effort", req.effort),
                            ("--permission-mode", permission)):
            if value is not None:
                if not isinstance(value, str) or not value.strip() or value.startswith("-") or any(ord(c) < 32 for c in value):
                    raise AdapterError(400, "invalid_request", f"Invalid value for {flag}")
                argv.extend((flag, value))
        return argv
    def start_turn(self, req: TurnRequest):
        req = normalize_turn_request(req)
        if len(req.attachments) > 8: raise AdapterError(400, "invalid_request", "Too many attachments")
        prompt = prompt_with_files(req.prompt, [media_descriptor(part)["path"] for part in req.attachments])
        disk = self._disk.read(self._aliases.get(req.thread_id, req.thread_id))
        with self._submit: return self._start(req, disk, prompt)
    def _start(self, req, disk, prompt, continued=None):
        with self._lock:
            if req.request_id and (cached := self._ledger.get(req.request_id)) is not None: return dict(cached)
            resume = self._aliases.get(req.thread_id, req.thread_id)
            key = resume if resume is not None else str(uuid4())
            if key in self._active: raise AdapterError(409, "conflict", "A turn is already running on this session")
            rows = self._merged(disk)
            previous = rows.get(key, {})
            cwd, history = previous.get("cwd") or self._default, previous.get("messages", [])
            if req.workspace_id is not None:
                try: cwd = self._workspaces(rows)[req.workspace_id]["path"]
                except KeyError as exc: raise AdapterError(404, "not_found", "Claude Code workspace not found") from exc
            room = self._homes.prepare(req.room_mcp, cwd, resume) if req.room_mcp else None
            text = room.guard.final_text(req.prompt) if room else req.prompt
            row = {"id": key, "title": previous.get("title") or title(text), "cwd": cwd,
                   "running": True, "updated_at": stamp(), "truncated": previous.get("truncated", False) or len(history) > 127,
                   "messages": history[-127:] + [{"role": "user", "text": text}]}
        child = None
        try:
            prompt = encode_prompt(room.guard.final_text(prompt) if room else prompt)
            child = launch_turn(self._spawn, self._command(key, resume, req), cwd, room, extra_env=req.worktree_env)
            drains = {}
            for name in ("stdout", "stderr"):
                if isinstance(pipe := getattr(child, name, None), (io.BufferedReader, io.FileIO)):
                    drains[name] = _Drain(child, pipe, self._exit_timeout, name == "stderr")
                    setattr(child, name, io.BufferedReader(drains[name]))
            with self._lock:
                if self._closed: raise AdapterError(503, "unavailable", "Claude Code CLI is unavailable")
                if key in self._active or key in self._aliases: raise AdapterError(409, "conflict", "A turn is already running on this session")
                blocks = Reply(self._hub, key, continued.blocks.turn_id if continued else uuid4().hex)
                run = _Turn(child, row, continued.initial if continued else key,
                            continued.request_id if continued else req.request_id, req.model, req.effort, blocks, room,
                            execution_policy=req.execution_policy, worktree_env=req.worktree_env, stderr=drains.get("stderr"))
                Thread(target=self._read, args=(run, prompt), daemon=True).start()
                self._active[key], self._recent[key] = run, row
                reply = {"accepted": True, "status": "running", "thread_id": key,
                         "turn_id": blocks.turn_id, "request_id": run.request_id}
                if req.request_id: self._ledger.put(req.request_id, reply)
                if not continued: self._emit(run, "turn.started")
                return dict(reply)
        except BaseException as exc:
            try: discard_process(child)
            finally: self._homes.release(room)
            if isinstance(exc, (OSError, ValueError, RuntimeError)): raise AdapterError(503, "unavailable", "Could not start Claude Code CLI") from None
            raise
    def _emit(self, run, kind, **payload):
        self._hub.publish(kind, {"request_id": run.request_id, "initial_thread_id": run.initial,
                                 "turn_id": run.blocks.turn_id, **payload}, thread_id=run.thread["id"])
    def _identify(self, run, key):
        old = run.thread["id"]
        if not isinstance(key, str) or not key.strip() or key == old: return
        if key in self._active or key in self._aliases: raise ValueError("Conflicting CLI session id")
        self._aliases = {alias: key if target == old else target for alias, target in self._aliases.items()}
        self._aliases[old] = key
        self._active[key], self._recent[key] = self._active.pop(old), self._recent.pop(old)
        run.thread["id"] = run.blocks.thread_id = key
        self._emit(run, "thread.updated")
    def _content(self, run, updates, *, final=False):
        for name, piece in run.source.project(updates, run.room and run.room.guard, final=final):
            if name == "tool": run.blocks.tool_part(*piece)
            else: run.blocks.text(piece, name)
            if name == "text" and piece:
                run.reply.append(piece); run.thread["updated_at"] = stamp(); self._emit(run, "turn.delta", text=piece)
    def _metrics(self, run, row):
        if (m := usage_metrics(row)) and any(run.metrics.get(k) != v for k, v in m.items()):
            run.metrics.update(m); self._emit(run, "turn.metrics", **m)
    def _frame(self, run, row):
        kind, source = row.get("type"), run.source
        if kind == "result" or kind == "system" and row.get("subtype") == "init":
            meta = {key: row.get(key) for key in ("session_id", "model")}
            if run.room: meta, _ = run.room.guard.message(meta)
            self._identify(run, meta["session_id"])
            if run.model is None and isinstance(meta["model"], str): run.model = meta["model"]
            if isinstance(meta["session_id"], str) and meta["session_id"]: run.ready.set()
            if kind == "result":
                self._metrics(run, row)
                if not row.get("is_error"): self._content(run, source.result(row.get("result")))
            return
        self._metrics(run, row)
        event, message = obj(row.get("event")), obj(row.get("message"))
        if kind == "stream_event":
            subtype, index = event.get("type"), event.get("index")
            if (subtype == "message_start" and isinstance(msg := event.get("message"), dict)
                    and ("id" not in msg or isinstance(msg["id"], str) and msg["id"])):
                self._content(run, source.begin(msg.get("id")))
            if subtype not in ("content_block_start", "content_block_delta") or type(index) is not int or index < 0: return
            block = obj(event.get("content_block" if subtype == "content_block_start" else "delta"))
            if block.get("type") not in ("text", "text_delta", "thinking", "thinking_delta", "tool_use", "tool_result"): return
            field = block["type"].removesuffix("_delta")
            if subtype == "content_block_start" and field in ("text", "thinking"): block.setdefault(field, "")
            if field in ("text", "thinking") and not isinstance(block.get(field), str): return
            self._content(run, source.select(index))
            content = [block]
        else:
            if kind == "assistant":
                mid = message.get("id")
                if source.stale(mid) or mid is not None and not isinstance(mid, str): return
                if (row.get("parent_tool_use_id") or (source.index is None and not mid)
                        or source.message_id and mid not in (None, source.message_id)):
                    self._content(run, source.begin(mid))
                elif mid: source.message_id = mid
            content = parts(message.get("content")) if kind in ("assistant", "user") else [row]
        for index, part in enumerate(content, (source.index or 0) if len(content) == 1 else 0):
            name = part.get("type")
            if name not in ("text", "text_delta", "thinking", "thinking_delta"):
                if name in ("tool_use", "tool_result"):
                    safe = run.room.guard.message(part)[0] if run.room else part
                    self._content(run, source.event("tool", index, (safe, row)))
                continue
            name = name.removesuffix("_delta")
            if kind == "assistant": index = part.get("index", index)
            if kind != "user" and type(index) is int and index >= 0 and isinstance(text := part.get(name), str):
                self._content(run, source.part(name, index, text, snapshot=kind == "assistant"))
    def _read(self, run, prompt):
        child, error, error_code, retry = run.process, None, None, None
        def receive(raw):
            nonlocal error, error_code, retry
            row = frame(raw)
            with self._lock:
                if not run.cancelled: self._frame(run, row)
            if row.get("type") == "result" and row.get("is_error") or row.get("type") == "error":
                error = "Claude Code reported a turn error"
                if is_quota_error(row): error_code, retry = "rate_limited", retry if retry is not None else retry_after_s(row)
        try:
            code, failed = stream_prompt(child, prompt, LINE_LIMIT, receive, exit_timeout=self._exit_timeout)
            error = error or (f"Claude Code exited with status {code}" if code else None)
            if failed: error = error or "Could not send prompt to Claude Code"
            if error and run.stderr is not None:
                run.stderr.eof.wait(0.2); err_txt = run.stderr.tail.decode("utf-8", "replace")
                if not error_code and is_quota_error(stderr=err_txt): error_code = "rate_limited"
                if error_code == "rate_limited" and retry is None: retry = retry_after_s(stderr=err_txt)
        except (AdapterError, OSError, ValueError, RuntimeError, sp.TimeoutExpired):
            error = "Claude Code stream interrupted"
            if not run.cancelled: terminate_process(child, 2)
        finally:
            try: close_process_tree(child, 2)
            finally: self._finish(run, error, error_code=error_code, retry=retry)
    def _finish(self, run, error, *, cancelled=False, continuing=False, error_code=None, retry=None):
        with self._lock:
            key = run.thread["id"]
            if self._active.get(key) is not run or run.cancelled != cancelled: return
            self._active.pop(key)
            self._content(run, run.source.boundary(), final=True)
            if run.room: self._homes.release(run.room, key)
            run.blocks.finish()
            text = "".join(run.reply)
            if run.room: text = run.room.guard.final_text(text)
            if text or run.blocks:
                run.thread["messages"].append(run.blocks.message(text, model=run.model, effort=run.effort, **run.metrics))
            run.thread.update(running=False, updated_at=stamp())
            self._recent[key] = self._recent.pop(key)
            for old in list(self._recent)[:-128]:
                if old not in self._active: self._recent.pop(old)
            self._aliases = {alias: target for alias, target in self._aliases.items() if target in self._recent}
            if error: self._emit(run, "turn.failed", error=error, cancelled=cancelled, **({"code": error_code, **({"retry_after_s": retry, "retry_at": round(time() + retry, 3)} if error_code == "rate_limited" and retry is not None else {})} if error_code and not cancelled else {}))
            elif not continuing: self._emit(run, "turn.completed", text=text, status="cancelled" if cancelled else "completed")
            run.done.set(); run.ready.set(); self._close_if_idle()
    def _cancel(self, run, *, restart=False, grace=2):
        stopped = False
        try: stopped = terminate_process(run.process, grace)
        finally:
            error = None if restart and stopped else "Claude Code turn cancelled" if stopped else "Could not stop Claude Code turn"
            self._finish(run, error, cancelled=True, continuing=run.room and restart and stopped)
        return stopped
    def steer_or_stop(self, thread_id, action, text=""):
        restart = action == "steer"
        if action not in ("stop", "steer") or (restart and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_action", "Expected stop or steer with text")
        if restart: encode_prompt(text)
        with self._submit:
            with self._lock:
                run = self._active.get(self._aliases.get(thread_id, thread_id))
                if run is None or run.cancelled: raise AdapterError(404, "not_found", "No running Claude Code turn")
            if restart and not run.ready.wait(5): raise AdapterError(409, "session_not_ready", "Claude Code has not initialized this session")
            with self._lock:
                if run.cancelled or self._active.get(run.thread["id"]) is not run: raise AdapterError(404, "not_found", "No running Claude Code turn")
                run.cancelled = True
            if not self._cancel(run, restart=restart): raise AdapterError(504, "timed_out", "Could not stop Claude Code turn")
            if not restart: return {"ok": True, "thread_id": run.thread["id"]}
            req = TurnRequest(text, thread_id=run.thread["id"], model=run.model, effort=run.effort,
                              execution_policy=run.execution_policy, worktree_env=run.worktree_env,
                              room_mcp=run.room.launch if run.room else None)
            try: result = self._start(req, self._disk.read(req.thread_id), text, run if run.room else None)
            except Exception:
                with self._lock:
                    if run.room and not self._closed: self._emit(run, "turn.failed", error="Claude Code restart failed")
                raise
            mode = {} if run.room else {"mode": "restart"}
            if not run.room and run.execution_policy != "default":
                mode.update(execution_policy=run.execution_policy, policy_enforcement=self.policy_support[run.execution_policy])
            return {"ok": True, "thread_id": thread_id, "turn_id": result["turn_id"], **mode}
    def answer_approval(self, *args, **kwargs): raise AdapterError(400, "unsupported", "Claude Code adapter does not support interactive approvals")
    def stream_events(self, *, since_seq=0): return self._hub.stream(since_seq=since_seq)
    def _close_if_idle(self):
        # The last stop owner finishes publishing before closing the event hub.
        if self._closed and not self._active: self._homes.close(); self._hub.close()
    def close(self): self.close_until(None)
    def close_until(self, deadline):
        with self._lock:
            if self._closed: return
            self._closed, stopping = True, claim_stops(self._active.values())
            self._close_if_idle()
        for run in stopping: self._cancel(run, grace=2 if deadline is None else max(0.0, min(2, deadline - monotonic())))
