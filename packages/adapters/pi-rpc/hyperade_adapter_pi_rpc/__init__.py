"""Pi JSONL RPC adapter. Each live thread owns its native session and process."""

from concurrent.futures import Future, TimeoutError
from copy import deepcopy
import json, math, os, subprocess, time
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from uuid import uuid4

from hyperade_adapter_base import AdapterError, normalize_turn_request, strict_json_loads
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli, launch_executable, prepare_cli_change, require_launch_executable
from hyperade_adapter_base.probe import probe_rpc, wait_probe
from hyperade_adapter_base.local import LocalAdapter, approval_choice
from hyperade_adapter_base.media import prompt_images
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.process import close_process_tree, start_process_group, terminate_process, windows_command
from hyperade_drop import is_plain_local

LIMIT, LEVELS, _UI_RESPONSE = 4 << 20, ("off", "minimal", "low", "medium", "high"), "extension_ui_response"
DEFAULT_MAX_IDLE_SESSIONS, DEFAULT_IDLE_TTL_SECONDS = 4, 300.0

class _Rpc:
    def __init__(self, argv, cwd, spawn, event, lost, timeout, worktree_env=()):
        env = os.environ | dict(worktree_env) if worktree_env else None
        self.proc = start_process_group(spawn, argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.event, self.lost, self.timeout = event, lost, timeout
        self.queue, self.pending, self.lock, self.dead = Queue(), {}, Lock(), False
        self.last_used, self.session_path, self.worktree_env = time.monotonic(), None, worktree_env

    def start(self):
        for action in (self._read, self._write): Thread(target=action, daemon=True).start()

    def send(self, kind, *, request=False, **fields):
        rid = uuid4().hex if request else fields.pop("id")
        wire = json.dumps(dict(fields, id=rid, type=kind)).encode() + b"\n"
        if len(wire) > LIMIT: raise AdapterError(400, "invalid_request", "Pi RPC payload is too large")
        with self.lock:
            if self.dead or self.proc.poll() is not None: raise AdapterError(503, "disconnected", "Pi RPC is closed")
            future = Future() if request else None
            if request: self.pending[rid] = kind, future
            self.queue.put(wire)
            return future

    def call(self, kind, **fields):
        return self.wait(self.send(kind, request=True, **fields))

    def wait(self, future):
        try: return wait_probe(future.result, self.timeout)
        except TimeoutError as exc:
            self.close()
            raise AdapterError(504, "timed_out", "Pi RPC request timed out") from exc

    def _read(self):
        try:
            with self.proc.stdout as stream:
                while line := stream.readline(LIMIT + 1):
                    if len(line) > LIMIT or not line.endswith(b"\n"): break
                    msg = strict_json_loads(line)
                    if msg.get("type") != "response":
                        self.event(self, msg)
                        continue
                    with self.lock: pending = self.pending.pop(msg.get("id"), None)
                    if pending:
                        command, future = pending
                        if msg.get("command") == command and msg.get("success") is True:
                            future.set_result(msg.get("data") or {})
                        else:
                            future.set_exception(AdapterError(400, "rpc_error", str(msg.get("error") or command)[:2048]))
        except (OSError, ValueError, TypeError, AttributeError, AdapterError): pass
        finally: self.close()

    def _write(self):
        try:
            with self.proc.stdin as stream:
                while (line := self.queue.get()) is not None and not self.dead:
                    stream.write(line)
                    stream.flush()
        except (OSError, ValueError): self.close()

    def close(self):
        with self.lock:
            if self.dead: return
            self.dead, pending, self.pending = True, self.pending, {}
            self.queue.put(None)
        error = AdapterError(503, "disconnected", "Pi RPC connection lost")
        try:
            for _, future in pending.values(): future.set_exception(error)
            self.lost(self, error)
        finally:
            stop = close_process_tree if isinstance(self.proc, subprocess.Popen) else terminate_process
            try: stop(self.proc, 1)
            except OSError: pass

def _resumable(path): return path and Path(path).suffix == ".jsonl" and is_plain_local(Path(path), file=True)
def _same_path(a, b): return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))

def _model_key(model):
    return (model["provider"] + "/" + model["id"]
            if isinstance(model, dict) and all(isinstance(model.get(k), str) and model[k] for k in ("provider", "id")) else None)

