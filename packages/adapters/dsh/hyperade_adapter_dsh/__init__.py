"""One headless DeepSeek Harness process per turn."""

import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Event, Lock, Thread

from hyperade_adapter_base import AdapterError, TurnRequest, normalize_turn_request, strict_json_loads
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli
from hyperade_adapter_base.discovery import launch_executable
from hyperade_adapter_base.probe import probe_version
from hyperade_adapter_base.local import LocalAdapter
from hyperade_adapter_base.media import encode_prompt, media_descriptor, prompt_with_files
from hyperade_adapter_base.models import curated_models
from hyperade_adapter_base.process import bounded_lines, start_process_group, terminate_process, windows_command
from hyperade_drop import is_plain_local

LIMIT = 4 << 20
TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
TEXT_EVENTS = {"text", "delta", "assistant", "final", "completed"}


def _session_id(frame, current):
    for value in (frame.get("sessionId"), frame.get("session_id")):
        if value is None:
            continue
        if not isinstance(value, str) or not TOKEN.fullmatch(value):
            raise AdapterError(502, "protocol_error", "Invalid DSH session ID")
        if current is not None and value != current:
            raise AdapterError(502, "protocol_error", "DSH changed the session ID")
        current = value
    return current


def _discover(cli_path):
    exe = find_cli("dsh", cli_path, windows_suffixes=(".exe", ".cmd", ".ps1"))
    if exe or cli_path is not None:
        return ([exe] if exe else []), None
    if os.name != "nt" or not (local := os.environ.get("LOCALAPPDATA")):
        return [], None
    if not Path(local).is_absolute():
        return [], None
    desktop = Path(local) / "Programs" / "DeepSeek Harness"
    cmd = desktop / "resources/runtime/cli/bin/dsh.cmd"
    if cmd.is_file() and is_plain_local(cmd, file=True):
        return [str(cmd)], None
    exe = desktop / "DeepSeek Harness.exe"
    asar = desktop / "resources/app.asar"
    if exe.is_file() and is_plain_local(exe, file=True) and asar.is_file() and is_plain_local(asar, file=True):
        script = asar / "dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js"
        return [str(exe), "--expose-internals", str(script)], dict(os.environ, ELECTRON_RUN_AS_NODE="1")
    return [], None


