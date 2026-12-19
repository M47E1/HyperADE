"""Unit and integration tests for B2-11 Quick Tunnel, ingress isolation, and opt-in exec."""

import base64
import ctypes
import http.client
import io
import ipaddress
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.process import start_process_group, terminate_process
from hyperade_ephemeral_worker import worker as w
from hyperade_ephemeral_worker import worker_sha256, worker_source_bytes
from hyperade_hub_gateway import cloudflare_tunnel as cf
from hyperade_hub_gateway.cloudflare_tunnel import QuickTunnel, parse_quick_tunnel_url
from hyperade_hub_gateway.ephemeral import INVITE, QUICK_TUNNEL, REVERSE_ROUTES, WORKER, _runpod_snippet
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway import server as hub_server
from hyperade_hub_gateway.server import GatewayServer
from hyperade_protocol.listeners import start_listener, stop_listener

from test_hub_gateway import TOKEN, running

QT_HOST = "sub123.trycloudflare.com"
QT_URL = f"https://{QT_HOST}"
NAMED_HOST = "mobile.example.test"
PROBE = {"gpu_name": "Fixture GPU", "vram_used_mb": 1024, "vram_total_mb": 8192}
FAKE_SCAN = {"found": True, "path_hint": "/fake/cloudflared", "version": "2026.1.0", "install_cmd": "install"}

_FAKE_CLOUDFLARED = """\
import json, os, pathlib, sys, time
dump = os.environ.get("QT_DUMP_ENV")
if dump:
    pathlib.Path(dump).write_text(json.dumps(sorted(os.environ.keys())), encoding="utf-8")
pid_file = os.environ.get("QT_PID_FILE")
if pid_file:
    pathlib.Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
mode = os.environ.get("QT_MODE", "ready")
url = os.environ.get("QT_URL", "https://sub123.trycloudflare.com")
err = sys.stderr.buffer
if mode == "ready":
    err.write(f"2026-12-19 |  {url}  |\\n".encode("ascii"))
    err.flush()
elif mode == "drain":
    err.write(f"INF |  {url}  |\\n".encode("ascii"))
    err.flush()
    chunk = (b"x" * 4095) + b"\\n"
    for _ in range(64):
        err.write(chunk)
    err.flush()
    drained = os.environ.get("QT_DRAINED_FILE")
    if drained:
        pathlib.Path(drained).write_text("ok", encoding="utf-8")
elif mode == "noise":
    for i in range(250):
        err.write(f"noise line {i}\\n".encode("ascii"))
    err.flush()
elif mode == "oversized_noise":
    big = (b"x" * 5000) + b"\\n"
    for _ in range(200):
        err.write(big)
    err.write(f"{url}\\n".encode("ascii"))
    err.flush()
elif mode == "oversized_ok":
    big = (b"x" * 5000) + b"\\n"
    for _ in range(199):
        err.write(big)
    err.write(f"{url}\\n".encode("ascii"))
    err.flush()
elif mode == "silent":
    err.write(b"starting without url\\n")
    err.flush()
exit_file = os.environ.get("QT_EXIT_FILE")
deadline = time.monotonic() + 20.0
while time.monotonic() < deadline:
    if exit_file and os.path.exists(exit_file):
        sys.exit(2)
    time.sleep(0.02)
"""


