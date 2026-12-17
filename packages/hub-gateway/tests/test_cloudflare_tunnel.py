import base64
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

from hyperade_adapter_base.probe import wait_probe
from hyperade_adapter_base.process import start_process_group
from hyperade_hub_gateway import cloudflare_tunnel as cf
from hyperade_hub_gateway.access import AccessVerifier, extract_access_jwt
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer, _SETUP_ROUTES
from hyperade_hub_gateway.setup import CLOUDFLARE_DEFAULTS, validate_setup
from hyperade_loopback_auth import HEADER_NONCE, HEADER_PROOF, HEADER_TOKEN
from hyperade_protocol.listeners import start_listener, stop_listener

_HOST = "mobile.example.test"
_ISSUER = "https://example.test"
_FIXTURE = json.loads(Path(__file__).with_name("rs256_vectors.json").read_bytes())
_JWT = _FIXTURE["tokens"]["valid"]
_LOCAL_TOKEN = "01" * 32
_ROOT = "/api/onboarding/cloudflare"
_NOW = 1700000060
_JWKS = {"keys": [_FIXTURE["key"]]}


def token_for(**fields):
    data = dict(t="9da8b547-a242-4ebe-9c80-1da431186e7c", a="test-account", s="dGVzdA==")
    return base64.b64encode(json.dumps(data | fields).encode()).decode()


def verifier(fetch, clock=lambda: _NOW, **kwargs):
    return AccessVerifier(enabled=True, issuer=_ISSUER, aud="aud-1", owner_email="owner@example.test",
                          fetcher=fetch, clock=clock, **kwargs)


