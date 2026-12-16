"""Pi JSONL RPC adapter. Each live thread owns its native session and process."""

from concurrent.futures import Future, TimeoutError
from copy import deepcopy
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
from threading import Lock, Thread
from uuid import uuid4

from hyperade_adapter_base import AdapterError, normalize_turn_request, strict_json_loads
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli, launch_executable, prepare_cli_change
from hyperade_adapter_base.discovery import require_launch_executable
from hyperade_adapter_base.probe import probe_rpc, wait_probe
from hyperade_adapter_base.local import LocalAdapter, approval_choice
from hyperade_adapter_base.media import prompt_images
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.process import close_process_tree, start_process_group, terminate_process, windows_command
from hyperade_drop import is_plain_local

LIMIT = 4 << 20
LEVELS = ("off", "minimal", "low", "medium", "high")


class _Rpc:
    def __init__(self, argv, cwd, spawn, event, lost, timeout):
        self.proc = start_process_group(spawn, argv, cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.event, self.lost, self.timeout = event, lost, timeout
        self.queue, self.pending, self.lock, self.dead = Queue(), {}, Lock(), False

    def start(self):
        for action in (self._read, self._write):
            Thread(target=action, daemon=True).start()

    def send(self, kind, *, request=False, **fields):
        rid = uuid4().hex if request else fields.pop("id")
        wire = json.dumps(dict(fields, id=rid, type=kind)).encode() + b"\n"
        if len(wire) > LIMIT:
            raise AdapterError(400, "invalid_request", "Pi RPC payload is too large")
        with self.lock:
            if self.dead or self.proc.poll() is not None:
                raise AdapterError(503, "disconnected", "Pi RPC is closed")
            future = Future() if request else None
            if future is not None:
                self.pending[rid] = (kind, future)
            self.queue.put(wire)
            return future

    def call(self, kind, **fields):
        return self.wait(self.send(kind, request=True, **fields))

    def wait(self, future):
        try:
            return wait_probe(future.result, self.timeout)
        except TimeoutError as exc:
            self.close()
            raise AdapterError(504, "timed_out", "Pi RPC request timed out") from exc

    def _read(self):
        try:
            with self.proc.stdout as stream:
                while line := stream.readline(LIMIT + 1):
                    if len(line) > LIMIT or not line.endswith(b"\n"):
                        break
                    msg = strict_json_loads(line)
                    if msg.get("type") != "response":
                        self.event(self, msg)
                        continue
                    with self.lock:
                        pending = self.pending.pop(msg.get("id"), None)
                    if pending:
                        command, future = pending
                        if msg.get("command") == command and msg.get("success") is True:
                            future.set_result(msg.get("data") or {})
                        else:
                            future.set_exception(AdapterError(400, "rpc_error", str(msg.get("error") or command)[:2048]))
        except (OSError, ValueError, TypeError, AttributeError, AdapterError):
            pass
        finally:
            self.close()

    def _write(self):
        try:
            with self.proc.stdin as stream:
                while (line := self.queue.get()) is not None and not self.dead:
                    stream.write(line)
                    stream.flush()
        except (OSError, ValueError):
            self.close()

    def close(self):
        with self.lock:
            if self.dead:
                return
            self.dead = True
            pending, self.pending = self.pending, {}
            self.queue.put(None)
        try:
            if isinstance(self.proc, subprocess.Popen):
                close_process_tree(self.proc, 1)
            else:
                terminate_process(self.proc, 1)
        except OSError:
            pass
        finally:
            error = AdapterError(503, "disconnected", "Pi RPC connection lost")
            for _, future in pending.values():
                future.set_exception(error)
            self.lost(self, error)


def _model_key(model):
    return (model["provider"] + "/" + model["id"]
            if isinstance(model, dict) and all(isinstance(model.get(k), str) and model[k] for k in ("provider", "id")) else None)


class PiRpcAdapter(LocalAdapter):
    id, display_name = "pi-rpc", "Pi RPC"
    capabilities = dict(LocalAdapter.capabilities, approvals=True)

    def __init__(self, node_id="local", *, cli_path=None, data_dir=None, workspace_roots=None,
                 spawn=None, timeout=15):
        super().__init__(node_id, data_dir, workspace_roots)
        self.exe, self._explicit_cli = find_cli("pi", cli_path, windows_suffixes=(".exe", ".cmd", ".bat", ".ps1")), cli_path
        self.spawn, self.timeout, self.submit = spawn or subprocess.Popen, timeout, Lock()
        self.sessions, self.model_cache = {}, None

    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        with self.submit:
            with self.lock:
                if self.closed or self.active:
                    return False
                exe, value = prepare_cli_change("pi", self._explicit_cli, explicit, before_apply,
                                                windows_suffixes=(".exe", ".cmd", ".bat", ".ps1"))
                stale = ()
                if exe != self.exe:
                    stale, self.sessions, self.model_cache = tuple(self.sessions.values()), {}, None
                self.exe, self._explicit_cli = exe, value
            for rpc in stale:
                rpc.close()
            return True

    commit_executable = refresh_executable

    def probe(self, timeout=8.0):
        exe = launch_executable(self.exe, self._explicit_cli) if self.health()["online"] else None
        def connect(path, budget):
            return _Rpc(windows_command([path, "--mode", "rpc"]), None, self.spawn, lambda *_: None, lambda *_: None, budget)
        return probe_rpc(self.id, self.display_name, exe, connect, "get_state", timeout)

    def health(self):
        return {"adapter_id": self.id, "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "steer_mode": "native"}

    def list_models(self):
        with self.lock:
            return deepcopy(self.model_cache) if self.model_cache else curated_models(self.id)

    def _connect(self, tid, row, cwd):
        with self.lock:
            exe = require_launch_executable(self.exe if not self.closed else None, self._explicit_cli, "Pi CLI is unavailable")
            if (rpc := self.sessions.get(tid)) and not rpc.dead:
                return rpc, False
            try:
                rpc = _Rpc(windows_command([exe, "--mode", "rpc"]), cwd, self.spawn, lambda r, m: self._event(tid, r, m),
                           lambda r, e: self._lost(tid, r, e), self.timeout)
            except OSError as exc:
                raise AdapterError(503, "offline", "Cannot start Pi RPC") from exc
            self.sessions[tid] = rpc
            rpc.start()
        try:
            path = row["native"]
            if path is None and row["messages"]:
                raise AdapterError(409, "session_unavailable", "Pi did not report a resumable session")
            if path and (Path(path).suffix != ".jsonl" or not is_plain_local(Path(path), file=True)):
                raise AdapterError(404, "not_found", "Pi session file is unavailable")
            switched = rpc.call("switch_session", sessionPath=path) if path else rpc.call("new_session")
            if switched.get("cancelled"):
                raise AdapterError(409, "cancelled", "Pi refused to change sessions")
            state = rpc.call("get_state")
            models = rpc.call("get_available_models").get("models", [])
            rows = [model_row(key, m.get("name") or key, LEVELS if m.get("reasoning") else (),
                              state.get("thinkingLevel")) for m in models if (key := _model_key(m))]
            with self.lock:
                if rows:
                    self.model_cache = model_catalog(rows, _model_key(state.get("model")))
            return rpc, True
        except Exception:
            rpc.close()
            raise

    def start_turn(self, req):
        req = normalize_turn_request(req)
        provider = model = ""
        if req.model not in (None, "default"):
            provider, _, model = req.model.partition("/")
            if not provider or not model:
                raise AdapterError(400, "invalid_request", "Expected a provider/model Pi ID")
        prompt, images = prompt_images(req.prompt, req.attachments)
        with self.submit:
            with self.lock:
                if req.request_id and (saved := self.ledger.get(req.request_id)) is not None:
                    return dict(saved)
                tid, row, cwd = self._prepare(req)
            rpc, fresh = self._connect(tid, row, cwd)
            try:
                if provider:
                    rpc.call("set_model", provider=provider, modelId=model)
                if req.effort is not None:
                    rpc.call("set_thinking_level", level=req.effort)
                with self.lock:
                    if self.closed:
                        raise AdapterError(503, "offline", "Pi is closed")
                    fields = {"images": images} if images else {}
                    ack = rpc.send("prompt", request=True, message=prompt, **fields)
                    run, receipt = self._begin(tid, row, req.prompt, rpc=rpc, approvals={}, ending=False)
                    if req.request_id:
                        self.ledger.put(req.request_id, receipt)
            except Exception:
                if fresh:
                    rpc.close()
                raise
            Thread(target=self._await_prompt, args=(tid, run, ack, fresh), daemon=True).start()
            return receipt

    def _await_prompt(self, tid, run, ack, fresh):
        try:
            run["rpc"].wait(ack)
        except AdapterError as exc:
            with self.lock:
                if self.active.get(tid) is run:
                    self._cancel(tid, run)
                    self._finish(tid, run, exc)
                    if fresh:
                        run["rpc"].close()

    def _reply(self, rpc, rid, **fields):
        rpc.send("extension_ui_response", id=rid, **fields)

    def get_thread(self, tid):
        with self.lock:
            result = super().get_thread(tid)
            run = self.active.get(tid)
            result["pending_approvals"] = [dict(payload) for _, payload in run["approvals"].values()] if run else []
            return result

    def _cancel(self, tid, run, *, send=True):
        for rid, (peer, _) in run["approvals"].items():
            try:
                if send:
                    self._reply(run["rpc"], peer, confirmed=False)
            except AdapterError:
                send = False
            if not self.closed:
                self.events.publish("thread.updated", {"resolved_approval_id": rid}, thread_id=tid)
        run["approvals"].clear()

    def _event(self, tid, rpc, msg):
        with self.lock:
            run, kind = self.active.get(tid), msg.get("type")
            current = run and run["rpc"] is rpc and not run["ending"]
            if kind == "extension_ui_request" and isinstance(peer := msg.get("id"), str):
                method = msg.get("method")
                if method == "confirm" and current and not run["stopping"] and not self.closed:
                    if not any(existing == peer for existing, _ in run["approvals"].values()):
                        rid = uuid4().hex
                        payload = {
                            "turn_id": run["id"], "request_id": rid,
                            "summary": msg.get("message") or msg.get("title") or "Pi confirmation",
                        }
                        run["approvals"][rid] = peer, payload
                        self.events.publish("turn.approval_required", payload, thread_id=tid)
                elif method in ("confirm", "select", "input", "editor"):
                    self._reply(rpc, peer, cancelled=True)
            elif current and kind == "message_update":
                update = msg.get("assistantMessageEvent") or {}
                if update.get("type") == "text_delta" and isinstance(delta := update.get("delta"), str):
                    self._delta(tid, run, delta)
            elif current and kind == "agent_end":
                run["ending"] = True
                self._cancel(tid, run)
                last = next((m for m in reversed(msg.get("messages") or [])
                             if isinstance(m, dict) and m.get("role") == "assistant"), {})
                error = (AdapterError(502, "agent_error", str(last.get("errorMessage") or "Pi turn failed")[:2048])
                         if last.get("stopReason") == "error" else None)
                run["terminal_error"] = error
                Thread(target=self._settle, args=(tid, run, error), daemon=True).start()

    def _settle(self, tid, run, error):
        try:
            path = run["rpc"].call("get_state").get("sessionFile")
        except AdapterError:
            path = None
        with self.lock:
            if self.active.get(tid) is run:
                if isinstance(path, str) and Path(path).is_absolute():
                    self.rows[tid]["native"] = path
                self._finish(tid, run, error)

    def _lost(self, tid, rpc, error):
        with self.lock:
            if self.sessions.get(tid) is rpc:
                del self.sessions[tid]
            if (run := self.active.get(tid)) and run["rpc"] is rpc:
                self._cancel(tid, run, send=False)
                self._finish(tid, run, run.get("terminal_error") if run["ending"] else error)

    def steer_or_stop(self, thread_id, action, text=""):
        if action not in ("steer", "stop") or (action == "steer" and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.lock:
            run = self.active.get(thread_id)
            if not run or run["ending"] or run["stopping"]:
                raise AdapterError(404, "not_found", "No active Pi prompt")
            rpc = run["rpc"]
            if action == "stop":
                run["stopping"] = True
                self._cancel(thread_id, run)
                rpc.send("clear_queue", request=True)
                ack = rpc.send("abort", request=True)
            else:
                ack = rpc.send("steer", request=True, message=text)
        rpc.wait(ack)
        if action == "stop":
            return {"status": "cancellation_requested"}
        return {"ok": True, "mode": "native", "thread_id": thread_id, "turn_id": run["id"]}

    def answer_approval(self, thread_id, request_id, decision):
        with self.lock:
            run = self.active.get(thread_id)
            if not run or request_id not in run["approvals"]:
                raise AdapterError(404, "not_found", "Unknown Pi confirmation")
            action, _ = approval_choice(decision)
            if action == "select":
                raise AdapterError(400, "invalid_request", "Expected a yes/no decision")
            self._reply(run["rpc"], run["approvals"][request_id][0], confirmed=action == "accept")
            del run["approvals"][request_id]
            self.events.publish("thread.updated", {"resolved_approval_id": request_id}, thread_id=thread_id)
        return {"ok": True}

    def close(self):
        with self.lock:
            self.closed = True
            self.events.close()
            sessions = tuple(self.sessions.values())
        for rpc in sessions:
            rpc.close()
