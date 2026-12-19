"""Model Gateway: real Hub ingress and a socket-level provider fixture (no external I/O)."""

from contextlib import contextmanager
from http.client import HTTPConnection
from io import BytesIO
from ipaddress import ip_address
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import urlsplit

from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES
from hyperade_protocol._extension_runtime import ExtensionRequest
from test_modules_catalog import MODULES_DIR, _StubContext, _load_script

NAME = "model-gateway"
MODULE = MODULES_DIR / NAME
PREFIX = "/api/ext/model-gateway/"
TOKEN = "ba" * 32
KEY = "fixture-primary-key"
OTHER = "fixture-secondary-key"
ADDRESS = "93.184.216.34"
PRIMARY = {"id": "main", "base_url": "https://one.example.test/v1", "api_key": KEY,
           "model_map": {"fast": "provider/model-1"}, "timeout_s": 8}
SECONDARY = {"id": "backup", "base_url": "https://two.example.test:8443/api/v1", "api_key": OTHER}
CHAT = {"model": "fast", "messages": [{"role": "user", "content": "hello"}], "temperature": 0.5}
DENIED = {"error": "direct_loopback_owner_required"}


def answer(address):
    v6 = ":" in address
    return (socket.AF_INET6 if v6 else socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
            "", (address, 443, 0, 0) if v6 else (address, 443))


@contextmanager
def provider(body, *, status=200, headers="", address=ADDRESS, peer=None):
    """Run urllib, the real HTTP parser and the module's TLS dialer up to the OS boundary."""
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    reply = f"HTTP/1.1 {status} Fixture\r\nConnection: close\r\n{headers}\r\n".encode() + body
    tcp, tls = MagicMock(), MagicMock()
    tcp.__enter__.return_value = tcp
    tcp.getpeername.return_value = (peer or address, 443)
    tls.makefile.return_value = BytesIO(reply)
    with (patch.dict(os.environ, HTTPS_PROXY="http://proxy.invalid", NO_PROXY=""),
          patch("urllib.request.getproxies", side_effect=AssertionError("proxy lookup")),
          patch.object(socket, "getaddrinfo", side_effect=[[answer(address)]]) as dns,
          patch.object(socket, "socket", return_value=tcp) as dial,
          patch.object(ssl.SSLContext, "load_default_certs"),
          patch.object(ssl.SSLContext, "wrap_socket", autospec=True, return_value=tls) as wrap):
        yield SimpleNamespace(tcp=tcp, tls=tls, dns=dns, dial=dial, wrap=wrap,
                              sent=lambda: b"".join(call.args[0] for call in tls.sendall.call_args_list))


class _PrivateStubContext(_StubContext):
    def read_private(self, name, *, max_bytes=DEFAULT_MAX_JSON_BYTES):
        with private_directory(self.data_dir, create=False):
            return read_private(self.data_dir / name, max_bytes=max_bytes)

    def write_private(self, name, data):
        with private_directory(self.data_dir, create=True):
            write_private(self.data_dir / name, bytes(data))


class ModuleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "private"
        self.mount()

    def mount(self, **settings):
        self.backend = _load_script("_test_model_gateway", MODULE / "backend.py")
        self.ctx = _PrivateStubContext(NAME, MODULE, self.directory, settings)
        self.backend.register_hub(self.ctx)
        self.ctx._activate()
        self.addCleanup(self.ctx._close)

    def call(self, path="config", body=None, *, status=200, direct=True, headers=None, query=None):
        raw = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        req = ExtensionRequest("GET" if body is None else "POST", path, query or {}, headers or {}, raw,
                               direct_loopback_owner=direct)
        actual, response_headers, data = self.ctx._dispatch(req)
        self.assertEqual(actual, status, data[:180])
        self.assertNotIn("authorization", str(response_headers).lower())
        for key in (KEY, OTHER):
            self.assertNotIn(key.encode(), data)
        return json.loads(data)

    def configure(self):
        return self.call(body={"enabled": True, "active_channel": "main", "channels": [PRIMARY, SECONDARY]})

    def test_stale_revision_rejected_and_windows_requires_private_storage(self):
        first = self.call(body={"channels": [PRIMARY], "expected_revision": 0})
        self.assertEqual(first["revision"], 1)
        second = self.call(body={"channels": [PRIMARY, SECONDARY], "expected_revision": 1})
        self.assertEqual(second["revision"], 2)
        conflict = self.call(body={"channels": [PRIMARY], "expected_revision": 1}, status=409)
        self.assertEqual(conflict, {"error": "config_conflict", "revision": 2})
        self.assertEqual(len(self.call()["channels"]), 2)
        with patch.object(self.backend.os, "name", "nt"):
            plain = _StubContext(NAME, MODULE, self.directory.parent / "plain", {})
            self.backend.register_hub(plain)
            plain._activate()
            self.addCleanup(plain._close)
            status, _, data = plain._dispatch(
                ExtensionRequest("POST", "config", {}, {}, json.dumps({"channels": [PRIMARY]}).encode(),
                                 direct_loopback_owner=True))
            self.assertEqual(status, 503, data)
            self.assertFalse((self.directory.parent / "plain").exists())

    def test_default_off_and_not_ready_have_no_network_even_during_import(self):
        with (patch.object(socket, "socket") as sock, patch.object(socket, "getaddrinfo") as dns,
              patch.object(socket, "create_connection") as connect, patch("urllib.request.build_opener") as opener):
            self.mount()
            self.assertFalse(self.call()["enabled"])
            self.assertEqual(list(self.directory.iterdir()) if self.directory.exists() else [], [])
            self.call(body={"channels": [PRIMARY]})
            for path, body in (("v1/models", None), ("v1/chat/completions", CHAT)):
                self.assertEqual(self.call(path, body, status=503)["error"], "forwarding_disabled")
            self.call(body={"enabled": True})
            self.assertEqual(self.call("v1/models", status=503)["error"], "no_active_channel")
            self.call("active", {"active_channel": "main"})
            self.call(body={"channels": [{"id": "main", "api_key": None}]})
            self.assertEqual(self.call("v1/chat/completions", CHAT, status=503)["error"], "api_key_required")
            self.ctx._close()
            self.call(status=503)
            for task in (sock, connect, dns, opener):
                task.assert_not_called()

    def test_all_callbacks_deny_missing_false_and_non_boolean_context_before_reading_settings(self):
        self.assertEqual(set(self.ctx._routes), {("GET", "config"), ("POST", "config"), ("POST", "active"),
                                                 ("GET", "v1/models"), ("POST", "v1/chat/completions")})
        forged = {"X-Direct-Loopback-Owner": "true", "Host": "localhost", "direct_loopback_owner": "true"}
        with patch.object(self.ctx, "get_config", side_effect=AssertionError("before authentication")):
            for (method, path), handler in self.ctx._routes.items():
                self.assertEqual(handler(SimpleNamespace()), (403, DENIED))
                for flag in (False, 1, "true", None):
                    result = self.call(path, None if method == "GET" else {}, status=403, direct=flag, headers=forged)
                    self.assertEqual(result, DENIED)

    def test_scalar_defaults_and_host_block_override_without_disclosing_keys(self):
        self.mount(active_channel="backup", timeout_s=14)
        data = self.call(body={"channels": [PRIMARY, SECONDARY], "enabled": True})
        self.assertEqual(data["active_channel"], "backup")
        self.assertEqual(data["channels"][1]["timeout_s"], 14)
        self.assertTrue(data["channels"][0]["has_api_key"])
        self.assertNotIn("api_key", data["channels"][0])
        self.ctx.config["enabled"] = False
        self.assertFalse(self.call()["enabled"])
        self.call(body={"enabled": True}, status=403)
        with patch.object(self.backend, "_send") as send:
            self.call("v1/models", status=503)
            send.assert_not_called()

    def test_key_lifecycle_is_bound_to_channel_id_and_canonical_origin(self):
        self.configure()
        self.ctx._close()
        self.mount()
        same = {"id": "main", "base_url": "https://ONE.EXAMPLE.TEST:443/v2/", "api_key": "", "timeout_s": 9}
        data = self.call(body={"channels": [{"id": "backup"}, same]})
        self.assertTrue(all(row["has_api_key"] for row in data["channels"]))
        with patch.object(self.backend, "_send", return_value={"data": []}) as send:
            self.call("v1/models")
            self.assertEqual(send.call_args.args[0]["api_key"], KEY)
            self.call("active", {"active_channel": "backup"})
            self.call("v1/models")
            self.assertEqual(send.call_args.args[0]["api_key"], OTHER)
        for update in ({"base_url": "https://different.example.test/v1"},
                       {"base_url": "https://different.example.test/v1", "api_key": ""},
                       {"base_url": "https://different.example.test/v1", "api_key": KEY},
                       {"base_url": "https://one.example.test:8443/v1"}):
            self.configure()
            data = self.call(body={"channels": [{"id": "main", **update}, {"id": "backup"}]})
            self.assertEqual([row["has_api_key"] for row in data["channels"]], [False, True])
            self.assertNotIn(KEY.encode(), (self.directory / "channels.json").read_bytes())
            with patch.object(self.backend, "_send") as send:
                self.call("v1/models", status=503)
                send.assert_not_called()
        self.call(body={"channels": [PRIMARY]})
        changed = dict(SECONDARY, id="main")
        self.assertTrue(self.call(body={"channels": [changed]})["channels"][0]["has_api_key"])
        cleared = self.call(body={"channels": [{"id": "main", "api_key": None}]})
        self.assertFalse(cleared["channels"][0]["has_api_key"])

    def test_reject_invalid_config_and_switch_atomically(self):
        before = self.configure()
        for bad in ({"active_channel": "unknown"}, {"enabled": 1}, {"channels": [PRIMARY, PRIMARY]},
                    {"channels": [dict(PRIMARY, timeout_s=True)]}, {"channels": [dict(PRIMARY, timeout_s=61)]},
                    {"channels": [dict(PRIMARY, api_key=KEY + "\r\nX-Other: value")]},
                    {"channels": [dict(PRIMARY, model_map={OTHER: "new-name"})]},
                    {"channels": [dict(PRIMARY, base_url=PRIMARY["base_url"] + "/" + KEY, api_key=None)]},
                    {"channels": [dict(PRIMARY, model_map={"a": 3})]}, {"api_key": KEY},
                    b'{"enabled":false,"enabled":true}', b"null"):
            self.call(body=bad, status=400)
        for bad in ({"active_channel": "unknown"}, {"active_channel": "backup", "enabled": False}, {}):
            self.call("active", bad, status=400)
        with patch.object(self.ctx, "write_private", side_effect=OSError(KEY)):
            self.call(body={"enabled": False}, status=503)
        self.assertEqual(self.call(), before)
        self.assertEqual([p.name for p in self.directory.iterdir()], ["channels.json"])
        self.call(body=b"x" * (65536 + 1), status=413)

    def test_unsafe_or_corrupt_storage_fails_closed(self):
        self.configure()
        path = self.directory / "channels.json"
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_bytes(b'{"api_key":"broken"')
        self.call(status=503)
        self.call(body={"enabled": True}, status=503)
        path.write_bytes(b"{}")
        os.link(path, self.directory / "second")
        self.call(status=503)
        self.call(body={"enabled": True}, status=503)
        self.assertEqual(path.read_bytes(), b"{}")

    def test_static_ssrf_checks_apply_before_storage_without_resolving(self):
        with patch.object(socket, "getaddrinfo") as dns:
            for url in (
                "http://example.test/v1", "http://127.0.0.1", "https://localhost", "https://host.local",
                "https://0.0.0.0", "https://127.0.0.1", "https://127.1", "https://0x7f000001",
                "https://2130706433", "https://10.0.0.4", "https://172.16.2.3", "https://192.168.1.2",
                "https://169.254.169.254", "https://100.100.100.200", "https://168.63.129.16",
                "https://metadata.google.internal", "https://224.0.0.1", "https://240.0.0.1",
                "https://[::1]", "https://[::ffff:127.0.0.1]", "https://[fc00::4]", "https://[fe80::1]",
                "https://[ff02::1]", "https://[64:ff9b::a00:1]", "https://[2002:7f00:1::]",
                "https://a:b@one.test", "https://a.test:0", "https://a.test:65536", "https://a.test:",
                "https://a.test?token=value", "https://a.test/v1#", "https://a.test\\@one.test",
                "https://a.test/../v1", "https://a.test/%2e%2e", "https://a.test/\n", "file:///data",
            ):
                with self.subTest(url=url):
                    self.call(body={"channels": [dict(PRIMARY, base_url=url)]}, status=400)
            self.assertEqual(self.call()["channels"], [])
            dns.assert_not_called()

    def test_mixed_dns_answers_and_changed_peer_never_send_credentials(self):
        self.configure()
        with (patch.object(socket, "getaddrinfo") as dns, patch.object(socket, "socket") as sock):
            for invalid in ("127.0.0.1", "169.254.169.254", "172.31.0.1", "0.0.0.0", "fe80::1", "ff02::1",
                            "2001:db8::2", "fd00::1", "::ffff:10.1.2.3", "3fff::1"):
                dns.return_value = [answer(ADDRESS), answer(invalid)]
                self.call("v1/models", status=502)
            dns.return_value = []
            self.call("v1/chat/completions", CHAT, status=502)
            sock.assert_not_called()
        with provider({"data": []}, peer="127.0.0.1") as wire:
            self.call("v1/models", status=502)
            wire.wrap.assert_not_called()
            wire.tls.sendall.assert_not_called()

    def test_chat_pins_ip_preserves_tls_host_maps_model_and_ignores_proxy_environment(self):
        self.configure()
        response = {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}
        with provider(response) as wire:
            result = self.call("v1/chat/completions", CHAT, headers={"Cookie": "session", HEADER_TOKEN: TOKEN})
            self.assertEqual(result, response)
            wire.dns.assert_called_once_with("one.example.test", 443, type=socket.SOCK_STREAM,
                                             proto=socket.IPPROTO_TCP)
            wire.tcp.connect.assert_called_once_with((ADDRESS, 443))
            self.assertTrue(0 < wire.tcp.settimeout.call_args.args[0] <= 8)
            self.assertEqual(wire.wrap.call_args.kwargs["server_hostname"], "one.example.test")
            context = wire.wrap.call_args.args[0]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            head, payload = wire.sent().split(b"\r\n\r\n", 1)
            self.assertTrue(head.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n"))
            self.assertIn(b"Host: one.example.test\r\n", head)
            self.assertIn(b"Authorization: Bearer " + KEY.encode(), head)
            for private in (TOKEN.encode(), OTHER.encode(), b"Cookie", b"proxy.invalid"):
                self.assertNotIn(private, head)
            self.assertEqual(json.loads(payload), dict(CHAT, model="provider/model-1"))

    def test_switch_routes_models_and_chat_to_one_provider_without_fallback(self):
        self.configure()
        self.assertEqual(self.call("active", {"active_channel": "backup"})["active_channel"], "backup")
        data = {"object": "list", "data": [{"id": "model-a"}]}
        v6 = "2606:4700:4700::1111"
        with provider(data, address=v6) as wire:
            self.assertEqual(self.call("v1/models"), data)
            wire.tcp.connect.assert_called_once_with((v6, 8443))
            self.assertIn(b"GET /api/v1/models HTTP/1.1", wire.sent())
            self.assertIn(b"Host: two.example.test:8443", wire.sent())
            self.assertIn(b"Authorization: Bearer " + OTHER.encode(), wire.sent())
            self.assertNotIn(KEY.encode(), wire.sent())
        with provider({"choices": []}) as wire:
            self.call("v1/chat/completions", CHAT)
            self.assertEqual(json.loads(wire.sent().split(b"\r\n\r\n", 1)[1]), CHAT)
        with provider({"error": KEY}, status=503) as wire:
            self.call("v1/models", status=502)
            wire.dial.assert_called_once()

    def test_public_literal_skips_dns_and_empty_key_on_change_blocks_next_dial(self):
        self.call(body={"enabled": True, "active_channel": "main",
                        "channels": [dict(PRIMARY, base_url=f"https://{ADDRESS}/v1")]})
        with provider({"data": []}) as wire:
            self.call("v1/models")
            wire.dns.assert_not_called()
            wire.tcp.connect.assert_called_once_with((ADDRESS, 443))
            self.assertEqual(wire.wrap.call_args.kwargs["server_hostname"], ADDRESS)
            self.call(body={"channels": [{"id": "main", "base_url": PRIMARY["base_url"], "api_key": ""}]})
            self.call("v1/models", status=503)
            wire.dns.assert_not_called()
            wire.dial.assert_called_once()

    def test_redirects_and_provider_errors_never_echo_upstream_data(self):
        self.configure()
        for status in (300, 301, 302, 303, 307, 308, 399):
            with provider({"error": KEY}, status=status, headers="Location: https://other.example.test/\r\n") as wire:
                self.assertEqual(self.call("v1/models", status=502)["error"], "redirect_blocked")
                wire.dial.assert_called_once()
                wire.dns.assert_called_once()
        for reply in ({"data": [KEY]}, {"data": [{OTHER: True}]}, {"data": [], "Authorization": "Bearer opaque"},
                      {"data": [], "error": {"detail": OTHER}}, b'{"data":["fixture-primary-\\u006bey"]}',
                      b'{"data":[NaN]}', b'{"data":[],"data":[]}', b"not JSON"):
            with provider(reply):
                self.call("v1/models", status=502)
        with provider({"data": []}) as wire, self.assertNoLogs(level="DEBUG"):
            wire.tcp.connect.side_effect = TimeoutError("Authorization: Bearer " + KEY)
            self.assertEqual(self.call("v1/models", status=504), {"error": "provider_timeout"})

    def test_body_validation_before_dns_and_response_limits(self):
        self.configure()
        with patch.object(socket, "getaddrinfo") as dns:
            self.call("v1/chat/completions", b"x" * (DEFAULT_MAX_JSON_BYTES + 1), status=413)
            # The wire request fits but the alias expansion does not.
            raw = json.dumps(CHAT, separators=(",", ":")).encode()
            self.call("v1/chat/completions", raw.replace(b"hello", b"x" * (DEFAULT_MAX_JSON_BYTES - len(raw) + 5)),
                      status=413)
            for bad in (dict(CHAT, stream=True), dict(CHAT, messages=[]), dict(CHAT, temperature=float("nan")),
                        b'{"model":"fast","model":"other","messages":[{}]}', {"model": "missing"}, []):
                self.call("v1/chat/completions", bad, status=400)
            self.call("v1/models", query={"url": "https://other.test"}, status=400)
            dns.assert_not_called()
        for body, headers in (({"data": []}, "Content-Length: 2097153\r\n"),
                              ({"data": []}, "Content-Encoding: gzip\r\n"),
                              ({"data": []}, "Content-Length: 42\r\n"),
                              ({"data": ["x" * (2 << 20)]}, "")):
            with provider(body, headers=headers):
                self.call("v1/models", status=502)


class PanelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for the DOM fixture")
    def test_masking_switch_serialized_save_and_late_completion(self):
        script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.events = {}; this.dataset = {}; }
  setAttribute(k, v) { this[k] = v; }
  addEventListener(k, v) { this.events[k] = v; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  all(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.all(tag)]); }
}
globalThis.document = {createElement: tag => new Element(tag)};
const {mount} = await import(pathToFileURL(process.argv[1]).href);
const container = new Element("div");
const data = {enabled: true, active_channel: "a", channels: ["a", "b"].map(id =>
  ({id, base_url: "https://" + id + ".test/v1", timeout_s: 5, model_map: {}, has_api_key: true}))};