class PiRpcAdapter(LocalAdapter):
    id, display_name, capabilities = "pi-rpc", "Pi RPC", dict(LocalAdapter.capabilities, approvals=True)

    def __init__(self, node_id="local", *, cli_path=None, data_dir=None, workspace_roots=None, spawn=None, timeout=15,
                 max_idle_sessions=DEFAULT_MAX_IDLE_SESSIONS, idle_ttl_seconds=DEFAULT_IDLE_TTL_SECONDS):
        if type(max_idle_sessions) is not int or max_idle_sessions < 0:
            raise ValueError("max_idle_sessions must be a non-negative integer")
        if idle_ttl_seconds is not None and (type(idle_ttl_seconds) not in (int, float)
                or not math.isfinite(idle_ttl_seconds) or idle_ttl_seconds < 0):
            raise ValueError("idle_ttl_seconds must be finite and non-negative or None")
        super().__init__(node_id, data_dir, workspace_roots)
        self.exe, self._explicit_cli = find_cli("pi", cli_path, windows_suffixes=(".exe", ".cmd", ".bat", ".ps1")), cli_path
        self.spawn, self.timeout, self.submit = spawn or subprocess.Popen, timeout, Lock()
        self.sessions, self.model_cache, self._pinned = {}, None, None
        self.max_idle_sessions, self.idle_ttl_seconds = max_idle_sessions, idle_ttl_seconds

    def _touch(self, tid, rpc):
        self.sessions.pop(tid, None)
        self.sessions[tid], rpc.last_used = rpc, time.monotonic()
        return rpc

    def _sweep(self, keep=None, worktree_env=()):
        now, ttl, active = time.monotonic(), self.idle_ttl_seconds, {run["rpc"] for run in self.active.values()}
        idle, expired, candidates = 0, [], []
        for tid, rpc in self.sessions.items():
            if tid == self._pinned or tid in self.active or rpc in active: continue
            with rpc.lock:
                if rpc.dead or rpc.pending: continue
            eligible = tid not in self.rows and _resumable(rpc.session_path)
            changed = tid == keep and rpc.worktree_env != worktree_env
            if eligible and (changed or ttl is not None and now - rpc.last_used >= ttl): expired.append(tid)
            elif tid != keep:
                idle += 1
                if eligible: candidates.append(tid)
        candidates.sort(key=lambda tid: self.sessions[tid].last_used)  # Dict order breaks ties on coarse clocks.
        excess = max(0, idle - self.max_idle_sessions)
        return [self.sessions.pop(tid) for tid in expired + candidates[:excess]]

    def _mark_idle(self, tid, rpc, *, confirmed=False, path=None):
        if self.sessions.get(tid) is rpc and not rpc.dead:
            if confirmed: rpc.session_path = path if tid not in self.rows and _resumable(path) else None
            self._touch(tid, rpc)
        return self._sweep()

    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        with self.submit:
            with self.lock:
                if self.closed or self.active: return False
                exe, value = prepare_cli_change("pi", self._explicit_cli, explicit, before_apply,
                                                windows_suffixes=(".exe", ".cmd", ".bat", ".ps1"))
                stale = ()
                if exe != self.exe:
                    stale, self.sessions, self.model_cache = tuple(self.sessions.values()), {}, None
                self.exe, self._explicit_cli = exe, value
            for rpc in stale: rpc.close()
            return True
    commit_executable = refresh_executable

    def probe(self, timeout=8.0):
        exe = launch_executable(self.exe, self._explicit_cli) if self.health()["online"] else None
        def connect(path, budget):
            return _Rpc(windows_command([path, "--mode", "rpc"]), None, self.spawn, lambda *_: None, lambda *_: None, budget)
        return probe_rpc(self.id, self.display_name, exe, connect, "get_state", timeout)

    def health(self):
        return dict(adapter_id=self.id, online=bool(not self.closed and self.exe and os.path.isfile(self.exe)), steer_mode="native")

    def list_models(self):
        with self.lock: return deepcopy(self.model_cache) if self.model_cache else curated_models(self.id)

    def _connect(self, tid, row, cwd, worktree_env):
        with self.lock:
            exe = require_launch_executable(self.exe if not self.closed else None, self._explicit_cli, "Pi CLI is unavailable")
            if (rpc := self.sessions.get(tid)) and not rpc.dead:
                if rpc.worktree_env != worktree_env:
                    raise AdapterError(409, "session_unavailable", "Cannot move Pi session to a new environment")
                return self._touch(tid, rpc), False
            try:
                rpc = _Rpc(windows_command([exe, "--mode", "rpc"]), cwd, self.spawn, lambda r, m: self._event(tid, r, m),
                           lambda r, e: self._lost(tid, r, e), self.timeout, worktree_env)
            except OSError as exc: raise AdapterError(503, "offline", "Cannot start Pi RPC") from exc
            self._touch(tid, rpc)
            rpc.start()
        try:
            path = row["native"]
            if path is None and row["messages"]:
                raise AdapterError(409, "session_unavailable", "Pi did not report a resumable session")
            if path and not _resumable(path): raise AdapterError(404, "not_found", "Pi session file is unavailable")
            switched = rpc.call("switch_session", sessionPath=path) if path else rpc.call("new_session")
            if switched.get("cancelled"): raise AdapterError(409, "cancelled", "Pi refused to change sessions")
            state, models = rpc.call("get_state"), rpc.call("get_available_models").get("models", [])
            if not isinstance(state, dict): raise AdapterError(502, "rpc_error", "Invalid Pi state")
            if path and (not isinstance(actual := state.get("sessionFile"), str) or not Path(actual).is_absolute() or not _resumable(actual) or not _same_path(actual, path)):
                raise AdapterError(409, "session_mismatch", "Pi switched to a different session")
            rows = [model_row(key, m.get("name") or key, LEVELS if m.get("reasoning") else (),
                              state.get("thinkingLevel")) for m in models if (key := _model_key(m))]
            with self.lock:
                rpc.session_path = path
                if rows: self.model_cache = model_catalog(rows, _model_key(state.get("model")))
            return rpc, True
        except Exception:
            rpc.close()
            raise

    def start_turn(self, req):
        req = normalize_turn_request(req)
        provider = model = ""
        if req.model not in (None, "default"):
            provider, _, model = req.model.partition("/")
            if not provider or not model: raise AdapterError(400, "invalid_request", "Expected a provider/model Pi ID")
        prompt, images = prompt_images(req.prompt, req.attachments)
        with self.submit:
            with self.lock:
                if req.request_id and (saved := self.ledger.get(req.request_id)) is not None: return dict(saved)
                tid, row, cwd = self._prepare(req)
                stale, self._pinned, fresh = self._sweep(tid, req.worktree_env), tid, False
            try:
                for old in stale: old.close()
                rpc, fresh = self._connect(tid, row, cwd, req.worktree_env)
                if provider: rpc.call("set_model", provider=provider, modelId=model)
                if req.effort is not None: rpc.call("set_thinking_level", level=req.effort)
                with self.lock:
                    if self.closed: raise AdapterError(503, "offline", "Pi is closed")
                    fields = {"images": images} if images else {}
                    ack = rpc.send("prompt", request=True, message=prompt, **fields)
                    run, receipt = self._begin(tid, row, req.prompt, rpc=rpc, approvals={})
                    self._pinned = None
                    if req.request_id: self.ledger.put(req.request_id, receipt)
            except Exception:
                if fresh: rpc.close()
                raise
            finally:
                if self._pinned == tid:
                    with self.lock:
                        self._pinned = None
                        stale = self._sweep()
                    for old in stale: old.close()
            Thread(target=self._await_prompt, args=(tid, run, ack, fresh), daemon=True).start()
            return receipt

    def _await_prompt(self, tid, run, ack, fresh):
        try: run["rpc"].wait(ack)
        except AdapterError as exc:
            with self.lock:
                if self.active.get(tid) is not run: return
                self._cancel(tid, run)
                self._finish(tid, run, run.get("terminal_error", exc))
                if fresh:
                    if self.sessions.get(tid) is run["rpc"]: del self.sessions[tid]
                    stale = [run["rpc"], *self._sweep()]
                else: stale = self._mark_idle(tid, run["rpc"])
            for old in stale: old.close()

    def get_thread(self, tid):
        with self.lock:
            result, run = super().get_thread(tid), self.active.get(tid)
            result["pending_approvals"] = [dict(payload) for _, payload in run["approvals"].values()] if run else []
            return result

    def _cancel(self, tid, run, *, send=True):
        for rid, (peer, _) in run["approvals"].items():
            if send:
                try: run["rpc"].send(_UI_RESPONSE, id=peer, confirmed=False)
                except AdapterError: send = False
            if not self.closed: self.events.publish("thread.updated", {"resolved_approval_id": rid}, thread_id=tid)
        run["approvals"].clear()

    def _event(self, tid, rpc, msg):
        with self.lock:
            run, kind = self.active.get(tid), msg.get("type")
            current = run and run["rpc"] is rpc and "terminal_error" not in run
            if kind == "extension_ui_request" and isinstance(peer := msg.get("id"), str):
                method = msg.get("method")
                if method == "confirm" and current and not run["stopping"] and not self.closed:
                    if not any(existing == peer for existing, _ in run["approvals"].values()):
                        rid = uuid4().hex
                        payload = dict(turn_id=run["id"], request_id=rid,
                                       summary=msg.get("message") or msg.get("title") or "Pi confirmation")
                        run["approvals"][rid] = peer, payload
                        self.events.publish("turn.approval_required", payload, thread_id=tid)
                elif method in ("confirm", "select", "input", "editor"):
                    rpc.send(_UI_RESPONSE, id=peer, cancelled=True)
            elif current and kind == "message_update":
                update = msg.get("assistantMessageEvent") or {}
                if update.get("type") == "text_delta" and isinstance(delta := update.get("delta"), str):
                    self._delta(tid, run, delta)
            elif current and kind == "agent_end":
                last = next((m for m in reversed(msg.get("messages") or [])
                             if isinstance(m, dict) and m.get("role") == "assistant"), {})
                run["terminal_error"] = (AdapterError(502, "agent_error", str(last.get("errorMessage") or "Pi turn failed")[:2048])
                                         if last.get("stopReason") == "error" else None)
                self._cancel(tid, run)
                Thread(target=self._settle, args=(tid, run), daemon=True).start()

    def _settle(self, tid, run):
        # agent_end is authoritative. A broken optional snapshot must not strand the turn.
        try: path = run["rpc"].call("get_state").get("sessionFile")
        except Exception: path = None
        with self.lock:
            if self.active.get(tid) is not run: return
            saved = path if isinstance(path, str) and "\0" not in path and Path(path).is_absolute() else None
            if saved: self.rows[tid]["native"] = saved
            self._finish(tid, run, run["terminal_error"])
            stale = self._mark_idle(tid, run["rpc"], confirmed=True, path=saved)
        for old in stale: old.close()

    def _lost(self, tid, rpc, error):
        with self.lock:
            if self.sessions.get(tid) is rpc: del self.sessions[tid]
            if (run := self.active.get(tid)) and run["rpc"] is rpc:
                self._cancel(tid, run, send=False)
                self._finish(tid, run, run.get("terminal_error", error))

    def steer_or_stop(self, thread_id, action, text=""):
        if action not in ("steer", "stop") or (action == "steer" and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.lock:
            run = self.active.get(thread_id)
            if not run or "terminal_error" in run or run["stopping"]:
                raise AdapterError(404, "not_found", "No active Pi prompt")
            rpc = run["rpc"]
            if action == "stop":
                run["stopping"] = True
                self._cancel(thread_id, run)
                rpc.send("clear_queue", request=True)
                ack = rpc.send("abort", request=True)
            else: ack = rpc.send("steer", request=True, message=text)
        rpc.wait(ack)
        if action == "stop": return {"status": "cancellation_requested"}
        return {"ok": True, "mode": "native", "thread_id": thread_id, "turn_id": run["id"]}

    def answer_approval(self, thread_id, request_id, decision):
        with self.lock:
            run = self.active.get(thread_id)
            if not run or request_id not in run["approvals"]: raise AdapterError(404, "not_found", "Unknown Pi confirmation")
            action, _ = approval_choice(decision)
            if action == "select": raise AdapterError(400, "invalid_request", "Expected a yes/no decision")
            run["rpc"].send(_UI_RESPONSE, id=run["approvals"][request_id][0], confirmed=action == "accept")
            del run["approvals"][request_id]
            self.events.publish("thread.updated", {"resolved_approval_id": request_id}, thread_id=thread_id)
        return {"ok": True}

    def close(self):
        with self.lock:
            self.closed = True
            self.events.close()
            sessions = tuple(self.sessions.values())
        for rpc in sessions: rpc.close()