class DshAdapter(LocalAdapter):
    id, display_name = "dsh", "DeepSeek Harness"

    def __init__(self, node_id="local", *, cli_path=None, data_dir=None, workspace_roots=None,
                 spawn=None, timeout=10):
        super().__init__(node_id, data_dir, workspace_roots)
        self._explicit_cli = cli_path
        self.argv, self.env = _discover(cli_path)
        self.spawn, self.timeout, self.submit = spawn or subprocess.Popen, timeout, Lock()
        self.profile = os.environ.get("HYPERADE_DSH_PROFILE") or "headless"
        self.patch = os.environ.get("HYPERADE_DSH_PATCH")

    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        with self.submit, self.lock:
            if not self.closed and not self.active:
                value = self._explicit_cli if explicit is UNCHANGED else explicit
                argv, env = _discover(value)
                if before_apply is not None:
                    before_apply()
                self._explicit_cli, self.argv, self.env = value, argv, env
                return True
        return False

    commit_executable = refresh_executable

    def probe(self, timeout=8.0):
        return probe_version(self.id, self.argv if self.health()["online"] else [],
                             timeout, spawn=self.spawn, env=self.env, explicit=self._explicit_cli)

    def health(self):
        return {"adapter_id": self.id, "online": bool(not self.closed and self.argv and os.path.isfile(self.argv[0])),
                "steer_mode": "restart"}

    def list_models(self):
        return curated_models(self.id)

    def _command(self, native):
        if not self.argv or not launch_executable(self.argv[0], self._explicit_cli):
            raise AdapterError(503, "offline", "DSH CLI is unavailable")
        if not TOKEN.fullmatch(self.profile) or (native and not TOKEN.fullmatch(native)):
            raise AdapterError(400, "invalid_request", "Invalid DSH profile or session ID")
        argv = [*self.argv, "--profile", self.profile]
        if self.patch:
            patch = Path(self.patch).absolute()
            try:
                info = patch.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not is_plain_local(patch, file=True):
                    raise OSError("Unsafe patch file")
            except OSError as exc:
                raise AdapterError(400, "invalid_request", "Expected a regular local DSH patch file") from exc
            argv.extend(("--patch", str(patch)))
        argv.append("--json")
        if native:
            argv.extend(("--session-id", native))
        return windows_command(argv)

    def start_turn(self, req):
        req = normalize_turn_request(req)
        with self.submit:
            if req.request_id and (saved := self.ledger.get(req.request_id)) is not None:
                return dict(saved)
            receipt = self._start(req)
            if req.request_id:
                self.ledger.put(req.request_id, receipt)
            return dict(receipt)

    def _start(self, req):
        if req.model not in (None, "default") or req.effort is not None:
            raise AdapterError(400, "unsupported", "DSH model selection is configured by its profile")
        prompt = encode_prompt(prompt_with_files(req.prompt, [media_descriptor(p)["path"] for p in req.attachments]))
        with self.lock:
            tid, row, cwd = self._prepare(req)
            argv = self._command(row["native"])
            try:
                env = self.env if self.env is not None else os.environ
                child_env = env | dict(req.worktree_env) if req.worktree_env else self.env
                proc = start_process_group(self.spawn, argv, cwd=cwd, env=child_env, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as exc:
                raise AdapterError(503, "offline", "Cannot start DSH CLI") from exc
            run, receipt = self._begin(tid, row, req.prompt, proc=proc, worktree_env=req.worktree_env)
        Thread(target=self._write, args=(proc, prompt), daemon=True).start()
        Thread(target=self._read, args=(tid, run, row), daemon=True).start()
        return receipt

    @staticmethod
    def _write(proc, prompt):
        try:
            with proc.stdin as stream:
                stream.write(prompt)
        except (OSError, ValueError):
            pass

    def _read(self, tid, run, row):
        proc, plain, terminal, json_mode = run["proc"], bytearray(), None, False
        saw_terminal = invalid_terminal_text = False
        drained = Event()

        def reap():
            try:
                proc.wait()
            except (OSError, ValueError):
                pass
            if not drained.wait(0.5):
                self._terminate(proc)

        Thread(target=reap, daemon=True).start()
        error = None
        try:
            with proc.stdout as stream:
                for line in bounded_lines(stream, LIMIT):
                    try:
                        frame = strict_json_loads(line)
                    except ValueError:
                        frame = None
                    kind = (frame.get("type") or frame.get("tag")) if isinstance(frame, dict) else None
                    if not isinstance(kind, str):
                        if not json_mode and not line.lstrip().startswith((b"{", b"[")):
                            plain.extend((line + b"\n")[:LIMIT - len(plain)])
                        continue
                    json_mode = True
                    with self.lock:
                        row["native"] = _session_id(frame, row["native"])
                        if kind == "error":
                            error = AdapterError(502, "agent_error", str(frame.get("message") or "DSH turn failed")[:2048])
                        if kind not in TEXT_EVENTS:
                            continue
                        text = frame.get("text", frame.get("delta", frame.get("content", "")))
                        if kind in ("final", "completed"):
                            saw_terminal = True
                            if text is not None and not isinstance(text, str):
                                invalid_terminal_text = True
                            elif text and text.strip():
                                terminal = text
                            if "reason" in frame and (not isinstance(reason := frame["reason"], dict)
                                                      or reason.get("kind") != "completed"):
                                error = AdapterError(502, "agent_error", "DSH did not complete the turn")
                        elif isinstance(text, str):
                            self._delta(tid, run, text)
            if proc.wait(timeout=self.timeout):
                error = error or AdapterError(502, "agent_error", "DSH exited unsuccessfully")
            if error is None:
                answer = (terminal or run["text"].strip()) if json_mode else plain.strip()
                if invalid_terminal_text:
                    error = AdapterError(502, "protocol_error", "Invalid DSH terminal text")
                elif not answer or (json_mode and not saw_terminal):
                    error = AdapterError(502, "protocol_error", "DSH returned no terminal event or answer")
        except AdapterError as exc:
            error = exc
        except (OSError, ValueError, subprocess.TimeoutExpired):
            error = AdapterError(502, "disconnected", "DSH output interrupted")
        finally:
            drained.set()
            self._terminate(proc)
            with self.lock:
                if terminal:
                    if not run["text"] or terminal.startswith(run["text"]):
                        self._delta(tid, run, terminal[len(run["text"]):])
                    run["text"] = terminal[:2 << 20]
                elif not json_mode and plain and not error:
                    self._delta(tid, run, plain.decode("utf-8", "replace").rstrip("\n"))
                self._finish(tid, run, error)

    @staticmethod
    def _terminate(proc):
        try:
            return terminate_process(proc, 1)
        except (OSError, ValueError):
            return False

    def steer_or_stop(self, thread_id, action, text=""):
        if action not in ("stop", "steer") or (action == "steer" and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.submit:
            with self.lock:
                run = self.active.get(thread_id)
                if not run or run["stopping"]:
                    raise AdapterError(404, "not_found", "No active DSH turn")
                run["stopping"] = True
            self._terminate(run["proc"])
            if not run["done"].wait(self.timeout):
                raise AdapterError(504, "timed_out", "DSH process did not stop")
            if action == "stop":
                return {"status": "cancellation_requested"}
            receipt = self._start(TurnRequest(text, thread_id=thread_id, worktree_env=run["worktree_env"]))
            return {"ok": True, "mode": "restart", "thread_id": thread_id, "turn_id": receipt["turn_id"]}

    def answer_approval(self, thread_id, request_id, decision):
        raise AdapterError(400, "unsupported", "DSH headless has no approval reply channel")

    def close(self):
        with self.lock:
            self.closed = True
            self.events.close()
            runs = tuple(self.active.values())
            for run in runs:
                run["stopping"] = True
        for run in runs:
            self._terminate(run["proc"])
            run["done"].wait(self.timeout)