const flush = () => new Promise(resolve => setImmediate(resolve));
let finish;
const calls = [];
const unmount = mount("nav_tab", container, {fetchExt: async (path, init) => {
  calls.push([path, init && JSON.parse(init.body)]);
  if (!init) return data;
  if (path === "active") return {...data, active_channel: "b"};
  return new Promise(resolve => {finish = resolve;});
}});
await flush();
assert.deepEqual(calls, [["config", undefined]]);
const secret = container.all("input").find(i => i.type === "password");
assert.equal(secret.value, "");
assert.equal(secret.autocomplete, "new-password");
const picker = container.all("select")[0];
picker.value = "b";
picker.events.change();
await container.all("button").find(b => b.textContent === "Make active").events.click();
assert.deepEqual(calls[1], ["active", {active_channel: "b"}]);
assert.equal(container.all("h3")[0].textContent, "b");
secret.value = "replacement";
container.all("textarea")[0].value = "fast = provider/new";
const submit = () => container.all("form")[0].events.submit({preventDefault() {}});
submit();
submit();
assert.equal(calls.length, 3);
assert.deepEqual(calls[2][1].channels, [{id:"a"}, {id:"b", base_url:"https://b.test/v1",
  timeout_s:5, api_key:"replacement", model_map:{fast:"provider/new"}}]);