class _Clock:
    def __init__(self, start=1770000000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _LoopbackWorker(w.Worker):
    def __init__(self, *args, host_header=QT_HOST, **kwargs):
        super().__init__(*args, **kwargs)
        self._host_header = host_header

    def _http(self, method, path, raw, headers, **opts):
        return super()._http(method, path, raw, dict(headers, Host=self._host_header), **opts)


def _wait_for(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _port_open(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.15)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _quick_threads():
    return [t for t in threading.enumerate() if t.name == "cloudflare-quick-tunnel" and t.is_alive()]


def _win_kernel():
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _pid_alive(pid, *, wait_ms=0):
    if os.name == "nt":
        kernel = _win_kernel()
        handle = kernel.OpenProcess(0x00100000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            return kernel.WaitForSingleObject(handle, wait_ms) == 0x00000102
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False


def _force_kill_pid(pid):
    if os.name == "nt":
        kernel = _win_kernel()
        handle = kernel.OpenProcess(0x0001, False, int(pid))
        if handle:
            try:
                kernel.TerminateProcess(handle, 1)
            finally:
                kernel.CloseHandle(handle)
    else:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def _exec_job(payload, task_id="01" * 16):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return {"task_id": task_id, "kind": "exec", "headers": {}, "body_b64": base64.b64encode(raw).decode("ascii")}


def _decode_task_reply(reply_obj):
    return reply_obj["status"], json.loads(base64.b64decode(reply_obj["body_b64"]))


def _http_request(port, method, path, data=None, headers=None, *, owner=False, timeout=10):
    req_headers = {"Connection": "close"}
    if owner:
        req_headers["X-HyperADE-Token"] = TOKEN
    if data is not None and not isinstance(data, bytes):
        req_headers["Content-Type"] = "application/json"
        data = json.dumps(data, separators=(",", ":")).encode("utf-8")
    req_headers.update(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, data, req_headers)
        with conn.getresponse() as resp:
            return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


class ParseQuickTunnelUrlTests(unittest.TestCase):
    def test_accepts_bare_single_label_lowercase_and_rejects_malformed(self):
        valid = (
            (b"https://sub123.trycloudflare.com", (QT_URL, QT_HOST)),
            (b"https://a.trycloudflare.com", ("https://a.trycloudflare.com", "a.trycloudflare.com")),
            (b"https://a-b-0.trycloudflare.com", ("https://a-b-0.trycloudflare.com", "a-b-0.trycloudflare.com")),
            (b"2026-12-19 |  https://sub123.trycloudflare.com  |", (QT_URL, QT_HOST)),
            (b'{"url":"https://sub123.trycloudflare.com"}', (QT_URL, QT_HOST)),
            (b"(https://sub123.trycloudflare.com)", (QT_URL, QT_HOST)),
            (b"https://" + b"a" * 63 + b".trycloudflare.com",
             (f"https://{'a' * 63}.trycloudflare.com", f"{'a' * 63}.trycloudflare.com")),
        )
        for line, expected in valid:
            with self.subTest(valid=line):
                self.assertEqual(parse_quick_tunnel_url(line), expected)

        invalid = (
            b"http://sub123.trycloudflare.com",
            b"https://sub123.trycloudflare.com/",
            b"https://sub123.trycloudflare.com/path",
            b"https://sub123.trycloudflare.com?x=1",
            b"https://sub123.trycloudflare.com#frag",
            b"https://user:pass@sub123.trycloudflare.com",
            b"https://sub123.trycloudflare.com:443",
            b"https://a.b.trycloudflare.com",
            b"https://Sub123.trycloudflare.com",
            b"HTTPS://sub123.trycloudflare.com",
            "https://caf\u00e9.trycloudflare.com".encode("utf-8"),
            b"https://sub123.trycloudflare.com.example.test",
            b"https://evil-trycloudflare.com",
            b"https://trycloudflare.com",
            b"https://example.com",
            b"https://-abc.trycloudflare.com",
            b"https://abc-.trycloudflare.com",
            b"https://" + b"a" * 64 + b".trycloudflare.com",
            b"xhttps://sub123.trycloudflare.com",
            b"",
            b"   \t  ",
            b"https://sub 123.trycloudflare.com",
            b"https://sub123.trycloudflare.com\x00",
            b"https://sub\x07.trycloudflare.com",
            b"https://sub\x01.trycloudflare.com",
            b"https://sub\x7f.trycloudflare.com",
            b"https://sub123.trycloudflare.com\x1b[0m",
        )
        for line in invalid:
            with self.subTest(invalid=line):
                self.assertIsNone(parse_quick_tunnel_url(line))


class _HubFixture(unittest.TestCase):
    def setUp(self):
        self.baseline_threads = {t.ident for t in threading.enumerate()}
        self.stack = ExitStack()
        self.addCleanup(self._verify_no_leaked_threads)
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.fake_bin = self.root / "fake_cloudflared.py"
        self.fake_bin.write_text(_FAKE_CLOUDFLARED, encoding="utf-8")
        self.stack.enter_context(patch.dict(os.environ, {"HYPERADE_EPHEMERAL_ENDPOINT": ""}))
        self.clock = _Clock()
        self._hub_index = 0
        self._children = []
        self._listeners = []

    def _verify_no_leaked_threads(self):
        for child in self._children:
            if child.poll() is None:
                terminate_process(child, 1)
        self.assertTrue(_wait_for(lambda: not _quick_threads(), timeout=3.0), f"leaked quick threads: {_quick_threads()}")
        _wait_for(lambda: all(t.ident in self.baseline_threads or not t.is_alive() for t in threading.enumerate()),
                  timeout=3.0)
        leaked = [t.name for t in threading.enumerate() if t.ident not in self.baseline_threads and t.is_alive()]
        self.assertEqual(leaked, [], f"leaked threads: {leaked}")

    def make_hub(self, *, demo=False, use_start_listener=False, **opts):
        self._hub_index += 1
        data = self.root / f"hub-{self._hub_index}"
        data.mkdir(mode=0o700)
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            hub = Gateway(data_dir=data, clock=self.clock, local_node=UnavailableNode(), demo=demo, **opts)
        self.stack.callback(hub.close)
        self.stack.enter_context(patch.object(hub.notify_store, "dispatch_event", Mock()))
        srv = GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)
        if use_start_listener:
            start_listener(srv)
            self.stack.callback(stop_listener, srv)
        else:
            self.stack.enter_context(running(srv))
        return hub, srv

    def make_named_tunnel(self, primary, *, host=NAMED_HOST):
        verifier = Mock()
        verifier.clock = self.clock
        verifier.verify_exp.return_value = self.clock.now + 3600
        tunnel = self.stack.enter_context(running(primary.tunnel_listener(0, host, verifier)))
        return tunnel

    def install_fake_quick_tunnel(self, hub, *, extra_env=None, startup_timeout=5.0,
                                  on_before_launch=None, on_after_launch=None):
        records = []
        orig_ephemeral_listener = hub._primary.ephemeral_listener

        def tracked_listener(port=0):
            srv = orig_ephemeral_listener(port)
            self._listeners.append(srv)
            self.stack.callback(stop_listener, srv)
            return srv

        self.stack.enter_context(patch.object(hub._primary, "ephemeral_listener", side_effect=tracked_listener))

        def launch(spawn, argv, **kwargs):
            if on_before_launch is not None:
                on_before_launch(argv, kwargs)
            spawn_calls = []

            def spy_spawn(real_argv, **real_kwargs):
                spawn_calls.append((real_argv, real_kwargs))
                return spawn(real_argv, **real_kwargs)

            child_env = dict(kwargs["env"])
            if extra_env:
                child_env.update(extra_env)
            real_kwargs = dict(kwargs, env=child_env)
            real_argv = [sys.executable, "-B", "-S", str(self.fake_bin), *argv[1:]]
            child = start_process_group(spy_spawn, real_argv, **real_kwargs)
            self._children.append(child)
            records.append((argv, kwargs, spawn_calls, child))
            if on_after_launch is not None:
                on_after_launch(child)
            return child

        qt = QuickTunnel(detect=lambda: dict(FAKE_SCAN), launch=launch, reap=terminate_process,
                         stop_listener=stop_listener, startup_timeout=startup_timeout)
        hub.ephemeral.quick_tunnel = qt
        self.stack.callback(qt.stop)
        return qt, records

    def create_invite(self, port, **opts):
        status, _, raw = _http_request(port, "POST", INVITE, opts, owner=True)
        self.assertEqual(status, 201, raw)
        return json.loads(raw)

    def make_worker(self, port, invite, *, allow_commands=False, host_header=QT_HOST, provider="cloud"):
        worker = _LoopbackWorker(
            f"http://127.0.0.1:{port}", invite["invite_token"], invite["hub_node_id"], invite["hub_public_key"],
            probe=lambda: dict(PROBE), clock=self.clock, allow_commands=allow_commands,
            host_header=host_header, provider=provider,
        )
        worker._local = Mock(return_value=(503, {}, b""))
        worker.drop = Mock()
        self.stack.callback(worker.disconnect)
        return worker


class QuickTunnelLifecycleTests(_HubFixture):
    def test_spawn_env_strip_drain_busy_and_stop(self):
        hub, srv = self.make_hub()
        dump = self.root / "env.json"
        drained = self.root / "drained.txt"
        entered, release = threading.Event(), threading.Event()
        self.stack.callback(release.set)

        def hold_first(_argv, _kwargs):
            if not entered.is_set():
                entered.set()
                release.wait(5)

        qt, records = self.install_fake_quick_tunnel(
            hub,
            extra_env={"QT_MODE": "drain", "QT_DUMP_ENV": str(dump), "QT_DRAINED_FILE": str(drained), "QT_URL": QT_URL},
            on_before_launch=hold_first,
        )
        with patch.dict(os.environ, {
            "TUNNEL_TOKEN": "secret-tunnel",
            "tunnel_lower": "secret-lower",
            "HYPERADE_SECRET": "secret-hub",
            "hyperade_token": "secret-hub-lower",
            "QT_KEEP_MARKER": "keep",
        }):
            first = {}

            def run_start():
                first["res"] = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)

            t1 = threading.Thread(target=run_start, daemon=True)
            t1.start()
            self.assertTrue(entered.wait(3))
            busy_status, _, busy_raw = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)
            self.assertEqual((busy_status, json.loads(busy_raw)), (409, {"error": "quick_tunnel_busy"}))
            release.set()
            t1.join(timeout=5)
            self.assertFalse(t1.is_alive())

        status, _, raw = first["res"]
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertTrue(body["running"])
        self.assertEqual(body["url"], QT_URL)
        self.assertEqual(len(records), 1)
        argv, kwargs, spawn_calls, child = records[0]
        self.assertEqual(argv[:4], ["/fake/cloudflared", "tunnel", "--no-autoupdate", "--url"])
        self.assertIsInstance(spawn_calls[0][0], list)
        self.assertFalse(spawn_calls[0][1].get("shell", False))
        for key in ("TUNNEL_TOKEN", "tunnel_lower", "HYPERADE_SECRET", "hyperade_token"):
            self.assertNotIn(key, kwargs["env"])
        self.assertEqual(kwargs["env"].get("QT_KEEP_MARKER"), "keep")
        child_keys = set(json.loads(dump.read_text(encoding="utf-8")))
        self.assertFalse({k for k in child_keys if k.upper().startswith(("TUNNEL_", "HYPERADE_"))})
        self.assertIn("QT_KEEP_MARKER", child_keys)
        self.assertTrue(_wait_for(drained.exists, timeout=5.0), "stderr was not drained without blocking")
        self.assertEqual(qt.active_url(), QT_URL)

        listener = self._listeners[0]
        self.assertTrue(listener.borrowed and listener.ephemeral_only)
        self.assertEqual(listener.ephemeral_host, QT_HOST)
        self.assertTrue(_port_open(listener.server_port))

        stop_status, _, stop_raw = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/stop", {}, owner=True)
        self.assertEqual(stop_status, 200, stop_raw)
        self.assertFalse(json.loads(stop_raw)["running"])
        self.assertIsNone(json.loads(stop_raw)["url"])
        self.assertIsNotNone(child.poll())
        self.assertTrue(listener.listener_closed.is_set())
        self.assertTrue(_wait_for(lambda: not _port_open(listener.server_port), timeout=2.0))
        self.assertTrue(_wait_for(lambda: not _quick_threads(), timeout=2.0))

    def test_unexpected_exit_noise_and_startup_timeout(self):
        hub, srv = self.make_hub()
        exit_flag = self.root / "exit.now"
        qt, records = self.install_fake_quick_tunnel(
            hub, extra_env={"QT_MODE": "ready", "QT_EXIT_FILE": str(exit_flag), "QT_URL": QT_URL},
        )
        status, _, raw = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)
        self.assertEqual(status, 200, raw)
        child = records[0][3]
        listener = self._listeners[0]
        exit_flag.write_text("bye", encoding="utf-8")
        self.assertTrue(_wait_for(lambda: qt.status()["last_error"] == "quick_tunnel_exited", timeout=4.0))
        snap = qt.status()
        self.assertFalse(snap["running"])
        self.assertIsNone(snap["url"])
        self.assertEqual(child.poll(), 2)
        self.assertTrue(listener.listener_closed.is_set())
        self.assertTrue(_wait_for(lambda: not _quick_threads(), timeout=2.0))

        for mode, expected_code in (("noise", "quick_tunnel_url_not_found"), ("silent", "quick_tunnel_timeout")):
            with self.subTest(mode=mode):
                before_children = len(self._children)
                before_listeners = len(self._listeners)
                qt, _ = self.install_fake_quick_tunnel(hub, extra_env={"QT_MODE": mode}, startup_timeout=0.2)
                st, _, body = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)
                self.assertEqual((st, json.loads(body)["error"]), (503, expected_code))
                self.assertIsNotNone(self._children[before_children].poll())
                self.assertTrue(self._listeners[before_listeners].listener_closed.is_set())
                self.assertFalse(qt.status()["running"])
                self.assertEqual(qt.status()["last_error"], expected_code)
                self.assertTrue(_wait_for(lambda: not _quick_threads(), timeout=2.0))

    def test_start_races_with_toggle_demo_and_gateway_close(self):
        for target in ("toggle_demo", "close"):
            for phase in ("during_launch", "waiting_ready"):
                with self.subTest(target=target, phase=phase):
                    hub, srv = self.make_hub(use_start_listener=True)
                    reached, release = threading.Event(), threading.Event()
                    self.stack.callback(release.set)
                    pid_file = self.root / f"race-{target}-{phase}.pid"
                    before_l = len(self._listeners)

                    def after_launch(_child):
                        if phase == "during_launch":
                            reached.set()
                            release.wait(5)

                    qt, records = self.install_fake_quick_tunnel(
                        hub,
                        extra_env={"QT_MODE": "silent", "QT_PID_FILE": str(pid_file)},
                        startup_timeout=5.0,
                        on_after_launch=after_launch,
                    )
                    outcome = {}

                    def start_call():
                        try:
                            if target == "toggle_demo":
                                outcome["http"] = _http_request(
                                    srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True, timeout=6,
                                )
                            else:
                                outcome["value"] = hub.ephemeral.start_quick_tunnel()
                        except AdapterError as exc:
                            outcome["err"] = (exc.status, exc.code)

                    starter = threading.Thread(target=start_call, daemon=True)
                    starter.start()
                    if phase == "during_launch":
                        self.assertTrue(reached.wait(3))
                    else:
                        self.assertTrue(_wait_for(pid_file.exists, timeout=3.0))

                    trigger = threading.Thread(
                        target=(lambda: hub.toggle_demo(True)) if target == "toggle_demo" else hub.close,
                        daemon=True,
                    )
                    trigger.start()
                    if phase == "during_launch":
                        self.assertTrue(_wait_for(lambda: qt._current is None, timeout=3.0))
                        release.set()
                    trigger.join(timeout=5)
                    self.assertFalse(trigger.is_alive(), f"{target} deadlocked")
                    starter.join(timeout=5)
                    self.assertFalse(starter.is_alive(), "start_quick_tunnel deadlocked")

                    if target == "toggle_demo":
                        st, _, raw = outcome["http"]
                        self.assertEqual((st, json.loads(raw)["error"]), (409, "ephemeral_disabled_in_demo"))
                    else:
                        self.assertEqual(outcome["err"], (503, "quick_tunnel_stopped"))

                    self.assertEqual(len(records), 1)
                    child = records[0][3]
                    self.assertTrue(_wait_for(lambda: child.poll() is not None, timeout=2.0))
                    self.assertEqual(len(self._listeners), before_l + 1)
                    self.assertTrue(self._listeners[before_l].listener_closed.is_set())
                    self.assertTrue(_wait_for(lambda: not _port_open(self._listeners[before_l].server_port), timeout=2.0))
                    self.assertIsNone(qt.active_url())
                    self.assertTrue(_wait_for(lambda: not _quick_threads(), timeout=2.0))

    def test_quick_tunnel_uses_default_detect_patch_when_unavailable(self):
        with patch.object(cf, "detect_cloudflared", return_value=dict(FAKE_SCAN, found=False, path_hint=None)):
            qt = QuickTunnel(detect=cf.detect_cloudflared, startup_timeout=0.2)
            run, state = qt.begin()
            self.assertIsNone(state)
            with self.assertRaisesRegex(ValueError, "cloudflared_unavailable"):
                qt.run_started(run, Mock(side_effect=AssertionError("should not bind")), None)
            self.assertEqual(qt.status()["last_error"], "cloudflared_unavailable")

    def test_detect_strips_hyperade_and_tunnel_env_and_negative_cache_ttl(self):
        exe = self.root / "cloudflared.exe"
        exe.write_bytes(b"")
        exe.chmod(0o700)
        version = subprocess.CompletedProcess([], 0, b"cloudflared version 2026.12.1\n")
        with patch.object(cf, "find_cli", return_value=str(exe)), \
                patch.object(cf.subprocess, "run", return_value=version) as runner, \
                patch.dict(os.environ, {
                    "TUNNEL_TOKEN": "t-secret",
                    "HYPERADE_LOOPBACK_TOKEN": "h-secret",
                    "hyperade_lower": "h-lower",
                    "QT_PROBE_KEEP": "yes",
                }):
            result = cf.detect_cloudflared()
        self.assertTrue(result["found"])
        env = runner.call_args.kwargs["env"]
        self.assertFalse({k for k in env if k.upper().startswith(("TUNNEL_", "HYPERADE_"))})
        self.assertEqual(env.get("QT_PROBE_KEEP"), "yes")

        # S2: negative scan results expire after negative_cache_ttl; positive results stay cached.
        clock = _Clock(100.0)
        missing = dict(FAKE_SCAN, found=False, path_hint=None)
        detect = Mock(side_effect=[missing, dict(FAKE_SCAN)])
        qt = QuickTunnel(detect=detect, clock=clock, negative_cache_ttl=5.0)
        self.assertFalse(qt.status()["available"])
        self.assertEqual(detect.call_count, 1)
        clock.advance(4.9)
        self.assertFalse(qt.status()["available"])
        self.assertEqual(detect.call_count, 1)
        clock.advance(0.1)
        self.assertTrue(qt.status()["available"])
        self.assertEqual(detect.call_count, 2)
        clock.advance(100.0)
        self.assertTrue(qt.status()["available"])
        self.assertEqual(detect.call_count, 2)

    def test_stop_waits_for_launch_done_before_returning(self):
        hub, _ = self.make_hub(use_start_listener=True)
        reached, release = threading.Event(), threading.Event()
        self.stack.callback(release.set)

        def hold_after(_child):
            reached.set()
            release.wait(5)

        qt, records = self.install_fake_quick_tunnel(
            hub, extra_env={"QT_MODE": "silent"}, startup_timeout=5.0, on_after_launch=hold_after,
        )
        outcome = {}

        def start_call():
            try:
                outcome["ok"] = hub.ephemeral.start_quick_tunnel()
            except AdapterError as exc:
                outcome["err"] = (exc.status, exc.code)

        starter = threading.Thread(target=start_call, daemon=True)
        starter.start()
        self.assertTrue(reached.wait(3))
        child = records[0][3]
        listener = self._listeners[-1]

        stopper = threading.Thread(target=qt.stop, daemon=True)
        stopper.start()
        self.assertTrue(_wait_for(lambda: qt._current is None, timeout=3.0))
        stopper.join(timeout=0.15)
        self.assertTrue(stopper.is_alive(), "stop() returned before launch_done released and reaped child")

        release.set()
        stopper.join(timeout=5.0)
        self.assertFalse(stopper.is_alive())
        # Upon stop() return, both child and listener are already reaped without waiting further.
        self.assertIsNotNone(child.poll())
        self.assertTrue(listener.listener_closed.is_set())
        starter.join(timeout=5.0)
        self.assertFalse(starter.is_alive())
        self.assertEqual(outcome["err"], (503, "quick_tunnel_stopped"))

    def test_gateway_close_blocks_new_quick_tunnel_during_ssh_shutdown(self):
        hub, _ = self.make_hub(use_start_listener=True)
        _, records = self.install_fake_quick_tunnel(hub, extra_env={"QT_MODE": "ready", "QT_URL": QT_URL})
        before_listeners = len(self._listeners)
        orig_ssh_close = hub.ssh_nodes.close
        inner = {}

        def ssh_close_hook(*args, **kwargs):
            try:
                inner["ok"] = hub.ephemeral.start_quick_tunnel()
            except AdapterError as exc:
                inner["err"] = (exc.status, exc.code)
            orig_ssh_close(*args, **kwargs)

        with patch.object(hub.ssh_nodes, "close", side_effect=ssh_close_hook):
            hub.close()
        self.assertEqual(inner.get("err"), (503, "hub_closing"))
        self.assertEqual(records, [])
        self.assertEqual(len(self._listeners), before_listeners)

        # Even if only hub.closed is set, _check_live rejects immediately.
        hub2, _ = self.make_hub()
        self.install_fake_quick_tunnel(hub2, extra_env={"QT_MODE": "ready", "QT_URL": QT_URL})
        hub2.closed.set()
        with self.assertRaises(AdapterError) as raised:
            hub2.ephemeral.start_quick_tunnel()
        self.assertEqual((raised.exception.status, raised.exception.code), (503, "hub_closing"))

    def test_oversized_stderr_lines_count_toward_200_line_limit(self):
        hub, srv = self.make_hub()
        before_children = len(self._children)
        before_listeners = len(self._listeners)
        qt, _ = self.install_fake_quick_tunnel(hub, extra_env={"QT_MODE": "oversized_noise", "QT_URL": QT_URL})
        st, _, body = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)
        self.assertEqual((st, json.loads(body)["error"]), (503, "quick_tunnel_url_not_found"))
        self.assertIsNotNone(self._children[before_children].poll())
        self.assertTrue(self._listeners[before_listeners].listener_closed.is_set())
        self.assertFalse(qt.status()["running"])

        qt2, _ = self.install_fake_quick_tunnel(hub, extra_env={"QT_MODE": "oversized_ok", "QT_URL": QT_URL})
        st2, _, body2 = _http_request(srv.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)
        self.assertEqual((st2, json.loads(body2)["url"]), (200, QT_URL))
        qt2.stop()

    def test_canceled_launch_threads_do_not_deadlock_on_successor_pending_run(self):
        qt = QuickTunnel(detect=lambda: dict(FAKE_SCAN),
                         launch=Mock(side_effect=AssertionError("should not launch")),
                         stop_listener=Mock())
        run_a, state_a = qt.begin()
        self.assertIsNone(state_a)
        a_before_reap, release_a, b_waiting_a = threading.Event(), threading.Event(), threading.Event()
        self.stack.callback(release_a.set)

        orig_reap_pending = qt.reap_pending

        def gated_reap_pending(*, before_seq=None):
            if before_seq == run_a.seq:
                a_before_reap.set()
                release_a.wait(5)
            return orig_reap_pending(before_seq=before_seq)

        orig_wait = run_a.launch_done.wait

        def spy_wait(timeout=None):
            b_waiting_a.set()
            return orig_wait(timeout=timeout)

        run_a.launch_done.wait = spy_wait
        errors = {}

        def launch_run(key, run):
            try:
                qt.run_started(run, Mock(side_effect=AssertionError("should not bind")), None)
            except RuntimeError as exc:
                errors[key] = str(exc)

        with patch.object(qt, "reap_pending", side_effect=gated_reap_pending):
            ta = threading.Thread(target=launch_run, args=("a", run_a), daemon=True)
            ta.start()
            self.assertTrue(a_before_reap.wait(3))
            qt.cancel()

            run_b, state_b = qt.begin()
            self.assertIsNone(state_b)
            self.assertGreater(run_b.seq, run_a.seq)
            tb = threading.Thread(target=launch_run, args=("b", run_b), daemon=True)
            tb.start()
            self.assertTrue(b_waiting_a.wait(3))
            qt.cancel()

            release_a.set()
            ta.join(timeout=5)
            tb.join(timeout=5)
        self.assertFalse(ta.is_alive(), "launch thread A deadlocked")
        self.assertFalse(tb.is_alive(), "launch thread B deadlocked")
        self.assertEqual(errors, {"a": "quick_tunnel_stopped", "b": "quick_tunnel_stopped"})
        self.assertIsNone(qt._current)
        self.assertEqual(qt._pending, [])

    def test_stop_waits_for_active_reap_run_of_current(self):
        reap_entered, release_reap = threading.Event(), threading.Event()
        stop_entered_reap, stop_done = threading.Event(), threading.Event()
        self.stack.callback(release_reap.set)
        events = []

        def slow_reap(_child, _timeout):
            reap_entered.set()
            release_reap.wait(5)
            events.append("reap_done")

        stop_listener_mock = Mock()
        qt = QuickTunnel(detect=lambda: dict(FAKE_SCAN), reap=slow_reap, stop_listener=stop_listener_mock)
        run, state = qt.begin()
        self.assertIsNone(state)
        listener = SimpleNamespace(listener_closed=threading.Event())
        child = SimpleNamespace(stderr=None)
        run.child, run.listener, run.url = child, listener, QT_URL
        run.launch_done.set()

        reaper = threading.Thread(target=qt._reap_run, args=(run,), kwargs={"error": "quick_tunnel_exited"}, daemon=True)
        reaper.start()
        self.assertTrue(reap_entered.wait(3))
        self.assertIsNone(qt._current)
        self.assertIn(run, qt._pending)
        self.assertTrue(run.reap_lock.locked())

        orig_reap_run = qt._reap_run

        def spy_reap_run(target, **kwargs):
            if target is run:
                stop_entered_reap.set()
            return orig_reap_run(target, **kwargs)

        def call_stop():
            qt.stop()
            events.append("stop_done")
            stop_done.set()

        with patch.object(qt, "_reap_run", side_effect=spy_reap_run):
            stopper = threading.Thread(target=call_stop, daemon=True)
            stopper.start()
            self.assertTrue(stop_entered_reap.wait(3))
            self.assertFalse(stop_done.is_set(), "stop() returned before active _reap_run finished")
            release_reap.set()
            reaper.join(timeout=5)
            stopper.join(timeout=5)
        self.assertFalse(reaper.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertEqual(events, ["reap_done", "stop_done"])
        self.assertTrue(listener.listener_closed.is_set())
        stop_listener_mock.assert_called_once_with(listener)
        self.assertIsNone(qt._current)
        self.assertEqual(qt._pending, [])


class EphemeralIngressAndManagementTests(_HubFixture):
    def test_ephemeral_only_listener_security_boundary(self):
        hub, primary = self.make_hub()
        ephem = self.stack.enter_context(running(primary.ephemeral_listener(0)))
        invite = self.create_invite(primary.server_port, endpoint_url=QT_URL)
        token = invite["invite_token"]

        # ephemeral_host is None -> denied even on reverse routes with valid invite.
        st, _, raw = _http_request(ephem.server_port, "GET", WORKER,
                                   headers={"Host": QT_HOST, "X-HyperADE-Invite": token})
        self.assertEqual((st, json.loads(raw)), (403, {"error": "ingress_denied"}))

        ephem.ephemeral_host = QT_HOST
        for bad_headers in (
            {"Host": f"127.0.0.1:{ephem.server_port}"},
            {"Host": "localhost"},
            {"Host": "other.trycloudflare.com"},
            {"Host": f"{QT_HOST}:443"},
            {"Host": QT_HOST, "Origin": QT_URL},
            {"Host": QT_HOST, "Origin": "https://evil.example.test"},
            {"Host": QT_HOST, "Sec-Fetch-Site": "cross-site"},
            {"Host": QT_HOST, "Sec-Fetch-Site": "Cross-Site"},
            {"Host": "Sub123.trycloudflare.com"},
            {"Host": QT_HOST.upper()},
        ):
            with self.subTest(bad_headers=bad_headers):
                st, _, raw = _http_request(ephem.server_port, "GET", WORKER,
                                           headers=dict(bad_headers, **{"X-HyperADE-Invite": token}))
                self.assertEqual((st, json.loads(raw)), (403, {"error": "ingress_denied"}))

        # Trailing space on Sec-Fetch-Site must be normalized and rejected (raw socket).
        with socket.create_connection(("127.0.0.1", ephem.server_port), timeout=5) as sock:
            sock.sendall(
                f"GET {WORKER} HTTP/1.1\r\nHost: {QT_HOST}\r\n"
                f"Sec-Fetch-Site: cross-site \r\nX-HyperADE-Invite: {token}\r\n"
                "Connection: close\r\n\r\n".encode("ascii")
            )
            resp = b""
            while chunk := sock.recv(4096):
                resp += chunk
        self.assertTrue(resp.startswith(b"HTTP/1.1 403 "), resp[:80])
        self.assertEqual(json.loads(resp.split(b"\r\n\r\n", 1)[1]), {"error": "ingress_denied"})

        # #9: bounded drain on reject must not turn 403 into 413 invalid_drop.
        for size in (16384, 16385):
            st, hdrs, raw = _http_request(ephem.server_port, "POST", "/api/health", b"x" * size,
                                          headers={"Host": QT_HOST, "Content-Type": "application/octet-stream"})
            self.assertEqual((st, json.loads(raw)), (403, {"error": "ingress_denied"}))
            self.assertEqual(hdrs.get("Connection", "").lower(), "close")
        st, hdrs, raw = _http_request(ephem.server_port, "POST", "/api/mesh/ephemeral/connect", b"y" * 16385,
                                      headers={"Host": "wrong.trycloudflare.com", "Content-Type": "application/json"})
        self.assertEqual((st, json.loads(raw)), (403, {"error": "ingress_denied"}))
        st, _, raw = _http_request(ephem.server_port, "POST", "/api/mesh/ephemeral/poll", b"z" * 128,
                                   headers={"Host": QT_HOST, "Content-Type": "application/json"})
        self.assertEqual((st, json.loads(raw)), (401, {"error": "invalid_session"}))

        # Missing invite must fail 401 even when presenting the primary owner token.
        st, _, raw = _http_request(ephem.server_port, "GET", WORKER,
                                   headers={"Host": QT_HOST, "X-HyperADE-Token": TOKEN})
        self.assertEqual((st, json.loads(raw)), (401, {"error": "invalid_invite"}))

        # Exact reverse routes are reachable.
        st, hdrs, body = _http_request(ephem.server_port, "GET", WORKER,
                                       headers={"Host": QT_HOST, "X-HyperADE-Invite": token})
        self.assertEqual((st, body), (200, worker_source_bytes()))
        self.assertEqual(hdrs["Cache-Control"], "private, no-store")
        for path, method in REVERSE_ROUTES.items():
            if path == WORKER:
                continue
            st, _, _ = _http_request(ephem.server_port, method, path, {}, headers={"Host": QT_HOST})
            self.assertIn(st, (400, 401), f"{method} {path} unexpectedly returned {st}")
        st, _, raw = _http_request(ephem.server_port, "POST", WORKER, {}, headers={"Host": QT_HOST})
        self.assertEqual(st, 405)

        non_reverse = (
            ("GET", "/"),
            ("GET", "/api/health"),
            ("GET", "/api/mesh/state"),
            ("GET", "/api/setup/state"),
            ("POST", "/api/extensions/reload"),
            ("GET", "/api/mesh/ssh"),
            ("POST", "/api/mesh/ssh"),
            ("GET", "/api/compute/x/snippet"),
            ("POST", "/api/mesh/ephemeral-invite"),
            ("GET", "/api/mesh/ephemeral/quick-tunnel"),
            ("POST", "/api/mesh/ephemeral/quick-tunnel/start"),
            ("POST", "/api/mesh/ephemeral/quick-tunnel/stop"),
            ("POST", "/api/mesh/ephemeral/x/exec"),
            ("POST", "/api/browser/ticket"),
        )
        for method, path in non_reverse:
            with self.subTest(method=method, path=path):
                payload = {} if method == "POST" else None
                st, _, raw = _http_request(ephem.server_port, method, path, payload,
                                           headers={"Host": QT_HOST, "X-HyperADE-Token": TOKEN})
                self.assertEqual((st, json.loads(raw)), (403, {"error": "ingress_denied"}))

    def test_management_routes_auth_and_invite_fallback(self):
        hub, primary = self.make_hub()
        tunnel = self.make_named_tunnel(primary)
        self.install_fake_quick_tunnel(hub, extra_env={"QT_MODE": "ready", "QT_URL": QT_URL})
        routes = (("GET", QUICK_TUNNEL, None), ("POST", QUICK_TUNNEL + "/start", {}), ("POST", QUICK_TUNNEL + "/stop", {}))

        for method, path, payload in routes:
            with self.subTest(check="named_tunnel", path=path):
                st, _, raw = _http_request(tunnel.server_port, method, path, payload,
                                           headers={"Host": NAMED_HOST, "Cf-Access-Jwt-Assertion": "valid"})
                self.assertEqual((st, json.loads(raw)), (403, {"error": "local_setup_only"}))
            with self.subTest(check="unauth", path=path):
                st, _, _ = _http_request(primary.server_port, method, path, payload, owner=False)
                self.assertEqual(st, 401)
            for hdrs in (
                {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"},
                {"User-Agent": "Mobile"},
                {"Sec-CH-UA-Mobile": "?1"},
                {"X-Forwarded-For": "127.0.0.1"},
                {"Forwarded": "for=127.0.0.1"},
                {"CF-Connecting-IP": "192.0.2.1"},
            ):
                with self.subTest(check="blocked_hdr", path=path, hdrs=hdrs):
                    st, _, raw = _http_request(primary.server_port, method, path, payload, headers=hdrs, owner=True)
                    self.assertEqual((st, json.loads(raw)), (403, {"error": "local_setup_only"}))

        st, _, raw = _http_request(primary.server_port, "GET", QUICK_TUNNEL, owner=True)
        self.assertEqual(st, 200, raw)
        st, _, raw = _http_request(primary.server_port, "POST", QUICK_TUNNEL + "/start", {}, owner=True)
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["url"], QT_URL)

        inv = self.create_invite(primary.server_port)
        self.assertEqual((inv["endpoint_url"], inv["endpoint_mode"]), (QT_URL, "quick-tunnel"))
        explicit = self.create_invite(primary.server_port, endpoint_url="https://custom.example.test")
        self.assertEqual((explicit["endpoint_url"], explicit["endpoint_mode"]),
                         ("https://custom.example.test", "custom"))

        st, _, raw = _http_request(primary.server_port, "POST", QUICK_TUNNEL + "/stop", {}, owner=True)
        self.assertEqual(st, 200, raw)

        # #10: method checked before Content-Type on quick-tunnel, PUT/PATCH/OPTIONS -> 405, Bearer+owner -> 403.
        st, _, raw = _http_request(primary.server_port, "POST", QUICK_TUNNEL, b"plain-body",
                                   headers={"Content-Type": "text/plain"}, owner=True)
        self.assertEqual((st, json.loads(raw)), (405, {"error": "method_not_allowed"}))
        st, _, raw = _http_request(primary.server_port, "POST", QUICK_TUNNEL + "/start", b"plain-body",
                                   headers={"Content-Type": "text/plain"}, owner=True)
        self.assertEqual((st, json.loads(raw)), (415, {"error": "unsupported_media"}))
        for bad_method in ("PUT", "PATCH", "OPTIONS"):
            for target_path in (QUICK_TUNNEL, QUICK_TUNNEL + "/start", "/api/health"):
                st, _, raw = _http_request(primary.server_port, bad_method, target_path, {}, owner=True)
                self.assertEqual((st, json.loads(raw)), (405, {"error": "method_not_allowed"}))
        with socket.create_connection(("127.0.0.1", primary.server_port), timeout=5) as sock:
            sock.sendall(
                f"PUT {QUICK_TUNNEL} HTTP/1.1\r\nHost: 127.0.0.1:{primary.server_port}\r\n"
                f"X-HyperADE-Token: {TOKEN}\r\nContent-Length: nope\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            bad_cl = sock.recv(4096)
        self.assertTrue(bad_cl.startswith(b"HTTP/1.1 400 "), bad_cl[:80])
        session = primary.browser.claim(primary.browser.issue())
        for method, path, payload in routes:
            for owner_kw, extra_hdrs in (
                (True, {"Authorization": "Bearer mixed-token"}),
                (False, {"Cookie": f"hyperade_session={session}", "Authorization": "bearer mixed-token"}),
            ):
                st, _, raw = _http_request(primary.server_port, method, path, payload,
                                           headers=extra_hdrs, owner=owner_kw)
                self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))

        hub.toggle_demo(True)
        for method, path, payload in routes:
            with self.subTest(check="demo", path=path):
                st, _, _ = _http_request(primary.server_port, method, path, payload, owner=True)
                self.assertEqual(st, 409)

    def test_borrowed_sec_fetch_site_oversized_bearer_and_duplicate_content_type(self):
        hub, primary = self.make_hub()
        ephem = self.stack.enter_context(running(primary.ephemeral_listener(0)))
        ephem.ephemeral_host = QT_HOST

        # Borrowed listener rejects normalized " Cross-Site " in both _ephemeral_ingress and _ingress.
        gw = SimpleNamespace(networks=(ipaddress.ip_network("100.64.0.0/10"),), ingress="tailscale-direct")
        srv_stub = SimpleNamespace(
            borrowed=True, ephemeral_only=False, tunnel_mode=False,
            listener_closed=threading.Event(), server_port=primary.server_port,
        )

        def make_handler(extra_headers=()):
            handler = hub_server.Handler.__new__(hub_server.Handler)
            msg = http.client.HTTPMessage()
            msg.add_header("Host", "100.64.0.1")
            for k, v in extra_headers:
                msg.add_header(k, v)
            handler.headers = msg
            handler.client_address = ("100.64.0.2", 54321)
            handler.connection = Mock(getsockname=lambda: ("100.64.0.1", primary.server_port))
            handler.server = srv_stub
            handler.command = "POST"
            return handler

        self.assertEqual(make_handler()._ephemeral_ingress(gw), ipaddress.IPv4Address("100.64.0.2"))
        cross = make_handler((("Sec-Fetch-Site", " Cross-Site "),))
        self.assertIsNone(cross._ephemeral_ingress(gw))
        self.assertIsNone(cross._ingress(gw))

        # Oversized Quick Tunnel POST (1025 B) + Bearer returns 403 forbidden, not 413.
        for owner_kw in (False, True):
            st, _, raw = _http_request(
                primary.server_port, "POST", QUICK_TUNNEL + "/start", b"x" * 1025,
                headers={"Authorization": "Bearer oversized-qt", "Content-Type": "application/json"},
                owner=owner_kw,
            )
            self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
        st_no_bearer, _, _ = _http_request(
            primary.server_port, "POST", QUICK_TUNNEL + "/start", b"x" * 1025,
            headers={"Content-Type": "application/json"}, owner=True,
        )
        self.assertEqual(st_no_bearer, 413)

        # Oversized Exec POST (EXEC_REQUEST_LIMIT + 1) + Bearer returns 403 forbidden, not 413.
        exec_path = "/api/mesh/ephemeral/ephemeral-deadbeef/exec"
        for owner_kw in (False, True):
            st, hdrs, raw = _http_request(
                primary.server_port, "POST", exec_path, b"x" * (w.EXEC_REQUEST_LIMIT + 1),
                headers={"Authorization": "Bearer oversized-exec", "Content-Type": "application/json"},
                owner=owner_kw,
            )
            self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
            self.assertEqual(hdrs.get("Connection", "").lower(), "close")

        # _ephemeral() duplicate Content-Type invokes bounded _drain_reject and returns 400.
        drained = []
        orig_drain = hub_server.Handler._drain_reject

        def spy_drain(handler_self, limit=16384):
            orig_drain(handler_self, limit)
            drained.append((handler_self._body_read, handler_self.close_connection))

        with patch.object(hub_server.Handler, "_drain_reject", autospec=True, side_effect=spy_drain):
            for body_len in (16, 16385):
                with self.subTest(body_len=body_len), socket.create_connection(("127.0.0.1", ephem.server_port), timeout=5) as sock:
                    sock.sendall(
                        f"POST /api/mesh/ephemeral/connect HTTP/1.1\r\nHost: {QT_HOST}\r\n"
                        "Content-Type: application/json\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {body_len}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + b"a" * body_len
                    )
                    resp = b""
                    try:
                        while chunk := sock.recv(4096):
                            resp += chunk
                    except ConnectionResetError:
                        # BSD may reset after the response if request bytes remain unread.
                        if not resp:
                            raise
                self.assertTrue(resp.startswith(b"HTTP/1.1 400 "), resp[:80])
                self.assertEqual(json.loads(resp.split(b"\r\n\r\n", 1)[1]), {"error": "invalid_request"})
        self.assertEqual(drained, [(True, True), (True, True)])