def request(server, path, *, method="GET", host=_HOST, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    fields = {"Host": host} | (headers or {})
    if body is not None:
        fields["Content-Type"] = "application/json"
        body = json.dumps(body)
    try:
        conn.request(method, path, body, fields)
        with conn.getresponse() as response:
            return response.status, response.headers, response.read()
    finally:
        conn.close()


@contextmanager
def private_test_boundary(path, *, create=False):
    # Route/watchdog tests use temporary files without requiring the Windows ACL API.
    if create:
        path.mkdir(parents=True, exist_ok=True)
    yield


def install_storage_stubs(test):
    for module in ("cloudflare_tunnel", "setup"):
        base = "hyperade_hub_gateway." + module
        for name, impl in {
            "private_directory": private_test_boundary,
            "write_private": lambda path, data: path.write_bytes(data),
            "read_private": lambda path, **_: path.read_bytes(),
        }.items():
            patcher = patch(base + "." + name, impl)
            patcher.start()
            test.addCleanup(patcher.stop)


def wait_for(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return False


class AccessCacheTests(unittest.TestCase):
    def test_async_prewarm_populates_without_blocking(self):
        entered, release = Event(), Event()

        def fetch(_):
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            return _JWKS

        access = verifier(Mock(side_effect=fetch))
        try:
            access.prewarm()
            self.assertTrue(entered.wait(1))
            self.assertIsNone(access.last_success)
            with access.lock:
                flight = access.inflight
        finally:
            release.set()
        self.assertTrue(flight.wait(2))
        self.assertEqual(access.last_success, _NOW)
        self.assertTrue(access.verify(_JWT))

    def test_transport_grace_and_distinct_error_classes(self):
        cases = (OSError(), TimeoutError(), URLError(OSError()), http.client.RemoteDisconnected())
        denies = (HTTPError(_ISSUER, 503, "unavailable", {}, None), ssl.SSLError(),
                  URLError(ssl.SSLCertVerificationError()), ValueError("bad JSON"))
        for fault in cases + denies:
            with self.subTest(fault=type(fault).__name__):
                now = [_NOW]
                fetch = Mock(return_value=_JWKS)
                access = verifier(fetch, lambda: now[0], cache_ttl=1)
                self.assertTrue(access.verify(_JWT))
                fetch.side_effect = fault
                now[0] += 2
                self.assertEqual(access.verify(_JWT), fault in cases)
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(access.last_success, _NOW)
                self.assertIsNone(access._key("unknown"))
                for entry in ("expired", "wrong_email", "wrong_aud", "wrong_iss"):
                    self.assertFalse(access.verify(_FIXTURE["tokens"][entry]))
                head, body, sig = _JWT.split(".")
                self.assertFalse(access.verify(".".join((head, body, ("B" if sig[0] == "A" else "A") + sig[1:]))))

    def test_grace_is_from_last_success_and_rotation_replaces_keys(self):
        now = [_NOW]
        fetch = Mock(return_value=_JWKS)
        access = verifier(fetch, lambda: now[0], cache_ttl=1)
        self.assertTrue(access.verify(_JWT))
        fetch.side_effect = OSError()
        now[0] += 86400
        self.assertIsNotNone(access._key(_FIXTURE["key"]["kid"]))
        self.assertFalse(access.verify(_JWT))  # JWT expiry is independent of key grace.
        now[0] += 1
        self.assertIsNone(access._key(_FIXTURE["key"]["kid"]))
        fetch.side_effect = None
        fetch.return_value = {"keys": [dict(_FIXTURE["key"], kid="rotated")]}
        now[0] += 5
        self.assertIsNone(access._key(_FIXTURE["key"]["kid"]))
        self.assertEqual(set(access.keys), {"rotated"})
        self.assertEqual(access.expiry, now[0] + 1)
        self.assertEqual(access.last_success, now[0])

    def test_invalid_jwks_is_not_a_transport_failure(self):
        for bad in ({}, {"keys": None}, {"keys": [5]}, {"keys": [dict(_FIXTURE["key"], n="bad")]}):
            now = [_NOW]
            fetch = Mock(return_value=_JWKS)
            access = verifier(fetch, lambda: now[0], cache_ttl=1)
            self.assertTrue(access.verify(_JWT))
            fetch.return_value = bad
            now[0] += 2
            self.assertFalse(access.verify(_JWT))
            fetch.side_effect = TimeoutError
            now[0] += 6
            self.assertFalse(access.verify(_JWT))  # A later timeout does not undo a hard failure.

    def test_cookie_only_when_header_absent(self):
        cookie = f"other=1; CF_Authorization={_JWT}"
        self.assertEqual(extract_access_jwt(None, cookie), _JWT)
        for header in ("", "broken", " "):
            self.assertEqual(extract_access_jwt(header, cookie), header)
        self.assertIsNone(extract_access_jwt(None, "other=1"))


class IsolatedIngressTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        web = base / "web"
        web.mkdir()
        (web / "index.html").write_text("<!DOCTYPE html><title>Home</title>", encoding="utf-8")
        (web / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
        # The ingress test runs the real AssetCache and HTTP handler; only its
        # native filesystem confinement is outside this sandboxed test.
        with patch("hyperade_hub_gateway.assets.safe_read", lambda path, limit: path.read_bytes()):
            self.hub = Gateway(data_dir=base / "hub", demo=True, web_dist=web)
        self.primary = start_listener(GatewayServer(("127.0.0.1", 0), self.hub, token=_LOCAL_TOKEN))
        self.addCleanup(stop_listener, self.primary)
        self.tunnel = start_listener(self.primary.tunnel_listener(0, _HOST, verifier(Mock(return_value=_JWKS))))
        self.addCleanup(stop_listener, self.tunnel)
        self.headers = {"Cf-Access-Jwt-Assertion": _JWT}

    def test_real_rs256_protects_every_route_without_loopback_bypass(self):
        self.assertEqual(self.tunnel.server_address[0], "127.0.0.1")
        self.assertTrue(self.tunnel.borrowed)
        self.assertFalse(self.tunnel.verify_request(None, ("100.64.0.2", 1)))
        self.assertTrue(self.tunnel.verify_request(None, ("127.0.0.1", 1)))
        for path in ("/", "/icon.svg", "/api/health", "/api/events", "/api/mesh/state"):
            with self.subTest(path=path):
                self.assertEqual(request(self.tunnel, path)[0], 401)
        for path in ("/", "/icon.svg"):
            response = request(self.tunnel, path, headers=self.headers)
            self.assertEqual(response[0], 200)
            self.assertEqual(response[1]["Cache-Control"], "private, no-store")
        with patch.object(self.hub.log, "read", return_value=iter([b": ready\n\n"])):
            status, headers, body = request(self.tunnel, "/api/events", headers=self.headers)
            self.assertEqual((status, headers["Content-Type"], body), (200, "text/event-stream", b": ready\n\n"))
        status, headers, _ = request(self.tunnel, "/api/health", headers=self.headers | {HEADER_NONCE: "fixture"})
        self.assertEqual(status, 200)
        self.assertNotIn(HEADER_PROOF, headers)
        self.assertIn(HEADER_PROOF, request(self.primary, "/api/health", host="127.0.0.1",
                                           headers={HEADER_NONCE: "fixture"})[1])
        cookie = {"Cookie": f"CF_Authorization={_JWT}"}
        self.assertEqual(request(self.tunnel, "/", headers=cookie)[0], 200)
        for invalid in ("bad", "", _FIXTURE["tokens"]["expired"]):
            self.assertEqual(request(self.tunnel, "/", headers=cookie | {"Cf-Access-Jwt-Assertion": invalid})[0], 401)
        for host in ("127.0.0.1", "localhost", "wrong.example.test", _HOST + ":443"):
            self.assertEqual(request(self.tunnel, "/", host=host, headers=self.headers)[0], 403)
        for origin in ("http://" + _HOST, "https://wrong.example.test"):
            self.assertEqual(request(self.tunnel, "/", headers=self.headers | {"Origin": origin})[0], 403)
        self.assertEqual(request(self.tunnel, "/", headers=self.headers | {"Origin": "https://" + _HOST})[0], 200)
        self.assertEqual(request(self.tunnel, "/api/nodes/local/agents/setup", headers=self.headers)[0], 403)
        ticket = self.primary.browser.issue()
        session = self.primary.browser.claim(self.primary.browser.issue())
        self.assertEqual(request(self.tunnel, "/", headers={HEADER_TOKEN: _LOCAL_TOKEN})[0], 401)
        self.assertEqual(request(self.tunnel, "/", headers={"Cookie": f"hyperade_session={session}"})[0], 401)
        self.assertEqual(request(self.tunnel, "/?ticket=" + ticket)[0], 401)
        self.assertEqual(request(self.tunnel, "/?ticket=" + ticket, headers=self.headers)[0], 403)
        self.assertIsNotNone(self.primary.browser.claim(ticket))  # Tunnel never consumed it.
        for path, method in _SETUP_ROUTES.items():
            status, _, body = request(self.tunnel, path, method=method, headers=self.headers)
            self.assertEqual((status, json.loads(body)["error"]), (403, "local_setup_only"), path)
        for path in ("/api/browser/ticket", "/api/ephemeral/connect", "/api/ephemeral/worker"):
            self.assertEqual(request(self.tunnel, path, method="POST", headers=self.headers)[0], 403)

    def test_tunnel_mutual_pair_cannot_start_or_persist_host_node(self):
        host_setup = dict(self.hub._setup["host_node"])
        peer = {"tailscale_ip": "100.64.0.2", "port": 18090}
        with patch.object(self.hub, "demo_mode", False), patch.object(self.hub, "local", Mock(spec=EmbeddedNode)), \
                patch.object(self.hub, "_mutual_host") as start, patch.object(self.hub, "_save_setup") as save:
            status, _, body = request(self.tunnel, "/api/mesh/pair", method="POST", headers=self.headers,
                                      body={"mutual": True, "code": "123456", "peer": peer})
        self.assertEqual((status, json.loads(body)), (403, {"error": "local_setup_only"}))
        start.assert_not_called()
        save.assert_not_called()
        self.assertIsNone(self.hub._host_server)
        self.assertEqual(self.hub._setup["host_node"], host_setup)

    def test_mesh_local_setup_capability_uses_authorized_ingress_not_socket_address(self):
        with patch.object(self.hub, "demo_mode", False), patch.object(self.hub, "state", return_value={"nodes": []}):
            status, _, body = request(self.tunnel, "/api/mesh/state", headers=self.headers)
            self.assertEqual((status, json.loads(body)["local_setup"]), (200, False))
            status, _, body = request(self.primary, "/api/mesh/state", host="127.0.0.1",
                                      headers={HEADER_TOKEN: _LOCAL_TOKEN})
            self.assertEqual((status, json.loads(body)["local_setup"]), (200, True))

    def test_update_routes_require_primary_loopback_and_native_stage_token(self):
        check, apply = "/api/system/update/check", "/api/system/update/apply"
        local = {"host": f"127.0.0.1:{self.primary.server_port}"}
        token = {HEADER_TOKEN: _LOCAL_TOKEN}
        body = {"target_version": "1.2.3"}
        with patch.object(self.hub, "demo_mode", False), patch.object(self.hub, "state", return_value={"nodes": []}), \
                patch.object(self.hub.updater, "check", return_value={"status": "ok"}) as metadata, \
                patch.object(self.hub.updater, "prepare", return_value={"status": "ready_for_shell"}) as prepare:
            for path, method, payload in ((check, "GET", None), (apply, "POST", body)):
                self.assertEqual(request(self.tunnel, path, method=method, headers=self.headers, body=payload)[0], 403)
                for headers in ({"CF-Connecting-IP": "192.0.2.1"}, {"X-Forwarded-Proto": "https"},
                                {"Origin": "https://example.test"}):
                    self.assertEqual(request(self.primary, path, method=method, body=payload,
                                             headers=token | headers, **local)[0], 403)
            metadata.assert_not_called()
            prepare.assert_not_called()
            self.assertEqual(request(self.primary, check, **local)[0], 401)
            session = self.primary.browser.claim(self.primary.browser.issue())
            browser = {"Cookie": f"hyperade_session={session}"}
            self.assertEqual(request(self.primary, check + "?force=1", headers=browser, **local)[0], 200)
            self.assertTrue(metadata.call_args.kwargs["force"])
            self.assertEqual(request(self.primary, apply, method="POST", headers=browser, body=body, **local)[0], 403)
            self.assertEqual(request(self.primary, apply, method="POST", headers=token, body=body, **local)[0], 200)
            prepare.assert_called_once()
            self.assertTrue(json.loads(request(self.primary, "/api/mesh/state", headers=browser, **local)[2])["can_check_update"])
            self.assertFalse(json.loads(request(self.tunnel, "/api/mesh/state", headers=self.headers)[2])["can_check_update"])
        self.assertEqual(request(self.primary, check, headers=token, **local)[0], 403)  # Demo.

    def test_tunnel_event_stream_expires_without_emitting_queued_events_or_heartbeat(self):
        access = self.tunnel.tunnel_access
        exp = access.verify_exp(_JWT)
        self.assertIsNotNone(exp)
        now = _NOW
        access.clock = lambda: now
        self.hub.log.add({"type": "before-expiry"})
        conn = http.client.HTTPConnection("127.0.0.1", self.tunnel.server_port, timeout=2)
        try:
            conn.request("GET", "/api/events?since=0", headers={"Host": _HOST, **self.headers})
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.readline().startswith(b"id: "))
                self.assertIn(b"before-expiry", response.readline())
                self.assertEqual(response.readline(), b"\n")
                now = exp
                self.hub.log.add({"type": "after-expiry"})
                self.assertEqual(response.read(), b"")
        finally:
            conn.close()
        self.assertEqual(request(self.tunnel, "/api/events", headers=self.headers)[0], 401)

    def test_tunnel_idle_event_stream_wakes_at_expiry_without_a_new_event(self):
        access = self.tunnel.tunnel_access
        exp = access.verify_exp(_JWT)
        self.assertIsNotNone(exp)
        start = time.monotonic()
        access.clock = lambda: exp - .5 + (time.monotonic() - start)
        status, headers, body = request(self.tunnel, "/api/events", headers=self.headers)
        self.assertEqual((status, headers["Content-Type"], body), (200, "text/event-stream", b""))
        self.assertLess(time.monotonic() - start, 1.5)

    def test_only_the_top_level_queryless_home_can_return_from_access_login(self):
        cross = self.headers | {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                "Sec-Fetch-Dest": "document"}
        self.assertEqual(request(self.tunnel, "/", headers=cross)[0], 200)
        self.assertEqual(request(self.tunnel, "/", headers={k: v for k, v in cross.items()
                                                             if k != "Cf-Access-Jwt-Assertion"})[0], 401)
        for method, path in (("GET", "/api/mesh/state"), ("GET", "/?foo=1"), ("GET", "/?"),
                             ("GET", "/icon.svg"), ("POST", "/"), ("HEAD", "/")):
            self.assertEqual(request(self.tunnel, path, method=method, headers=cross)[0], 403, (method, path))
        for missing in ("Sec-Fetch-Mode", "Sec-Fetch-Dest"):
            self.assertEqual(request(self.tunnel, "/", headers={k: v for k, v in cross.items() if k != missing})[0], 403)
        self.assertEqual(request(self.tunnel, "/", headers=cross | {"Origin": "https://" + _HOST})[0], 403)


class TokenAndWatchdogTests(unittest.TestCase):
    def test_ready_probe_total_deadline_even_while_bytes_keep_arriving(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(3)
            stop, entered = Event(), Event()

            def trickle():
                with listener.accept()[0] as peer:
                    peer.settimeout(3)
                    if b"/ready" not in peer.recv(4096):
                        return
                    try:
                        peer.sendall(b"HTTP/1.1 200 OK\r\nX-Trickle: ")
                        entered.set()
                        while not stop.wait(.06):
                            peer.sendall(b"x")
                    except OSError:
                        pass

            worker = Thread(target=trickle, daemon=True)
            worker.start()
            try:
                start = time.monotonic()
                self.assertEqual(cf.ready_connections(listener.getsockname()[1]), 0)
                self.assertTrue(entered.is_set())
                self.assertGreater(time.monotonic() - start, 1.7)
                self.assertLess(time.monotonic() - start, 2.8)
            finally:
                stop.set()
                worker.join(3)

    def test_stop_interrupts_stalled_ready_and_joins_and_reaps(self):
        install_storage_stubs(self)
        for headers in (b"", b"HTTP/1.0 200 OK\r\nContent-Length: 80\r\n\r\n{"):
            with self.subTest(headers=bool(headers)), TemporaryDirectory() as tmp, socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(4)
                entered, release = Event(), Event()
                children = []

                def hang():
                    with listener.accept()[0] as peer:
                        peer.settimeout(3)
                        if b"/ready" in peer.recv(4096):
                            if headers:
                                peer.sendall(headers)
                            entered.set()
                            release.wait(5)

                def launch(spawn, argv, **kwargs):
                    child = start_process_group(spawn, [sys.executable, "-B", "-S", "-c",
                                                        "import time; time.sleep(30)"], **kwargs)
                    children.append(child)
                    return child

                fixture = Thread(target=hang, daemon=True)
                fixture.start()
                tunnel = cf.CloudflareTunnel(tmp, poll_interval=.03, addresses=lambda: (), launch=launch,
                                             detect=lambda: dict(found=True, path_hint="fixture", version=None,
                                                                 install_cmd="fixture"))
                tunnel.save_token(token_for())
                with patch.object(cf, "_metrics_port", return_value=listener.getsockname()[1]):
                    try:
                        tunnel.start()
                        self.assertTrue(entered.wait(4))
                        watch = tunnel._last
                        start = time.monotonic()
                        tunnel.stop()
                        self.assertLess(time.monotonic() - start, 1.5)
                        self.assertFalse(watch.worker.is_alive())
                        self.assertIsNotNone(children[0].poll())
                    finally:
                        tunnel.stop()
                        release.set()
                        fixture.join(4)

    def test_token_validation_never_echoes_inputs(self):
        raw = token_for()
        self.assertEqual(cf.validate_token(" \r\n" + raw)[0], raw)
        for bad in ("invalid-secret%", raw + "=", base64.b64encode(b"[]").decode(),
                    token_for(t="not-a-uuid"), token_for(a=""), token_for(s=4)):
            with self.assertRaisesRegex(ValueError, "^Invalid Cloudflare Tunnel token$") as raised:
                cf.validate_token(bad)
            self.assertNotIn(bad, str(raised.exception))

    def test_detect_uses_known_location_and_no_inherited_token_for_version_check(self):
        with TemporaryDirectory() as folder:
            executable = Path(folder) / "cloudflared.exe"
            executable.touch(mode=0o700)
            version = subprocess.CompletedProcess([], 0, b"cloudflared version 2026.11.2 (fixture)\n")
            with patch.object(cf, "find_cli", return_value=None) as finder, patch.object(
                    cf, "_cli_locations", return_value=[executable]), patch.object(
                    cf.subprocess, "run", return_value=version) as runner, patch.dict(
                    os.environ, {"TUNNEL_TOKEN": "synthetic", "TUNNEL_EDGE": "synthetic"}):
                result = cf.detect_cloudflared()
            finder.assert_called_once_with("cloudflared")
            self.assertTrue(result["found"])
            self.assertEqual(result["path_hint"], str(executable))
            self.assertEqual(result["version"], "2026.11.2")
            self.assertNotIn("TUNNEL_TOKEN", runner.call_args.kwargs["env"])
            self.assertEqual(runner.call_args.kwargs["timeout"], 3)

    def test_watchdog_rotates_and_reaps_real_subprocesses(self):
        install_storage_stubs(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        delays, calls, children, physical = [], [], [], ["192.0.2.4", "192.0.2.6"]
        four_healthy, make_unhealthy = Event(), Event()
        healthy = 0
        bad_delay, second_delay, last_delay = .07, .13, .19

        class WaitLog(Event):
            def wait(self, timeout=None):
                if timeout in (bad_delay, second_delay, last_delay):
                    delays.append(timeout)
                return super().wait(timeout)

        def launch(spawn, argv, **kwargs):
            index = len(calls)
            calls.append((argv, kwargs))
            port = argv[argv.index("--metrics") + 1].split(":")[1]
            script = (
                "import sys\n"
                "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
                "class Ready(BaseHTTPRequestHandler):\n"
                " def do_GET(self):\n"
                "  if self.path != '/ready': self.send_error(404); return\n"
                f"  self.send_response(200); self.end_headers(); self.wfile.write({json.dumps({'readyConnections': 0 if index == 0 else 3}).encode()!r})\n"
                " def log_message(self,*args): pass\n"
                "HTTPServer(('127.0.0.1', int(sys.argv[1])), Ready).serve_forever()\n"
            )
            command = [sys.executable, "-B", "-S", "-c", "raise SystemExit(9)" if index == 1 else script, port]
            proc = start_process_group(spawn, command, **kwargs)
            children.append(proc)
            return proc

        def probe(port):
            nonlocal healthy
            count = cf.ready_connections(port)
            if make_unhealthy.is_set():
                return 0
            if count:
                healthy += 1
                if healthy == 4:
                    four_healthy.set()
            return count

        tunnel = cf.CloudflareTunnel(temp.name, poll_interval=.075, backoff=(bad_delay, second_delay, last_delay),
                                   detect=Mock(return_value=dict(found=True, path_hint="cloudflared", version=None,
                                                                install_cmd="fixture")),
                                   addresses=lambda: tuple(physical), probe=probe, launch=launch)
        tunnel.save_token(token_for())
        make_watch = cf._Watch
        with patch.object(cf, "_Watch", lambda: make_watch(stop=WaitLog())), patch.dict(
                os.environ, {"TUNNEL_TOKEN": "synthetic-secret", "TUNNEL_EDGE": "synthetic-edge"}):
            tunnel.start()
        watch = tunnel._last
        try:
            self.assertTrue(four_healthy.wait(8))
            self.assertEqual(delays[:2], [bad_delay, second_delay])
            self.assertEqual(tunnel.status()["tier"], "unbound-fixed")
            self.assertTrue(wait_for(lambda: tunnel.status()["ready_connections"] == 3))
            make_unhealthy.set()
            self.assertTrue(wait_for(lambda: len(calls) >= 4))
            self.assertEqual(delays[:3], [bad_delay, second_delay, bad_delay])
            self.assertEqual(calls[0][0][calls[0][0].index("--edge-bind-address") + 1], physical[0])
            self.assertEqual(calls[1][0][calls[1][0].index("--edge-bind-address") + 1], physical[1])
            self.assertIn("--edge-bind-address=", calls[2][0])
            self.assertNotIn("--edge", calls[3][0])
            for argv, kwargs in calls:
                self.assertNotIn("--token", argv)
                self.assertIn("--token-file", argv)
                self.assertNotIn(token_for(), argv)
                self.assertFalse(any(key.startswith("TUNNEL_") for key in kwargs["env"]))
        finally:
            tunnel.stop()
            self.assertTrue(watch.done.wait(6))
        self.assertFalse(tunnel.status()["running"])
        self.assertTrue(all(child.poll() is not None for child in children))

    def test_drift_needs_two_identical_samples_and_stop_reaps_without_waiting_for_probe(self):
        install_storage_stubs(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        probe_busy, release, reaped = Event(), Event(), Event()
        initial, transient, new = ("192.0.2.4",), ("192.0.2.5",), ("192.0.2.6",)
        addresses = Mock(side_effect=[initial, transient, initial, new, new, new, new, new])
        launch = Mock(side_effect=lambda *args, **kwargs: Mock(poll=Mock(return_value=None)))

        def probe(_):
            if launch.call_count == 2:
                probe_busy.set()
                release.wait(4)
            return 3

        def reap(child, _):
            if launch.call_count == 2:
                reaped.set()

        tunnel = cf.CloudflareTunnel(temp.name, poll_interval=.03, backoff=(.01,),
                                   detect=lambda: dict(found=True, version=None, path_hint="cloudflared",
                                                       install_cmd="fixture"), addresses=addresses,
                                   probe=probe, launch=launch, reap=reap)
        tunnel.save_token(token_for())
        tunnel.start()
        watch = tunnel._last
        try:
            self.assertTrue(probe_busy.wait(5))
            self.assertEqual(addresses.call_count, 6)
            self.assertEqual(tunnel.status()["tier"], "unbound-fixed")
            self.assertEqual(tunnel.status()["last_error"], "physical_ipv4_changed")
            tunnel.stop()
            self.assertTrue(reaped.wait(1))
            self.assertFalse(watch.done.is_set())
        finally:
            tunnel.stop()
            release.set()
            self.assertTrue(watch.done.wait(2))


class CloudflareOnboardingTests(unittest.TestCase):
    def test_entering_demo_cancels_inflight_legacy_agent_setup(self):
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=2) as pool:
            hub = Gateway(data_dir=tmp, demo=True)
            entered, release = Event(), Event()

            def wait_for_handshake(*_, **__):
                entered.set()
                def wait(timeout):
                    if not release.wait(timeout):
                        raise FutureTimeout
                wait_probe(wait, 8)

            local = Mock(spec=EmbeddedNode)
            local.app = Mock(update_custom_acp=wait_for_handshake)
            local.close = Mock()
            with patch.object(hub, "demo_mode", False), patch.object(hub, "local", local), \
                    patch.object(hub, "_save_setup") as save:
                task = pool.submit(hub.setup_custom_acp, {})
                try:
                    self.assertTrue(entered.wait(2))
                    pool.submit(hub.toggle_demo, True).result(timeout=1.5)
                    with self.assertRaises(FutureTimeout):
                        task.result(timeout=1.5)
                    self.assertTrue(task.done(), "setup still waiting for the handshake timeout")
                    save.assert_not_called()
                finally:
                    release.set()
                    hub.close()

    def test_validate_setup_cloudflare_fields_and_defaults(self):
        self.assertEqual(validate_setup({})["cloudflare_tunnel"], CLOUDFLARE_DEFAULTS)
        for invalid in ({"port": True}, {"port": 1023}, {"port": 65536}, {"enabled": 1}, {"hostname": "localhost"},
                        {"issuer": "https://u@a.example"}, {"issuer": _ISSUER + "/"},
                        {"issuer": _ISSUER + "?"}, {"issuer": "http://example.test"},
                        {"aud": "a\n"}, {"owner_email": "x" * 321}, {"token": "never in setup"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_setup({"cloudflare_tunnel": invalid})

    def test_routes_start_restart_restore_stop_and_demo_guard(self):
        install_storage_stubs(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fetch = Mock(return_value=_JWKS)
        access_factory = lambda **kwargs: AccessVerifier(**kwargs, fetcher=fetch, clock=lambda: _NOW)
        path = "hyperade_hub_gateway.onboarding."
        for target, impl in (
            ("hyperade_hub_gateway.gateway.current", Mock(return_value=_LOCAL_TOKEN)),
            (path + "AccessVerifier", access_factory),
            (path + "CloudflareTunnel", lambda data: cf.CloudflareTunnel(
                data, detect=Mock(return_value=dict(found=True, version="2026.11.2", path_hint="cloudflared",
                                                   install_cmd="fixture")), addresses=lambda: (),
                launch=Mock(side_effect=OSError()))),
        ):
            patcher = patch(target, impl)
            patcher.start()
            self.addCleanup(patcher.stop)

        def primary():
            gateway = Gateway(data_dir=temp.name, local_node=UnavailableNode())
            server = start_listener(GatewayServer(("127.0.0.1", 0), gateway, token=_LOCAL_TOKEN))
            self.addCleanup(lambda: stop_listener(server) if not gateway.closed.is_set() else None)
            return gateway, server

        def call(server, suffix="", payload=None):
            status, _, raw = request(server, _ROOT + suffix, method="GET" if payload is None else "POST",
                                     host="127.0.0.1", headers={HEADER_TOKEN: _LOCAL_TOKEN}, body=payload)
            self.assertNotIn(token_for().encode(), raw)
            return status, json.loads(raw)

        hub, server = primary()
        status, initial = call(server)
        self.assertEqual(status, 200)
        self.assertFalse(initial["token_configured"])
        self.assertNotIn("svg", initial)
        self.assertEqual(call(server, "/toggle", {"enabled": True})[0], 409)
        self.assertEqual(call(server, "/rescan", {})[0], 200)
        self.assertEqual(call(server, "/config", {"token": "invalid-secret"}), (400, {
            "error": "invalid_setup", "message": "本机设置格式不正确。"}))
        port = cf._metrics_port()
        config = dict(hostname=_HOST, port=port, issuer=_ISSUER, aud="aud-1", owner_email="owner@example.test")
        status, saved = call(server, "/config", config | {"token": token_for()})
        self.assertEqual(status, 200)
        self.assertTrue(saved["token_configured"])
        self.assertNotIn("svg", saved)
        self.assertEqual(saved["tunnel_id_prefix"], "9da8b547")
        self.assertEqual(hub._cloudflare.token_path.read_text(), token_for())
        self.assertNotIn(token_for(), hub.setup_store.path.read_text(encoding="utf-8"))
        self.assertEqual(call(server, "/config", {"port": server.server_port, "start": True})[0], 409)
        status, enabled = call(server, "/toggle", {"enabled": True})
        self.assertEqual(status, 200)
        self.assertTrue(enabled["listener_running"])
        self.assertEqual(enabled["url"], f"https://{_HOST}/")
        self.assertIn("<svg", enabled["svg"])
        old = hub._cloudflare_server
        status, updated = call(server, "/config", {"hostname": "changed.example.test", "token": ""})
        self.assertEqual(status, 200)
        self.assertTrue(old.listener_closed.is_set())
        self.assertEqual(updated["url"], "https://changed.example.test/")
        self.assertIsNot(old.tunnel_access, hub._cloudflare_server.tunnel_access)
        self.assertEqual(hub._cloudflare.token_path.read_text(), token_for())
        stop_listener(server)
        hub, server = primary()
        self.assertTrue(call(server)[1]["listener_running"])
        hub.toggle_demo(True)
        self.assertFalse(call(server)[1]["listener_running"])
        self.assertEqual(call(server, "/toggle", {"enabled": True})[0], 409)
        hub.toggle_demo(False)
        self.assertTrue(call(server)[1]["listener_running"])
        status, disabled = call(server, "/toggle", {"enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(disabled["listener_running"])
        self.assertNotIn("url", disabled)
        self.assertTrue(disabled["token_configured"])
        self.assertEqual(call(server, "/config", {"start": True})[0], 200)
        self.assertTrue(call(server)[1]["listener_running"])


class NativeTokenStorageTests(unittest.TestCase):
    def test_private_storage_round_trip(self):
        with TemporaryDirectory() as folder:
            tunnel = cf.CloudflareTunnel(folder)
            tunnel.save_token(token_for())
            self.assertEqual(tunnel.stored_token()[0], token_for())
            if os.name != "nt":
                self.assertEqual(tunnel.token_path.stat().st_mode & 0o777, 0o600)