assert.equal(secret.value, "");
unmount();
finish(data);
await flush();
assert.equal(container.children.length, 0);
"""
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e", script,
                                 str(MODULE / "ui/index.js")], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class HubIngressTests(unittest.TestCase):
    def start(self, server):
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with (patch.dict(os.environ, HYPERADE_EXT_DIRS=""),
              patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError)):
            self.hub = Gateway(data_dir=tmp.name, local_node=UnavailableNode(), ext_dirs=[MODULE])
        self.addCleanup(self.hub.close)
        self.server = self.start(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN))

    def http(self, status, headers=None, *, server=None, owner=True, body=None):
        headers = {"X-Direct-Loopback-Owner": "true", **(headers or {})}
        if owner:
            headers[HEADER_TOKEN] = TOKEN
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        conn = HTTPConnection("127.0.0.1", (server or self.server).server_port, timeout=5)
        try:
            conn.request("GET" if body is None else "POST", PREFIX + "config", body, headers)
            with conn.getresponse() as response:
                data = response.read()
                self.assertEqual(response.status, status, data[:180])
                self.assertNotIn(KEY.encode(), data)
                return json.loads(data)
        finally:
            conn.close()

    def test_real_direct_owner_flag_and_rejected_ingress(self):
        self.assertFalse(self.http(200)["enabled"])
        self.assertTrue(self.http(200, body={"channels": [PRIMARY]})["channels"][0]["has_api_key"])
        self.hub.reload_extensions()
        self.assertTrue(self.http(200)["channels"][0]["has_api_key"])
        for header in ("Forwarded", "X-Forwarded-For", "X-Real-IP", "Via", "Cf-Connecting-IP", "X-Tailscale-User"):
            self.assertEqual(self.http(403, {header: "127.0.0.1"}, body={"enabled": True}), DENIED)
        with patch.object(Handler, "_ingress", return_value=ip_address("100.64.0.8")):
            self.assertEqual(self.http(403, owner=False), DENIED)
        verifier = Mock(clock=lambda: 1, verify_exp=lambda jwt: 60 if jwt == "fixture" else None)
        tunnel = self.start(self.server.tunnel_listener(0, "mobile.example.test", verifier))
        self.assertEqual(self.http(403, {"Host": tunnel.tunnel_host, "Cf-Access-Jwt-Assertion": "fixture"},
                                   server=tunnel, owner=False), DENIED)
        self.assertEqual(self.http(403, {"Authorization": "Bearer scoped"}), DENIED)
        # Bearer alone is not Hub owner auth. Exercise scoped dispatch separately,
        # since the HTTP auth stage only creates scopes on /api/compute/ paths.
        self.http(401, {"Authorization": "Bearer scoped"}, owner=False)
        handler = Handler.__new__(Handler)
        handler.command, handler.server, handler.headers = "GET", self.server, {}
        handler._send = lambda result: result
        path = PREFIX + "config"
        status, _, raw = handler._dispatch("GET", path, urlsplit(path), scoped="compute-token",
                                           owner_on_loopback=True, local_desktop=True)
        self.assertEqual((status, json.loads(raw)), (403, DENIED))
        self.assertFalse(self.http(200)["enabled"])
