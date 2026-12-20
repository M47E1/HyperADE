import base64
import errno
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hyperade_ephemeral_worker import worker_path, worker_sha256, worker_source_bytes
from hyperade_ephemeral_worker import worker as w


class StandaloneTests(unittest.TestCase):
    def test_source_artifact_and_no_site_packages(self):
        code = worker_source_bytes()
        self.assertEqual(worker_sha256(), hashlib.sha256(code).hexdigest())
        self.assertEqual(worker_path().read_bytes(), code)
        process = subprocess.run([sys.executable, "-I", "-B", "-S", str(worker_path()), "--help"],
                                 capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn(b"--openai-port", process.stdout)
        namespace = {}
        exec(compile(code, "worker.py", "exec"), namespace)
        self.assertIn("Worker", namespace)

    def test_ttl_exits_process_even_with_a_stalled_poll_resolver(self):
        script = """
import runpy, socket, sys, threading, time
mod = runpy.run_path(sys.argv[1])
key = mod["_key_text"](mod["public_key"](bytes(32)))
worker = mod["Worker"]("http://127.0.0.1:10000", "00" * 32, "hub", key)
worker.sid, worker.key = "a" * 32, bytes(32)
worker.telemetry = lambda: {}
def stall(*args, **kwargs):
    if not worker.sid:
        raise OSError("disconnect offline")
    worker._session_deadline = time.monotonic()
    threading.Event().wait(30)
    return []
socket.getaddrinfo = stall
worker.run()
assert worker.stopping.is_set() and worker.sid is None and worker.key is None
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", script, str(worker_path())],
                                capture_output=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rfc8032_key_and_signature(self):
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        public = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        signature = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                                  "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertEqual(w.public_key(seed), public)
        self.assertEqual(w._sign(seed, public, b""), signature)
        self.assertTrue(w._verify(public, b"", signature))
        self.assertFalse(w._verify(public, b"changed", signature))

    def test_rfc7748_and_rfc5869_vectors(self):
        bl = bytes.fromhex
        private = bl("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
        self.assertEqual(w.x25519(private).hex(), "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a")
        peer = bl("de9edb7d7b7dc1b4d35b61c2ece435373f8343c85b78674dadfc7e146f882b4f")
        self.assertEqual(w.shared_secret(private, peer).hex(),
                         "4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742")
        with self.assertRaises(ValueError):
            w.shared_secret(private, bytes(32))
        self.assertEqual(w.hkdf_sha256(b"\x0b" * 22, salt=bytes(range(13)), info=bytes(range(240, 250)),
                                       length=42).hex(),
                         "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865")


class WorkerTests(unittest.TestCase):
    def worker(self, **opts):
        return w.Worker("http://127.0.0.1:10000", "00" * 32, "hub", w._key_text(w.public_key(bytes(32))), **opts)

    def connect(self, worker, scopes):
        info = dict(node_id=worker.node_id, session_id="a" * 32, scopes=scopes,
                    server_hello={"ttl_seconds": 60})
        with (patch.object(worker, "_post", return_value=info),
              patch.object(w, "finish_hello", return_value=(info["session_id"], bytes(32)))):
            return worker.connect()

    def test_compute_only_never_touches_default_drop_directory(self):
        worker = self.worker(probe=lambda: {})
        with (patch.object(w, "_default_drop_dir", side_effect=PermissionError) as default,
              patch.object(w, "Drop") as drop, patch.object(worker, "_http"),
              patch.object(worker, "_local", return_value=(200, {}, b'{"data":[]}'))):
            self.connect(worker, ["compute"])
            self.assertTrue(worker.telemetry()["openai_proxy_ready"])
            self.assertFalse(worker.telemetry()["drop_enabled"])
            job = dict(task_id="00" * 16, kind="drop_recent", headers={}, body_b64="")
            self.assertEqual(worker.task(job)["status"], 404)
            worker.disconnect()
        default.assert_not_called()
        drop.assert_not_called()

    def test_drop_failure_disconnects_verified_session_without_fallback(self):
        worker = self.worker()
        with (patch.object(w, "_default_drop_dir", side_effect=PermissionError),
              patch.object(worker, "_http") as http, self.assertRaises(PermissionError)):
            self.connect(worker, ["compute", "drop"])
        self.assertEqual(http.call_args.args[1], w.API + "disconnect")
        self.assertIsNone(worker.sid)
        self.assertIsNone(worker.drop)

    def test_session_ttl_stops_retries_and_rejects_late_poll_results(self):
        for outcome in ("late", "offline"):
            worker = self.worker(allow_commands=True)

            def expire(**_):
                self.assertTrue(worker._session_exec)
                self.assertFalse(worker._stopped())
                now.return_value = 160
                if outcome == "offline":
                    raise OSError("offline")
                return {"task": {"kind": "exec"}}

            with (self.subTest(outcome=outcome), patch.object(w.time, "monotonic", return_value=100) as now,
                  patch.object(w, "_default_drop_dir", return_value="default") as default,
                  patch.object(w, "Drop") as drop, patch.object(worker, "telemetry", return_value={}),
                  patch.object(worker, "poll_once", side_effect=expire) as poll,
                  patch.object(worker, "task", side_effect=AssertionError("expired work")),
                  patch.object(worker.stopping, "wait", side_effect=AssertionError("expired retry")),
                  patch.object(worker, "_http") as http):
                self.connect(worker, ["compute", "drop", "exec"])
                default.assert_called_once_with()
                drop.assert_called_once_with("default", worker.node_id)
                now.return_value = 159
                worker.run()
                poll.assert_called_once()
                self.assertTrue(worker.stopping.is_set())
                self.assertEqual(http.call_args.args[1], w.API + "disconnect")
                self.assertEqual(http.call_args.kwargs["timeout"], 0.5)
                drop.return_value.close.assert_called_once()
                self.assertIsNone(worker.sid)
                self.assertIsNone(worker.key)
                self.assertFalse(worker._session_exec)

    def test_loopback_only_probe_and_compute(self):
        worker = self.worker(openai_port=9090, probe=lambda: {"gpu_name": "GPU", "vram_used_mb": 42})
        response = MagicMock(status=200, length=None)
        response.getheader.return_value = "application/json; charset=utf-8"
        response.__enter__.return_value = response
        response.read1.side_effect = [b'{"data":[{"id":"tiny"}]}', b"", b"{}", b""]
        with patch.object(w.http.client, "HTTPConnection") as http:
            conn = http.return_value
            conn.getresponse.return_value = response
            self.assertEqual(worker.telemetry()["model_id"], "tiny")
            self.assertEqual(conn.request.call_args.args[:3], ("GET", "/v1/models", None))
            result = worker.task(dict(task_id="00" * 16, kind="compute_chat", body_b64=w._encoded(b"{}"),
                                      headers={"Host": "external.invalid", "Authorization": "do-not-forward"}))
            self.assertEqual(result["status"], 200)
            self.assertEqual(conn.request.call_args.args[:3], ("POST", "/v1/chat/completions", b"{}"))
            self.assertNotIn("Authorization", conn.request.call_args.args[3])
            self.assertNotIn("Host", conn.request.call_args.args[3])
            for args in http.call_args_list:
                self.assertEqual(args.args, ("127.0.0.1", 9090))
            count = http.call_count
            self.assertEqual(worker.task(dict(task_id="00" * 16, kind="compute_files",
                                              headers={}, body_b64=""))["status"], 404)
            self.assertEqual(http.call_count, count)
        for port in (True, "9000", 0, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                self.worker(openai_port=port)

    def test_stop_disconnects_and_forgets_session(self):
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)
        worker.drop = MagicMock()
        drop = worker.drop
        with patch.object(worker, "telemetry", return_value={}), patch.object(worker, "_http") as http:
            def poll_then_stop(method, path, raw, headers, **_):
                self.assertEqual(headers["X-HyperADE-Session-Id"], "a" * 32)
                self.assertTrue(headers["X-HyperADE-MAC"].startswith("hmac-sha256:"))
                if path.endswith("/poll"):
                    worker.stop()
                    return {"task": None}
                self.assertEqual(json.loads(raw), {})
                return {"ok": True}
            http.side_effect = poll_then_stop
            worker.run()
            self.assertEqual([call.args[1] for call in http.call_args_list], [w.API + "poll", w.API + "disconnect"])
        drop.close.assert_called_once()
        self.assertIsNone(worker.key)

    def test_signals_during_retry_wait_only_set_a_flag(self):
        for sig in (w.signal.SIGINT, w.signal.SIGTERM):
            worker = self.worker()
            worker.sid, worker.key = "a" * 32, bytes(32)
            worker.drop = drop = MagicMock()
            handlers = {}

            def register(number, handler):
                handlers[number] = handler
                return w.signal.SIG_DFL

            def interrupted(interval):
                self.assertLessEqual(interval, 0.1)
                handlers[sig](sig, None)
                set_event.assert_not_called()
                self.assertFalse(worker.stopping.is_set())

            with (self.subTest(sig=sig), patch.object(w.signal, "signal", side_effect=register),
                  patch.object(worker.stopping, "set", wraps=worker.stopping.set) as set_event,
                  patch.object(worker.stopping, "wait", side_effect=interrupted) as wait,
                  patch.object(worker, "telemetry", return_value={}),
                  patch.object(worker, "poll_once", side_effect=OSError) as poll,
                  patch.object(worker, "_http") as http):
                worker.run()
            self.assertTrue(worker.stopping.is_set())
            set_event.assert_called_once()
            wait.assert_called_once()
            self.assertEqual(poll.call_count, 1)
            self.assertLessEqual(poll.call_args.kwargs["wait_seconds"], 1)
            self.assertEqual(http.call_args.args[1], w.API + "disconnect")
            drop.close.assert_called_once()
            self.assertEqual(handlers[sig], w.signal.SIG_DFL)

    def test_signal_during_poll_prevents_dispatch_of_returned_work(self):
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)

        def poll(**_):
            worker._on_signal(w.signal.SIGTERM, None)
            return {"task": {"kind": "exec"}}

        with (patch.object(worker, "telemetry", return_value={}),
              patch.object(worker, "poll_once", side_effect=poll),
              patch.object(worker, "task", side_effect=AssertionError("work after stop")),
              patch.object(worker, "_http")):
            worker.run()
        self.assertTrue(worker.stopping.is_set())
        self.assertIsNone(worker.sid)

    def test_signal_interrupts_real_poll_stalled_before_response_headers(self):
        disconnected, cancelled = Event(), Event()
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)
        worker.drop = drop = MagicMock()
        signals = []

        class StalledHub(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == w.API + "poll":
                    time.sleep(0.15)
                    signals.append(time.monotonic())
                    worker._on_signal(w.signal.SIGTERM, None)
                    self.connection.settimeout(4)
                    try:
                        if not self.connection.recv(1):
                            cancelled.set()
                    except ConnectionResetError:
                        cancelled.set()
                    except TimeoutError:
                        pass
                elif self.path == w.API + "disconnect":
                    disconnected.set()
                    self.send_response_only(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")

        with ThreadingHTTPServer(("127.0.0.1", 0), StalledHub) as server:
            worker.endpoint = w.urlsplit(f"http://127.0.0.1:{server.server_port}")
            thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                with patch.object(worker, "telemetry", return_value={}):
                    worker.run()
                self.assertLess(time.monotonic() - signals[0], 1.5)
                self.assertTrue(cancelled.wait(1))
                self.assertTrue(disconnected.is_set())
                self.assertTrue(worker.stopping.is_set())
                self.assertIsNone(worker.sid)
                drop.close.assert_called_once()
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def test_signal_interrupts_tcp_connect_for_poll_and_reply(self):
        for op in ("poll", "reply"):
            worker = self.worker()
            worker.sid, worker.key = "a" * 32, bytes(32)
            worker.drop = drop = MagicMock()
            sock = MagicMock()
            address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 10000))
            connecting, closed = [], []

            def pending(target):
                connecting.append(current_thread())
                return errno.EWOULDBLOCK

            def stall(read, write, error, timeout):
                self.assertEqual((read, write, error), ([], [sock], [sock]))
                self.assertLessEqual(timeout, 0.1)
                worker._on_signal(w.signal.SIGTERM, None)
                worker.stopping.wait(timeout)
                return [], [], []

            sock.connect_ex.side_effect = pending
            sock.close.side_effect = lambda: closed.append(current_thread())
            if op == "reply":
                worker.poll_once = MagicMock(return_value={"task": {}})
                worker.task = MagicMock(return_value={"status": 200})
            with (self.subTest(op=op), patch.object(worker, "telemetry", return_value={}),
                  patch.object(socket, "getaddrinfo", side_effect=([address], [])),
                  patch.object(socket, "socket", return_value=sock),
                  patch.object(w.select, "select", side_effect=stall) as select):
                start = time.monotonic()
                worker.run()
                self.assertLess(time.monotonic() - start, 1.5)
                sock.setblocking.assert_called_once_with(False)
                sock.connect_ex.assert_called_once_with(address[-1])
                self.assertTrue(select.called)
                sock.connect.assert_not_called()
                sock.shutdown.assert_not_called()
                sock.dup.assert_not_called()
                sock.close.assert_called_once_with()
                self.assertEqual(closed, connecting)
                self.assertNotIn(current_thread(), closed)
                self.assertTrue(worker.stopping.is_set())
                self.assertIsNone(worker.sid)
                drop.close.assert_called_once()

    def test_signal_interrupts_connected_write_for_poll_and_reply(self):
        for op in ("poll", "reply"):
            worker = self.worker()
            worker.sid, worker.key = "a" * 32, bytes(32)
            worker.drop = drop = MagicMock()
            interrupted = Event()
            sock = MagicMock()
            sock.shutdown.side_effect = lambda *_: interrupted.set()
            address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 10000))

            def stall(*_):
                worker._on_signal(w.signal.SIGTERM, None)
                if not interrupted.wait(4):
                    raise TimeoutError()
                raise ConnectionAbortedError()

            sock.connect_ex.return_value = 0
            sock.dup.return_value.sendall.side_effect = stall
            if op == "reply":
                worker.poll_once = MagicMock(return_value={"task": {}})
                worker.task = MagicMock(return_value={"status": 200})
            with (self.subTest(op=op), patch.object(worker, "telemetry", return_value={}),
                  patch.object(socket, "getaddrinfo", side_effect=([address], [])),
                  patch.object(socket, "socket", return_value=sock)):
                start = time.monotonic()
                worker.run()
                self.assertLess(time.monotonic() - start, 1.5)
                sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
                sock.close.assert_called_once_with()
                sock.dup.return_value.close.assert_called_once_with()
                self.assertTrue(worker.stopping.is_set())
                self.assertIsNone(worker.sid)
                drop.close.assert_called_once()

    def test_timed_out_dns_stays_bounded_and_never_sends_late_requests(self):
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)
        worker.drop = drop = MagicMock()
        first, release = Event(), Event()
        resolvers = []

        def resolve(*args, **kwargs):
            resolvers.append(current_thread())
            if len(resolvers) == 3:
                worker._on_signal(w.signal.SIGTERM, None)
            (first if len(resolvers) == 1 else release).wait(5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 10000))]

        with (patch.object(socket, "getaddrinfo", side_effect=resolve),
              patch.object(socket, "socket") as create_socket,
              patch.object(w.http.client.HTTPConnection, "request") as send,
              patch.object(worker, "telemetry", return_value={}),
              patch.object(worker.stopping, "wait", side_effect=AssertionError("unexpected retry")),
              patch.object(w.threading, "Thread", wraps=Thread) as spawn):
            try:
                for _ in range(8):
                    with self.assertRaises(TimeoutError):
                        worker._post("poll", {}, timeout=0.1)
                self.assertEqual(spawn.call_count, 2)
                self.assertEqual(len(resolvers), 2)
                self.assertTrue(all(thread.is_alive() for thread in resolvers))
                # One stale resolution finishes before any stop signal. Its slot
                # must become available without ever starting the expired request.
                first.set()
                resolvers[0].join(timeout=1)
                self.assertFalse(resolvers[0].is_alive())
                create_socket.assert_not_called()
                send.assert_not_called()
                start = time.monotonic()
                worker.run()
                self.assertLess(time.monotonic() - start, 1.5)
                self.assertTrue(worker.stopping.is_set())
                self.assertEqual(spawn.call_count, 3)
                self.assertEqual(sum(thread.is_alive() for thread in resolvers), 2)
                drop.close.assert_called_once()
            finally:
                first.set()
                release.set()
                for thread in resolvers:
                    thread.join(timeout=1)
            self.assertFalse(any(thread.is_alive() for thread in resolvers))
            create_socket.assert_not_called()
            send.assert_not_called()

    def test_disconnect_thread_start_failure_cannot_skip_local_cleanup_or_signal_restore(self):
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)
        worker.drop = drop = MagicMock()
        worker.stop()  # Only the final disconnect needs a network thread.
        previous = {sig: w.signal.getsignal(sig) for sig in (w.signal.SIGINT, w.signal.SIGTERM)}
        with patch.object(Thread, "start", side_effect=RuntimeError("can't start new thread")) as start:
            worker.run()
        start.assert_called_once_with()
        drop.close.assert_called_once_with()
        self.assertIsNone(worker.drop)
        self.assertIsNone(worker.sid)
        self.assertIsNone(worker.key)
        for sig, handler in previous.items():
            self.assertEqual(w.signal.getsignal(sig), handler)
        self.assertTrue(worker._http_slots.acquire(blocking=False))
        self.assertTrue(worker._http_slots.acquire(blocking=False))

    def test_signal_interrupts_real_tls_handshake_before_worker_authentication(self):
        worker = self.worker()
        worker.drop = drop = MagicMock()
        hello, stopped = Event(), Event()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(4)
            worker.endpoint = w.urlsplit(f"https://127.0.0.1:{listener.getsockname()[1]}")

            def stall_tls():
                with listener.accept()[0] as peer:
                    peer.settimeout(4)
                    if peer.recv(1) == b"\x16":  # TLS handshake record; deliberately no ServerHello.
                        hello.set()
                        worker._on_signal(w.signal.SIGINT, None)
                        try:
                            while peer.recv(4096):
                                pass
                        except ConnectionResetError:
                            pass
                        stopped.set()

            thread = Thread(target=stall_tls, daemon=True)
            thread.start()
            start = time.monotonic()
            worker.run()
            self.assertTrue(hello.is_set())
            self.assertTrue(stopped.wait(1))
            self.assertLess(time.monotonic() - start, 2)
            thread.join(timeout=1)
        self.assertFalse(worker._connecting)
        self.assertTrue(worker.stopping.is_set())
        self.assertIsNone(worker.sid)
        drop.close.assert_called_once()

    def test_missing_gpu_probe_is_safe(self):
        with patch.object(w.subprocess, "run", side_effect=FileNotFoundError) as run:
            self.assertEqual(w.gpu_probe(), {})
        self.assertEqual(run.call_args.args[0], [
            "nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"])
        self.assertIs(run.call_args.kwargs["shell"], False)

    def test_reply_reuses_result_after_backpressure_and_keeps_polling(self):
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)
        jobs = [{"task_id": task_id} for task_id in ("late", "recovered", "abandoned", "next")]
        results = [dict(job, body_b64="e30=") for job in jobs]
        replies = iter((404, 429, 503, 200, 429, 503, 503, 429, 200))
        seen = []

        def poll(**_):
            if not pending:
                worker.stop()
                return {"task": None}
            return {"task": pending.pop(0)}

        def post(op, data, **_):
            if op == "disconnect":
                return {"ok": True}
            self.assertEqual(op, "reply")
            seen.append(data)
            status = next(replies)
            if status != 200:
                raise w.TunnelRejected(status)
            return {"ok": True}

        pending = jobs.copy()
        with patch.object(worker, "telemetry", return_value={}), patch.object(worker, "_post", side_effect=post), \
                patch.object(worker, "poll_once", side_effect=poll), patch.object(worker.stopping, "wait", return_value=False), \
                patch.object(worker, "task", side_effect=results) as execute:
            worker.run()
        self.assertEqual([call.args[0] for call in execute.call_args_list], jobs)
        for actual, index in zip(seen, (0, 1, 1, 1, 2, 2, 2, 2, 3), strict=True):
            self.assertIs(actual, results[index])
        self.assertIsNone(worker.sid)

    def test_reply_401_exits_worker_and_retry_budget_is_bounded(self):
        worker = self.worker()
        worker.sid, worker.key = "a" * 32, bytes(32)
        result = {"task_id": "a" * 32}
        with patch.object(w.time, "monotonic", side_effect=(0, 0, w._REPLY_BUDGET)), \
                patch.object(worker, "_post", side_effect=w.TunnelRejected(429)) as post:
            self.assertIsNone(worker.send_reply(result))
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args.kwargs["timeout"], w._REPLY_BUDGET)

        def post(op, _data, **_):
            if op == "reply":
                raise w.TunnelRejected(401)
            self.assertEqual(op, "disconnect")

        with patch.object(worker, "telemetry", return_value={}), patch.object(worker, "_post", side_effect=post), \
                patch.object(worker, "poll_once", return_value={"task": result}) as poll, \
                patch.object(worker, "task", return_value=result):
            worker.run()
            poll.assert_called_once()
        self.assertIsNone(worker.sid)

    def test_gone_poll_is_terminal_even_before_the_local_deadline(self):
        worker = self.worker()
        self.connect(worker, ["compute"])
        with (patch.object(worker, "telemetry", return_value={}),
              patch.object(worker, "poll_once", side_effect=w.TunnelRejected(410)) as poll,
              patch.object(worker, "_wait", side_effect=AssertionError("expired retry")),
              patch.object(worker, "_http")):
            worker.run()
        poll.assert_called_once()
        self.assertIsNone(worker.sid)

    def test_compute_does_not_advertise_or_forward_streaming(self):
        self.assertEqual(w.compute_content_type("text/event-stream; charset=utf-8"), "application/octet-stream")
        self.assertEqual(w.compute_content_type("application/json; charset=utf-8"), "application/json")
        self.assertEqual(w.compute_content_type("text/plain"), "text/plain")
        with patch.object(w.http.client, "HTTPConnection") as connect:
            status, _, raw = self.worker()._local("compute_chat", b'{"stream":true}')
            self.assertEqual((status, json.loads(raw)), (400, {"error": "streaming_not_supported"}))
            connect.assert_not_called()


class DropDirectoryTests(unittest.TestCase):
    def test_default_non_colab_drop_dirs_are_distinct_and_private(self):
        with tempfile.TemporaryDirectory() as folder:
            mkdtemp = tempfile.mkdtemp
            with patch.object(Path, "is_dir", return_value=False), \
                    patch.object(w.tempfile, "mkdtemp", side_effect=lambda **kwargs: mkdtemp(dir=folder, **kwargs)):
                first, second = w._default_drop_dir(), w._default_drop_dir()
            self.assertNotEqual(first, second)
            for directory in (first, second):
                self.assertEqual(directory.parent, Path(os.path.realpath(folder)))
                self.assertTrue(directory.name.startswith("hyperade-drop-"))
                if os.name != "nt":
                    self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    @unittest.skipUnless(os.name == "posix", "POSIX directory ownership and mode")
    def test_rejects_other_owner_or_group_and_world_writable_drop_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "drop"
            root.mkdir(mode=0o700)
            accepted = w.Drop(root, "node")
            accepted.close()
            for mode in (0o720, 0o702):
                with self.subTest(mode=mode):
                    root.chmod(mode)
                    with self.assertRaises(PermissionError):
                        w.Drop(root, "node")
            root.chmod(0o700)
            with patch.object(w.os, "getuid", return_value=os.getuid() + 1):
                with self.assertRaises(PermissionError):
                    w.Drop(root, "node")

    def test_resolves_only_a_default_temp_directory(self):
        with patch.object(Path, "is_dir", return_value=False), \
                patch.object(w.tempfile, "mkdtemp", return_value="alias/drop-123") as mkdtemp, \
                patch.object(w.os.path, "realpath", return_value="canonical/drop-123") as realpath:
            self.assertEqual(w._default_drop_dir(), Path("canonical/drop-123"))
            mkdtemp.assert_called_once_with(prefix="hyperade-drop-")
            realpath.assert_called_once_with("alias/drop-123")
        worker = WorkerTests.worker(self, drop_dir="explicit/drop")
        with patch.object(w, "Drop") as store, patch.object(w.os.path, "realpath") as resolve, \
                patch.object(worker, "_post", side_effect=w.TunnelRejected(401)):
            with self.assertRaises(w.TunnelRejected):
                worker.connect()
            resolve.assert_not_called()
            store.assert_called_once_with("explicit/drop", worker.node_id)


class RecentTests(unittest.TestCase):
    def test_recent_serializes_unicode_as_utf8_and_truncates_by_encoded_size(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            names = [f"{'界' * 80}{i:02}.txt" for i in range(25)]
            for i, name in enumerate(names):
                path = root / name
                path.write_bytes(b"data")
                os.utime(path, (1_700_000_000 + i, 1_700_000_000 + i))
            drop = w.Drop.__new__(w.Drop)
            drop.directory = SimpleNamespace(scan_path=root, same_location=lambda: None,
                                             file_stat=lambda name: (root / name).lstat())
            status, _, raw = drop._recent()
            self.assertEqual(status, 200)
            self.assertLessEqual(len(raw), 14 * 1024)
            self.assertIn("界".encode("utf-8"), raw)
            self.assertNotIn(rb"\u754c", raw)
            self.assertEqual(len(json.loads(raw)["files"]), 25)

            # Lower the byte cap so the same valid filenames exercise the trim.
            with patch.object(w, "_RECENT_LIMIT", 1024):
                status, _, raw = drop._recent()
            self.assertEqual(status, 200)
            self.assertLessEqual(len(raw), 1024)
            payload = json.loads(raw)
            self.assertTrue(payload["truncated"])
            self.assertEqual([row["name"] for row in payload["files"]], list(reversed(names[-3:])))

    @unittest.skipUnless(os.name == "nt", "Windows directory metadata regression")
    def test_windows_recent_reads_fresh_link_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "regular.txt").write_bytes(b"test")
            (root / "original.txt").write_bytes(b"linked")
            (root / "second-name.txt").hardlink_to(root / "original.txt")
            drop = w.Drop.__new__(w.Drop)
            # This regression is about enumeration metadata, not opening the directory lease.
            drop.directory = SimpleNamespace(scan_path=root, same_location=lambda: None,
                                             file_stat=lambda name: (root / name).lstat())
            status, _, raw = drop._recent()
            self.assertEqual(status, 200)
            self.assertEqual([item["name"] for item in json.loads(raw)["files"]], ["regular.txt"])


class DropTests(unittest.TestCase):
    def setUp(self):
        self.outer = Path(self.enter_temp())
        self.root = self.outer / "drop"
        self.worker = WorkerTests.worker(self)
        self.worker.drop = w.Drop(self.root, self.worker.node_id)
        self.addCleanup(self.worker.drop.close)

    def enter_temp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return temp.name

    def task(self, kind, payload=b"", headers=None):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        result = self.worker.task(dict(task_id="ab" * 16, kind="drop_" + kind, headers=headers or {},
                                       body_b64=base64.b64encode(raw).decode()))
        return result["status"], base64.b64decode(result["body_b64"])

    def test_chunk_integrity_collision_read_and_cancel(self):
        for name in ("../outside", "a/b", "a\\b", "CON", "a.txt:other", "document.lnk", ".hyperade-drop-0.part"):
            with self.subTest(name=name):
                self.assertEqual(self.task("init", {"name": name, "size": 3})[0], 400)
        self.assertEqual(self.task("init", {"name": "big.bin", "size": w.FILE_LIMIT + 1})[0], 413)
        status, data = self.task("init", {"name": "final.txt", "size": 3})
        self.assertEqual(status, 201)
        sid = json.loads(data)["session_id"]
        args = {"session_id": sid}
        headers = dict(zip(w.DROP_HEADERS, (sid, "0", "0" * 64)))
        self.assertEqual(self.task("chunk", b"abc", headers)[0], 400)
        self.assertEqual(json.loads(self.task("status", args)[1])["received"], 0)
        headers[w.DROP_HEADERS[2]] = hashlib.sha256(b"abc").hexdigest()
        self.assertEqual(self.task("finish", args)[0], 409)
        self.assertEqual(self.task("chunk", b"abc", headers)[0], 200)
        self.assertEqual(self.task("chunk", b"abc", headers)[0], 409)
        self.assertEqual(self.task("finish", args)[0], 201)
        self.assertEqual((self.root / "final.txt").read_bytes(), b"abc")
        self.assertEqual(self.task("init", {"name": "final.txt", "size": 1})[0], 409)
        self.assertEqual(self.task("read", {"filename": "final.txt"}), (200, b"abc"))
        self.assertEqual(self.task("read", {"filename": "../outside"})[0], 400)
        self.assertEqual(json.loads(self.task("recent")[1])["files"][0]["name"], "final.txt")
        new = json.loads(self.task("init", {"name": "cancel.txt", "size": 1})[1])
        self.assertEqual(self.task("cancel", {"session_id": new["session_id"]})[0], 200)
        self.assertEqual([path.name for path in self.root.iterdir()], ["final.txt"])

    def test_no_overwrite_if_destination_appears_and_hard_links_blocked(self):
        _, session = self.task("init", {"name": "late.txt", "size": 1})
        sid = json.loads(session)["session_id"]
        headers = dict(zip(w.DROP_HEADERS, (sid, "0", hashlib.sha256(b"a").hexdigest())))
        self.assertEqual(self.task("chunk", b"a", headers)[0], 200)
        (self.root / "late.txt").write_bytes(b"existing")
        self.assertEqual(self.task("finish", {"session_id": sid})[0], 409)
        self.assertEqual((self.root / "late.txt").read_bytes(), b"existing")
        outside = self.outer / "outside.txt"
        outside.write_bytes(b"private")
        link = self.root / "linked.txt"
        link.hardlink_to(outside)
        self.assertNotEqual(self.task("read", {"filename": link.name})[0], 200)
        self.assertNotIn(link.name, [r["name"] for r in json.loads(self.task("recent")[1])["files"]])

    def test_symlink_is_not_followed_when_supported(self):
        outside = self.outer / "outside.txt"
        outside.write_bytes(b"private")
        link = self.root / "linked.txt"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation unavailable: {type(exc).__name__}")
        self.assertNotEqual(self.task("read", {"filename": link.name})[0], 200)
        self.assertEqual(self.task("init", {"name": link.name, "size": 1})[0], 409)
        self.assertNotIn(link.name, [row["name"] for row in json.loads(self.task("recent")[1])["files"]])
        self.assertEqual(outside.read_bytes(), b"private")

    def test_chunk_limit_enforced_before_writing(self):
        with patch.object(w, "CHUNK_LIMIT", 32):
            _, data = self.task("init", {"name": "file.txt", "size": 33})
            sid = json.loads(data)["session_id"]
            raw = b"x" * 33
            headers = dict(zip(w.DROP_HEADERS, (sid, "0", hashlib.sha256(raw).hexdigest())))
            self.assertNotIn(self.task("chunk", raw, headers)[0], (200, 201))
            self.assertEqual(json.loads(self.task("status", {"session_id": sid})[1])["received"], 0)


if __name__ == "__main__":
    unittest.main()