class OptInExecTests(_HubFixture):
    def _disk_snapshot(self, hub):
        root = hub.config.parent
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*") if p.is_file()}

    def test_invite_scopes_persistence_and_runpod_cmd(self):
        hub, srv = self.make_hub()
        before = self._disk_snapshot(hub)
        ep = f"http://127.0.0.1:{srv.server_port}"

        for opts in ({}, {"allow_commands": False}):
            inv = self.create_invite(srv.server_port, endpoint_url=ep, **opts)
            self.assertIs(inv["allow_commands"], False)
            self.assertEqual(inv["scopes"], ["compute", "drop", "telemetry"])
            self.assertEqual(len(inv["colab_snippet"].splitlines()), 3)
            self.assertNotIn("allow_commands", inv["colab_snippet"])
            self.assertNotIn("allow_commands", inv["runpod_cmd"])
            self.assertEqual(len(inv["runpod_cmd"].splitlines()), 1)

        for bad in ("true", "false", 1, 0, None, [], {}):
            with self.subTest(allow_commands=bad):
                st, _, _ = _http_request(srv.server_port, "POST", INVITE, {"allow_commands": bad}, owner=True)
                self.assertEqual(st, 400)

        inv = self.create_invite(srv.server_port, endpoint_url=ep, allow_commands=True)
        self.assertIs(inv["allow_commands"], True)
        self.assertEqual(inv["worker_sha256"], worker_sha256())
        self.assertEqual(inv["scopes"], ["compute", "drop", "telemetry", "exec"])
        self.assertEqual(len(inv["colab_snippet"].splitlines()), 3)
        self.assertIn("allow_commands=True", inv["colab_snippet"])
        cmd = inv["runpod_cmd"]
        self.assertEqual(len(cmd.splitlines()), 1)
        self.assertNotIn("\r", cmd)
        self.assertIn("allow_commands=True", cmd)
        parts = shlex.split(cmd)
        self.assertEqual(parts[:2], ["printf", "%s"])
        self.assertEqual(parts[2], inv["invite_token"])
        self.assertEqual(parts[3], "|")
        self.assertEqual(parts[4:6], ["python3", "-c"])
        self.assertNotIn(inv["invite_token"], parts[6])
        self.assertNotIn(inv["invite_token"], parts[7:])
        self.assertEqual(parts[7:], [ep, inv["worker_sha256"], inv["hub_node_id"], inv["hub_public_key"]])

        # Verify shlex.quote protects all five dynamic arguments against shell metacharacters.
        tricky = ("https://a.trycloudflare.com/x'y;echo bad", "tok$(id)", "0" * 64, "hub`id`", "ed25519:a+b/c=")
        quoted = _runpod_snippet(*tricky, allow_commands=False)
        self.assertNotIn("allow_commands=True", quoted)
        qparts = shlex.split(quoted)
        self.assertEqual(qparts[:2], ["printf", "%s"])
        self.assertEqual(qparts[2], tricky[1])
        self.assertEqual(qparts[3:6], ["|", "python3", "-c"])
        self.assertEqual(qparts[7:], [tricky[0], tricky[2], tricky[3], tricky[4]])

        # Execute runpod snippet against stubbed HTTPConnection: valid, wrong SHA-256, and 302 redirect.
        def make_fake_conn(status, body, headers=None):
            calls = []

            class _Resp:
                def __init__(self):
                    self.status = status
                    self._headers = headers or {}

                def read(self, n=-1):
                    return body[:n] if n >= 0 else body

            class _Conn:
                def __init__(self, host, port, timeout=None):
                    self.target = (host, port)

                def request(self, method, path, body=None, headers=None):
                    calls.append((method, path, dict(headers or {})))

                def getresponse(self):
                    return _Resp()

                def close(self):
                    pass

            return _Conn, calls

        started = []
        run_globals = {}

        def probe_exec(code_obj, ns):
            exec(code_obj, ns)
            ns["Worker"].run = lambda self_: started.append(
                (self_.allow_commands, self_.provider, self_.hub_id, "tok" in run_globals)
            )

        good_conn, good_calls = make_fake_conn(200, worker_source_bytes())
        run_globals["exec"] = probe_exec
        with patch.object(sys, "argv", ["-c", *parts[7:]]), \
                patch.object(sys, "stdin", io.StringIO(parts[2])), \
                patch.object(http.client, "HTTPConnection", good_conn):
            exec(compile(parts[6], "runpod.py", "exec"), run_globals)
        self.assertEqual(started, [(True, "runpod", inv["hub_node_id"], False)])
        self.assertEqual(good_calls, [("GET", WORKER, {"X-HyperADE-Invite": inv["invite_token"]})])

        for label, status, body, hdrs in (
            ("wrong_sha", 200, b"# tampered\n", None),
            ("redirect", 302, worker_source_bytes(), {"Location": ep + "/other"}),
        ):
            with self.subTest(case=label):
                conn_cls, req_calls = make_fake_conn(status, body, hdrs)
                fail_exec = Mock(side_effect=AssertionError("executed unverified worker"))
                with patch.object(sys, "argv", ["-c", *parts[7:]]), \
                        patch.object(sys, "stdin", io.StringIO(parts[2])), \
                        patch.object(http.client, "HTTPConnection", conn_cls):
                    with self.assertRaisesRegex(RuntimeError, "integrity check"):
                        exec(compile(parts[6], "runpod.py", "exec"), {"exec": fail_exec})
                fail_exec.assert_not_called()
                self.assertEqual(len(req_calls), 1)

        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        connected = worker.connect()
        self.assertIs(connected["allow_commands"], True)
        self.assertEqual(connected["scopes"], ["compute", "drop", "telemetry", "exec"])
        st, _, raw = _http_request(srv.server_port, "GET", "/api/mesh/state", owner=True)
        self.assertEqual(st, 200)
        node = next(n for n in json.loads(raw)["nodes"] if n["id"] == worker.node_id)
        self.assertIs(node["ephemeral"]["allow_commands"], True)
        self.assertEqual(node["ephemeral"]["scopes"], ["compute", "drop", "telemetry", "exec"])

        after = self._disk_snapshot(hub)
        for rel, content in after.items():
            if before.get(rel) != content:
                self.assertNotIn(b"allow_commands", content)
                self.assertNotIn(inv["invite_token"].encode("ascii"), content)

    def test_dual_gate_default_deny_and_disconnect_reset(self):
        hub, srv = self.make_hub()
        ep = f"http://127.0.0.1:{srv.server_port}"
        cases = (
            (False, False, 403),
            (True, False, 403),
            (False, True, 403),
            (True, True, 200),
        )
        for invite_allow, worker_allow, expected_worker_status in cases:
            with self.subTest(invite_allow=invite_allow, worker_allow=worker_allow):
                inv = self.create_invite(srv.server_port, endpoint_url=ep, allow_commands=invite_allow)
                worker = self.make_worker(srv.server_port, inv, allow_commands=worker_allow)
                # #1: unconnected worker must reject exec even when allow_commands=True.
                job = _exec_job({"argv": [sys.executable, "-B", "-S", "-c", "print('ok')"]})
                with patch.object(w, "_spawn_exec", side_effect=AssertionError("must not spawn before connect")):
                    self.assertEqual(_decode_task_reply(worker.task(job)), (403, {"error": "commands_not_allowed"}))
                worker.connect()
                self.assertIs(worker._session_exec, invite_allow and worker_allow)
                st, body = _decode_task_reply(worker.task(job))
                self.assertEqual(st, expected_worker_status, body)
                if expected_worker_status == 200:
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["stdout"].strip(), "ok")
                else:
                    self.assertEqual(body, {"error": "commands_not_allowed"})
                if not invite_allow:
                    hub_st, _, hub_raw = _http_request(
                        srv.server_port, "POST", f"/api/mesh/ephemeral/{worker.node_id}/exec",
                        {"argv": ["echo", "no"]}, owner=True,
                    )
                    self.assertEqual((hub_st, json.loads(hub_raw)), (403, {"error": "commands_not_allowed"}))
                worker.disconnect()
                self.assertIs(worker._session_exec, False)
                self.assertIsNone(worker.sid)
                with patch.object(w, "_spawn_exec", side_effect=AssertionError("must not spawn after disconnect")):
                    self.assertEqual(_decode_task_reply(worker.task(job)), (403, {"error": "commands_not_allowed"}))

        # #1: disconnect() clears session grant immediately while disconnect HTTP is in flight.
        inv = self.create_invite(srv.server_port, endpoint_url=ep, allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()
        entered, release = threading.Event(), threading.Event()
        self.stack.callback(release.set)
        orig_http = worker._http

        def slow_disconnect(method, path, raw, headers, **opts):
            if path.endswith("/disconnect"):
                entered.set()
                release.wait(5)
            return orig_http(method, path, raw, headers, **opts)

        with patch.object(worker, "_http", side_effect=slow_disconnect):
            disc = threading.Thread(target=worker.disconnect, daemon=True)
            disc.start()
            self.assertTrue(entered.wait(3))
            self.assertEqual(_decode_task_reply(worker.task(_exec_job({"argv": ["echo", "late"]}))),
                             (403, {"error": "commands_not_allowed"}))
            release.set()
            disc.join(timeout=5)
            self.assertFalse(disc.is_alive())

    def test_exec_route_authorization(self):
        hub, primary = self.make_hub()
        tunnel = self.make_named_tunnel(primary)
        ephem = self.stack.enter_context(running(primary.ephemeral_listener(0)))
        ephem.ephemeral_host = QT_HOST

        inv = self.create_invite(primary.server_port, endpoint_url=f"http://127.0.0.1:{primary.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(primary.server_port, inv, allow_commands=True)
        worker.connect()
        node = hub.ephemeral.get(worker.node_id)
        compute_token = node.compute_token
        path = f"/api/mesh/ephemeral/{worker.node_id}/exec"
        payload = {"argv": [sys.executable, "-B", "-S", "-c", "print(1)"]}

        self.assertEqual(_http_request(primary.server_port, "POST", path, payload)[0], 401)
        st, _, _ = _http_request(primary.server_port, "POST", path, payload,
                                 headers={"Authorization": f"Bearer {compute_token}"})
        self.assertEqual(st, 403)
        st, _, raw = _http_request(primary.server_port, "POST", path, payload,
                                   headers={"Authorization": f"Bearer {compute_token}"}, owner=True)
        self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
        st, _, raw = _http_request(tunnel.server_port, "POST", path, payload,
                                   headers={"Host": NAMED_HOST, "Cf-Access-Jwt-Assertion": "valid"})
        self.assertEqual((st, json.loads(raw)), (403, {"error": "local_setup_only"}))
        for hdrs in (
            {"User-Agent": "Mozilla/5.0 (Linux; Android 15; Mobile)"},
            {"Sec-CH-UA-Mobile": "?1"},
            {"X-Forwarded-For": "127.0.0.1"},
            {"Forwarded": "for=127.0.0.1"},
            {"CF-Connecting-IP": "192.0.2.1"},
        ):
            st, _, raw = _http_request(primary.server_port, "POST", path, payload, headers=hdrs, owner=True)
            self.assertEqual((st, json.loads(raw)), (403, {"error": "local_setup_only"}))
        st, _, raw = _http_request(ephem.server_port, "POST", path, payload,
                                   headers={"Host": QT_HOST, "X-HyperADE-Token": TOKEN})
        self.assertEqual((st, json.loads(raw)), (403, {"error": "ingress_denied"}))
        st, _, raw = _http_request(primary.server_port, "POST", "/api/mesh/ephemeral/ephemeral-deadbeef/exec",
                                   payload, owner=True)
        self.assertEqual((st, json.loads(raw)), (404, {"error": "not_found"}))
        self.assertEqual(_http_request(primary.server_port, "GET", path, owner=True)[0], 405)

        hub.toggle_demo(True)
        st, _, _ = _http_request(primary.server_port, "POST", path, payload, owner=True)
        self.assertEqual(st, 409)

    def test_validate_exec_request(self):
        self.assertEqual(w.validate_exec_request({"argv": ["echo", "hi"]}), (["echo", "hi"], 30))
        self.assertEqual(w.validate_exec_request({"argv": ["a"], "timeout_seconds": 1}), (["a"], 1))
        self.assertEqual(w.validate_exec_request({"argv": ["a"], "timeout_seconds": 120}), (["a"], 120))
        self.assertEqual(len(w.validate_exec_request({"argv": ["a"] * 64})[0]), 64)
        self.assertEqual(len(w.validate_exec_request({"argv": ["a" * 4096, "b" * 4096]})[0]), 2)
        self.assertEqual(w.validate_exec_request({"argv": ["my.batch", "1"]})[0], ["my.batch", "1"])

        invalid = (
            [], "echo", None, {}, {"timeout_seconds": 5},
            {"argv": ["echo"], "shell": False},
            {"argv": ["echo"], "cwd": "/tmp"},
            {"argv": "echo"}, {"argv": ("echo",)}, {"argv": None},
            {"argv": []},
            {"argv": ["a"] * 65},
            {"argv": [1]}, {"argv": ["a", None]},
            {"argv": [""]}, {"argv": ["  \t\n"]},
            {"argv": ["run.bat"]}, {"argv": ["run.cmd"]}, {"argv": ["run.btm"]},
            {"argv": ["C:\\dir\\SCRIPT.BAT"]}, {"argv": ["/tmp/tool.CMD"]},
            {"argv": ["run.bat."]}, {"argv": ["run.cmd "]}, {"argv": ["run.btm . "]},
            {"argv": ["echo\x00"]}, {"argv": ["echo", "a\x00b"]},
            {"argv": ["\ud800"]}, {"argv": ["echo", "x\udfff"]},
            {"argv": ["a" * 4097]},
            {"argv": ["\u00e9" * 2049]},
            {"argv": ["a" * 4096, "b" * 4096, "c"]},
            {"argv": ["\u4e2d" * 1365, "\u4e2d" * 1365, "abc"]},
            {"argv": ["a"], "timeout_seconds": 0},
            {"argv": ["a"], "timeout_seconds": -1},
            {"argv": ["a"], "timeout_seconds": 121},
            {"argv": ["a"], "timeout_seconds": True},
            {"argv": ["a"], "timeout_seconds": False},
            {"argv": ["a"], "timeout_seconds": 1.5},
            {"argv": ["a"], "timeout_seconds": "5"},
            {"argv": ["a"], "timeout_seconds": None},
        )
        for bad in invalid:
            with self.subTest(bad=repr(bad)[:60]):
                with self.assertRaises(ValueError):
                    w.validate_exec_request(bad)

    def test_worker_exec_literal_env_strip_truncation_and_timeout_tree_kill(self):
        hub, srv = self.make_hub()
        inv = self.create_invite(srv.server_port, endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()

        popen_calls = []
        real_popen = subprocess.Popen

        class _SpyPopen(real_popen):
            def __init__(self, args, *a, **kw):
                popen_calls.append((args, dict(kw)))
                super().__init__(args, *a, **kw)

        literals = ["; echo bad", "$HOME", "%PATH%", "$(id)", "| cat"]
        script = (
            "import json, os, sys; "
            "print(json.dumps({'argv': sys.argv[1:], "
            "'hyper': [k for k in os.environ if k.upper().startswith('HYPERADE_')], "
            "'keep': os.environ.get('EXEC_KEEP_VAR')}))"
        )
        with patch.dict(os.environ, {"HYPERADE_TOKEN": "nope", "hyperade_x": "nope", "EXEC_KEEP_VAR": "yes"}), \
                patch.object(w.subprocess, "Popen", _SpyPopen):
            st, body = _decode_task_reply(worker.task(_exec_job({
                "argv": [sys.executable, "-B", "-S", "-c", script, *literals],
            })))
        self.assertEqual(st, 200, body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["timed_out"])
        self.assertFalse(popen_calls[0][1].get("shell", False))
        parsed = json.loads(body["stdout"])
        self.assertEqual(parsed, {"argv": literals, "hyper": [], "keep": "yes"})

        trunc_script = "import sys; sys.stdout.buffer.write(b'A'*70000); sys.stderr.buffer.write(b'B'*70000)"
        st, body = _decode_task_reply(worker.task(_exec_job({
            "argv": [sys.executable, "-B", "-S", "-c", trunc_script],
        })))
        self.assertEqual(st, 200, body)
        self.assertEqual(len(body["stdout"]), 65536)
        self.assertEqual(len(body["stderr"]), 65536)
        self.assertTrue(body["stdout_truncated"])
        self.assertTrue(body["stderr_truncated"])

        pids_file = self.root / "tree.pids"
        tree_script = (
            "import json, os, pathlib, subprocess, sys, time; "
            "g = subprocess.Popen([sys.executable, '-B', '-S', '-c', 'import time; time.sleep(60)']); "
            f"pathlib.Path({str(pids_file)!r}).write_text(json.dumps([os.getpid(), g.pid]), encoding='utf-8'); "
            "time.sleep(60)"
        )
        st, body = _decode_task_reply(worker.task(_exec_job({
            "argv": [sys.executable, "-B", "-S", "-c", tree_script],
            "timeout_seconds": 1,
        })))
        self.assertEqual(st, 200, body)
        self.assertTrue(body["timed_out"])
        self.assertFalse(body["ok"])
        self.assertIsNone(body["exit_code"])
        self.assertTrue(pids_file.exists(), "child did not spawn grandchild before timeout")
        child_pid, grand_pid = json.loads(pids_file.read_text(encoding="utf-8"))
        for pid in (child_pid, grand_pid):
            if _pid_alive(pid, wait_ms=1000):
                _force_kill_pid(pid)
                self.fail(f"process {pid} leaked after exec timeout")

    def test_heartbeat_retention_during_long_running_exec(self):
        hub, srv = self.make_hub()
        task_clock = _Clock(1000.0)
        hub.ephemeral.task_clock = task_clock
        inv = self.create_invite(srv.server_port, endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()
        node = hub.ephemeral.get(worker.node_id)

        result = {}
        raw_req = json.dumps({"argv": ["echo", "slow"], "timeout_seconds": 60}).encode("utf-8")

        def run_exec():
            try:
                result["ok"] = hub.ephemeral.exec_command(worker.node_id, raw_req)
            except AdapterError as exc:
                result["err"] = (exc.status, exc.code)

        caller = threading.Thread(target=run_exec, daemon=True)
        caller.start()
        self.assertTrue(_wait_for(lambda: bool(node.queue), timeout=2.0))
        polled = worker.poll_once(wait_seconds=0, telemetry=dict(PROBE))
        task = polled["task"]
        self.assertEqual(task["kind"], "exec")
        self.assertEqual(node.inflight.execution_deadline, 1070.0)
        self.assertFalse(node.polling)

        # Past 25s heartbeat timeout, still before execution_deadline -> node stays online.
        self.clock.advance(40.0)
        task_clock.advance(40.0)
        hub.ephemeral.tick()
        self.assertTrue(node.online)
        self.assertIsNone(node.offline_at)
        self.assertIsNotNone(node.compute_token)

        payload = {"ok": True, "exit_code": 0, "stdout": "slow\n", "stderr": "",
                   "stdout_truncated": False, "stderr_truncated": False, "timed_out": False, "duration_ms": 40000}
        reply_obj = {
            "task_id": task["task_id"], "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body_b64": base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii"),
        }
        worker.send_reply(reply_obj)
        caller.join(timeout=3)
        self.assertFalse(caller.is_alive())
        self.assertEqual(result["ok"][0], 200)
        self.assertTrue(node.online)
        self.assertEqual(node.last_seen, self.clock.now)

        # Past execution_deadline -> node transitions offline on tick and blocked exec times out without sleeping.
        result2 = {}
        raw_req2 = json.dumps({"argv": ["echo", "stuck"], "timeout_seconds": 30}).encode("utf-8")

        def run_exec2():
            try:
                result2["ok"] = hub.ephemeral.exec_command(worker.node_id, raw_req2)
            except AdapterError as exc:
                result2["err"] = (exc.status, exc.code)

        caller2 = threading.Thread(target=run_exec2, daemon=True)
        caller2.start()
        self.assertTrue(_wait_for(lambda: bool(node.queue), timeout=2.0))
        self.assertIsNotNone(worker.poll_once(wait_seconds=0, telemetry=dict(PROBE))["task"])
        self.clock.advance(45.0)
        task_clock.advance(45.0)
        hub.ephemeral.tick()
        self.assertFalse(node.online)
        caller2.join(timeout=3)
        self.assertFalse(caller2.is_alive())
        self.assertEqual(result2["err"], (504, "ephemeral_task_timeout"))

    def test_posix_group_cleanup_when_leader_exits_and_stuck_reader_no_close(self):
        hub, srv = self.make_hub()
        inv = self.create_invite(srv.server_port, endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()

        class _FakePipe:
            def __init__(self, gate=None):
                self.gate = gate
                self.closed = False

            def read(self, _n=-1):
                if self.gate is not None:
                    self.gate.wait(5)
                return b""

            def close(self):
                self.closed = True

        class _FakePopen(subprocess.Popen):
            instances = []

            def __init__(self, *_, stdout_pipe=None, stderr_pipe=None, **__):
                self._child_created = False
                self.pid = 4242
                self.returncode = 0
                self.stdout = stdout_pipe or _FakePipe()
                self.stderr = stderr_pipe or _FakePipe()
                _FakePopen.instances.append(self)

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def terminate(self):
                pass

            def kill(self):
                pass

        # #2: leader already exited (poll() == 0) and getpgid fails once reaped, yet group still receives SIGTERM + SIGKILL.
        signals = []
        getpgid_calls = [0]

        def fake_getpgid(pid):
            getpgid_calls[0] += 1
            if getpgid_calls[0] == 1:
                return pid
            raise ProcessLookupError

        def fake_killpg(pgid, sig):
            signals.append((pgid, sig))
            if sig == 0:
                raise ProcessLookupError

        with patch.object(w.os, "name", "posix"), \
                patch.object(w.os, "getpgid", side_effect=fake_getpgid, create=True), \
                patch.object(w.os, "killpg", side_effect=fake_killpg, create=True), \
                patch.object(w.signal, "SIGTERM", 15, create=True), \
                patch.object(w.signal, "SIGKILL", 9, create=True), \
                patch.object(w.subprocess, "Popen", _FakePopen):
            st, body = _decode_task_reply(worker.task(_exec_job({"argv": ["echo", "hi"]})))
        fake_child = _FakePopen.instances[-1]
        self.assertEqual(st, 200, body)
        self.assertEqual((body["ok"], body["exit_code"]), (True, 0))
        self.assertIn((4242, 15), signals)
        self.assertIn((4242, 9), signals)
        self.assertTrue(fake_child.stdout.closed)
        self.assertTrue(fake_child.stderr.closed)

        # #2: leader exits on SIGTERM while grandchild ignores SIGTERM -> grace elapses and SIGKILL is still sent.
        t_signals = []
        leader_child = _FakePopen()
        leader_child.returncode = None

        def killpg_stubborn(pgid, sig):
            t_signals.append((pgid, sig))
            if sig == 15:
                leader_child.returncode = -15

        with patch.object(w.os, "name", "posix"), \
                patch.object(w.os, "getpgid", return_value=4242, create=True), \
                patch.object(w.os, "killpg", side_effect=killpg_stubborn, create=True), \
                patch.object(w.signal, "SIGTERM", 15, create=True), \
                patch.object(w.signal, "SIGKILL", 9, create=True):
            w._terminate_exec(leader_child, None)
        self.assertEqual(t_signals[0], (4242, 15))
        self.assertIn((4242, 0), t_signals)
        self.assertEqual(t_signals[-1], (4242, 9))

        # #2: stuck daemon reader must not have pipe.close() called on the main thread.
        gate = threading.Event()
        self.stack.callback(gate.set)
        stuck_out, ok_err = _FakePipe(gate), _FakePipe()
        stuck_child = _FakePopen(stdout_pipe=stuck_out, stderr_pipe=ok_err)
        with patch.object(w, "_spawn_exec", return_value=(stuck_child, None)), \
                patch.object(w, "_terminate_exec"):
            st, _ = _decode_task_reply(worker.task(_exec_job({"argv": ["echo", "stuck"]})))
        self.assertEqual(st, 200)
        self.assertFalse(stuck_out.closed)
        self.assertTrue(ok_err.closed)
        gate.set()

    def test_reader_start_failure_terminates_child_and_closes_job(self):
        hub, srv = self.make_hub()
        inv = self.create_invite(srv.server_port, endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()

        for fail_on in (1, 2):
            with self.subTest(fail_on=fail_on):
                out_pipe, err_pipe = Mock(), Mock()
                out_pipe.read.return_value = b""
                err_pipe.read.return_value = b""
                child = Mock()
                child.stdout, child.stderr = out_pipe, err_pipe
                child.poll.return_value = None
                job_handle = object()
                real_start = threading.Thread.start
                calls = [0]

                def flaky_start(thread_self):
                    calls[0] += 1
                    if calls[0] == fail_on:
                        raise RuntimeError("thread limit")
                    return real_start(thread_self)

                with patch.object(w, "_spawn_exec", return_value=(child, job_handle)), \
                        patch.object(w, "_win_job_terminate", create=True) as kill_job, \
                        patch.object(threading.Thread, "start", flaky_start):
                    with self.assertRaisesRegex(RuntimeError, "thread limit"):
                        worker.task(_exec_job({"argv": ["echo", "boom"]}))
                kill_job.assert_called_once_with(job_handle)
                child.terminate.assert_called_once()
                out_pipe.close.assert_called_once()
                err_pipe.close.assert_called_once()

    def test_exec_preserves_omitted_timeout_and_enforces_encoded_limit(self):
        hub, srv = self.make_hub()
        inv = self.create_invite(srv.server_port, endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()
        node = hub.ephemeral.get(worker.node_id)

        # #13: 2,725 \u0001 escapes -> 16,370 B without timeout_seconds (16,391 B if Hub injected default).
        raw = json.dumps({"argv": ["echo", "\x01" * 2725]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertEqual(len(raw), 16370)
        captured = {}
        orig_submit = hub.ephemeral.submit

        def spy_submit(target_node, kind, headers, encoded, **opts):
            captured["encoded"] = encoded
            captured["opts"] = opts
            return (200, {"Content-Type": "application/json"}, b'{"ok":true}')

        with patch.object(hub.ephemeral, "submit", side_effect=spy_submit):
            st, _, _ = hub.ephemeral.exec_command(worker.node_id, raw)
        self.assertEqual(st, 200)
        self.assertEqual(len(captured["encoded"]), 16370)
        self.assertLessEqual(len(captured["encoded"]), w.EXEC_REQUEST_LIMIT)
        self.assertNotIn(b"timeout_seconds", captured["encoded"])
        self.assertEqual(captured["opts"]["execution_timeout"], 40)
        # Worker accepts the exact forwarded payload with default timeout 30.
        decoded = w._binary(base64.b64encode(captured["encoded"]).decode("ascii"), w.EXEC_REQUEST_LIMIT)
        self.assertEqual(w.validate_exec_request(w._object(decoded))[1], 30)

        # If re-encoded body exceeds EXEC_REQUEST_LIMIT, reject before enqueueing.
        with patch("hyperade_hub_gateway.ephemeral.encode_json", return_value=b"x" * (w.EXEC_REQUEST_LIMIT + 1)), \
                patch.object(hub.ephemeral, "submit", side_effect=orig_submit) as submit_mock:
            with self.assertRaises(AdapterError) as raised:
                hub.ephemeral.exec_command(worker.node_id, b'{"argv":["echo","hi"]}')
        self.assertEqual((raised.exception.status, raised.exception.code), (413, "payload_too_large"))
        submit_mock.assert_not_called()
        self.assertEqual(len(node.queue), 0)

    def test_disconnect_and_stop_block_exec_before_spawn_and_lock_covers_spawn(self):
        hub, srv = self.make_hub()
        ep = f"http://127.0.0.1:{srv.server_port}"

        for mode, expected in (("disconnect", (403, {"error": "commands_not_allowed"})),
                               ("stop", (503, {"error": "worker_stopping"}))):
            with self.subTest(mode=mode):
                inv = self.create_invite(srv.server_port, endpoint_url=ep, allow_commands=True)
                worker = self.make_worker(srv.server_port, inv, allow_commands=True)
                worker.connect()
                entered, release = threading.Event(), threading.Event()
                self.stack.callback(release.set)
                orig_validate = w.validate_exec_request

                def pause_validate(data):
                    res = orig_validate(data)
                    entered.set()
                    release.wait(5)
                    return res

                outcome = {}
                with patch.object(w, "validate_exec_request", side_effect=pause_validate), \
                        patch.object(w, "_spawn_exec", side_effect=AssertionError("must not spawn")) as spawn_mock:
                    runner = threading.Thread(
                        target=lambda: outcome.setdefault("reply", worker.task(_exec_job({"argv": ["echo", "no"]}))),
                        daemon=True,
                    )
                    runner.start()
                    self.assertTrue(entered.wait(3))
                    if mode == "disconnect":
                        worker.disconnect()
                    else:
                        worker.stop()
                    release.set()
                    runner.join(timeout=5)
                self.assertFalse(runner.is_alive())
                self.assertEqual(_decode_task_reply(outcome["reply"]), expected)
                spawn_mock.assert_not_called()

        # _session_lock stays held across _spawn_exec so disconnect() cannot interleave.
        inv = self.create_invite(srv.server_port, endpoint_url=ep, allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        worker.connect()
        sid_before = worker.sid
        spawn_entered, release_spawn = threading.Event(), threading.Event()
        self.stack.callback(release_spawn.set)
        observed = {}

        def hold_spawn(_argv, _env):
            observed["locked"] = worker._session_lock.locked()
            observed["sid"] = worker.sid
            spawn_entered.set()
            release_spawn.wait(5)
            raise FileNotFoundError("stop after boundary check")

        with patch.object(w, "_spawn_exec", side_effect=hold_spawn):
            runner = threading.Thread(target=worker.task, args=(_exec_job({"argv": ["missing"]}),), daemon=True)
            runner.start()
            self.assertTrue(spawn_entered.wait(3))
            self.assertTrue(worker._session_lock.locked())
            disc = threading.Thread(target=worker.disconnect, daemon=True)
            stopper_done = threading.Event()
            def _stop():
                worker.stop()
                stopper_done.set()
            stopper = threading.Thread(target=_stop, daemon=True)
            disc.start()
            stopper.start()
            self.assertTrue(worker.stopping.wait(3))
            self.assertEqual(worker.sid, sid_before)
            self.assertFalse(stopper_done.is_set())
            release_spawn.set()
            runner.join(timeout=5)
            disc.join(timeout=5)
            stopper.join(timeout=5)
        self.assertEqual(observed, {"locked": True, "sid": sid_before})
        self.assertFalse(runner.is_alive())
        self.assertFalse(disc.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertTrue(stopper_done.is_set())
        self.assertIsNone(worker.sid)
        self.assertFalse(worker._session_exec)

    def test_disconnect_during_inflight_connect_prevents_restoring_authorization(self):
        hub, srv = self.make_hub()
        inv = self.create_invite(srv.server_port, endpoint_url=f"http://127.0.0.1:{srv.server_port}",
                                 allow_commands=True)
        worker = self.make_worker(srv.server_port, inv, allow_commands=True)
        entered, release = threading.Event(), threading.Event()
        self.stack.callback(release.set)
        orig_post = worker._post

        def pause_connect(op, data, **opts):
            resp = orig_post(op, data, **opts)
            if op == "connect":
                entered.set()
                release.wait(5)
            return resp

        err = {}

        def do_connect():
            try:
                worker.connect()
            except ValueError as exc:
                err["msg"] = str(exc)

        with patch.object(worker, "_post", side_effect=pause_connect):
            connector = threading.Thread(target=do_connect, daemon=True)
            connector.start()
            self.assertTrue(entered.wait(3))
            with self.assertRaisesRegex(ValueError, "cannot connect twice"):
                worker.connect()
            worker.disconnect()
            release.set()
            connector.join(timeout=5)
        self.assertFalse(connector.is_alive())
        self.assertEqual(err.get("msg"), "Worker disconnected")
        self.assertIsNone(worker.sid)
        self.assertIsNone(worker.key)
        self.assertFalse(worker._session_exec)
        self.assertFalse(worker._connecting)
        with patch.object(w, "_spawn_exec", side_effect=AssertionError("must not spawn")):
            self.assertEqual(_decode_task_reply(worker.task(_exec_job({"argv": ["echo", "no"]}))),
                             (403, {"error": "commands_not_allowed"}))


if __name__ == "__main__":
    unittest.main()
