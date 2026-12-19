"""No terminal escapes the authenticated primary desktop, including SSE."""

import base64
from contextlib import ExitStack, closing, contextmanager
from http.client import HTTPConnection
from ipaddress import ip_address
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_drop import is_plain_local
from hyperade_hub_gateway.ephemeral import EphemeralNode
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.remote import RemoteNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_mesh_auth import Session, SessionMacVerifier, SessionStore, sign_session_request
from hyperade_node_agent import NodeApp, NodeServer, terminal
from hyperade_node_agent.routes import dispatch
from hyperade_protocol import DEFAULT_ALLOWED_CIDRS, encode_json
from test_hub_gateway import TOKEN, request, running

BASE = "/api/nodes/local/terminals"
CREATE = {"workspace_id": "registered"}
INPUT = {"data_b64": base64.b64encode(b"echo ready\r").decode()}
SIZE = {"cols": 120, "rows": 25}
TID = "/term-" + "a" * 32
ROUTES = (
    ("POST", "", CREATE),
    ("GET", TID + "/stream?since=0", None),
    ("POST", TID + "/input", INPUT),
    ("POST", TID + "/resize", SIZE),
    ("DELETE", TID, None),
)


class TerminalRouteTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        cwd = root if is_plain_local(root) else Path(os.environ["SystemRoot"]) / "System32"
        catalog = WorkspaceCatalog(lambda path: {"id": "registered", "path": path})
        catalog.register(cwd, is_plain_local)
        adapter = SimpleNamespace(register_workspace=catalog.register)
        # Isolate node identity, adapter discovery and unrelated persistence.
        # The HTTP handlers, owner verification, manager and shells are real.
        app = self.app = Mock(spec=NodeApp)
        app.node_id, app.name, app.allowed_cidrs = "local", "Fixture", DEFAULT_ALLOWED_CIDRS
        app.stream_events.return_value = ()
        app.terminals = terminal.TerminalManager(lambda wid: terminal.registered_workspace([adapter], wid))
        app.close.side_effect = app.terminals.close
        stack.callback(app.terminals.close)
        stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        self.hub = Gateway(data_dir=root, local_node=EmbeddedNode(app))
        self.server = stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        self.port = self.server.server_port

    def call(self, method, path, status, body=None, **kwargs):
        actual, _, raw = request(self.port, method, path, body, **kwargs)
        self.assertEqual(actual, status)
        return json.loads(raw)

    def deny_all(self, *, status=403, server=None, node="local", **kwargs):
        base = BASE.replace("/local/", f"/{node}/")
        port = (server or self.server).server_port
        with patch.object(self.app.terminals, "request") as run:
            for method, suffix, body in ROUTES:
                for payload in ((body, b"[" * 40000) if method == "POST" else (body,)):
                    with self.subTest(node=node, method=method, path=suffix, oversized=isinstance(payload, bytes)):
                        actual, _, _ = request(port, method, base + suffix, payload, **kwargs)
                        self.assertEqual(actual, status)
            run.assert_not_called()
        self.app.request.assert_not_called()

    def test_all_five_reject_tunnel_borrowed_nonprimary_and_tailnet_owner(self):
        verifier = Mock()
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "phone.example.test", verifier)))
        self.deny_all(server=tunnel, auth=False, headers={"Host": tunnel.tunnel_host})
        verifier.verify_exp.assert_not_called()
        isolated = self.stack.enter_context(running(self.server.ephemeral_listener()))
        self.deny_all(server=isolated)
        with (patch.object(self.server, "borrowed", True),
              patch("hyperade_protocol.listeners.tailnet_ipv4", return_value=True),
              patch.object(Handler, "_ingress", return_value=ip_address("127.0.0.1"))):
            self.deny_all()
        with patch.object(Handler, "_ingress", return_value=ip_address("100.64.0.2")):
            self.assertEqual(self.hub.ingress, "tailscale-direct")
            self.deny_all(auth=False)
        with patch.object(GatewayServer, "loopback_only", False):
            self.deny_all()
        with patch.object(self.hub, "_primary", None):
            self.deny_all()
        self.deny_all(headers={"X-Forwarded-For": "127.0.0.1"})

    def test_all_five_reject_mobile_scoped_demo_and_require_authentication(self):
        self.deny_all(headers={"User-Agent": "iPhone"})
        self.deny_all(headers={"Sec-CH-UA-Mobile": "?1"})
        for owner in (False, True):
            self.deny_all(auth=owner, headers={"Authorization": "bEaReR " + "b" * 64})
        self.deny_all(status=401, auth=False)
        self.hub.toggle_demo(True)
        self.deny_all()
        self.deny_all(node="workstation-1")

    def test_all_five_reject_remote_ssh_ephemeral_and_nonembedded_local(self):
        peer, ssh, ephemeral = Mock(spec=RemoteNode), Mock(spec=RemoteNode), Mock(spec=EphemeralNode)
        with (patch.dict(self.hub.remote, {"peer": peer, "ssh-fixture": ssh}),
              patch.object(self.hub.ephemeral, "get", return_value=ephemeral)):
            for node in ("peer", "ssh-fixture", "ephemeral"):
                self.deny_all(node=node)
            peer.request.assert_not_called()
            ssh.request.assert_not_called()
            ephemeral.request.assert_not_called()
        with patch.object(self.hub, "local", UnavailableNode()):
            self.deny_all()
        # Even an EmbeddedNode at an ID other than local_id is not local.
        with patch.dict(self.hub.remote, {"alias": self.hub.local}):
            self.deny_all(node="alias")

    def test_mesh_authenticated_http_cannot_reach_terminal_manager(self):
        sessions = SessionStore()
        session = Session("01" * 16, bytes(32), 300, "peer", b"x" * 32, b"x" * 32)
        sessions._put(session, monotonic())
        self.app._sessions = sessions
        self.app.mac_verifier = SessionMacVerifier(sessions)
        server = self.stack.enter_context(running(NodeServer(self.app, port=0)))
        with patch.object(self.app.terminals, "request") as run:
            for method, suffix, payload in ROUTES:
                target = "/node/v1/terminals" + suffix
                body = encode_json(payload) if payload else b""
                headers = sign_session_request(session, method, target, body)
                status, _, _ = request(server.server_port, method, target, body, headers, auth=False)
                # Standalone NodeServer rejects non-allowlisted DELETE before
                # dispatch. All five operations are forbidden at dispatch too.
                self.assertEqual(status, 405 if method == "DELETE" else 403)
                with self.assertRaises(AdapterError) as exc:
                    dispatch(self.app, method, target.split("?")[0].split("/")[3:], {}, {}, body,
                             remote_peer="peer", remote_session=session.session_id)
                self.assertEqual(exc.exception.status, 403)
            run.assert_not_called()

    def test_request_limits_validation_and_delete_framing(self):
        self.call("POST", BASE, 413, b" " * 4097, headers={"Content-Type": "application/json"})
        self.call("POST", BASE, 415, b"{}")
        self.call("POST", BASE, 404, {"workspace_id": "missing"})
        self.call("POST", BASE, 400, dict(CREATE, path="x"))
        self.call("POST", BASE, 400, dict(CREATE, cols=301))
        self.call("GET", BASE + TID + "/stream?since=-1", 400)
        self.call("GET", BASE + TID + "/stream?since=0&since=1", 400)
        self.call("GET", BASE + TID + "/stream", 404)
        self.call("DELETE", BASE + TID, 400, b"{}")
        self.call("DELETE", BASE + TID, 404)
        self.call("DELETE", BASE, 405)
        self.call("DELETE", BASE + TID + "/input", 405)

    @contextmanager
    def stream(self, url, since=0):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request("GET", url + "/stream?since=" + str(since), headers={HEADER_TOKEN: TOKEN})
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Type"], "text/event-stream")
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.headers["X-Accel-Buffering"], "no")
                yield response

    def event(self, response):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            line = response.readline()
            self.assertTrue(line, "missing SSE event")
            if line.startswith(b"event: "):
                kind = line[7:].strip().decode()
                row = json.loads(response.readline()[6:])
                self.assertEqual(response.readline(), b"\n")
                return kind, row
        self.fail("SSE timeout")

    def test_primary_owner_all_five_and_cookie_reconnect(self):
        cursor = self.hub.log.cursor()
        result = self.call("POST", BASE, 201, CREATE)
        url = BASE + "/" + result["terminal_id"]
        session = self.app.terminals.get(result["terminal_id"])
        with self.stream(url) as response:
            kind, first = self.event(response)
            self.assertEqual(kind, "data")
            self.assertEqual(first["offset"], len(base64.b64decode(first["data_b64"], validate=True)))
        cookie = self.server.browser.claim(self.server.browser.issue())
        browser = {"Cookie": "hyperade_session=" + cookie}
        self.call("POST", url + "/resize", 200, SIZE, auth=False, headers=browser)
        self.call("POST", url + "/input", 200, INPUT)
        with self.stream(url, first["offset"]) as response:
            kind, second = self.event(response)
            self.assertEqual(kind, "data")
            self.assertEqual(second["offset"] - first["offset"], len(base64.b64decode(second["data_b64"])))
        with self.stream(url, 10**15) as response:
            self.assertEqual(self.event(response), ("dropped", {"offset": 0}))
            self.assertEqual(self.event(response)[0], "data")
            self.call("DELETE", url, 400, b"{}")
            self.assertFalse(session.stop.is_set())
            self.assertEqual(self.call("DELETE", url, 200), {"ok": True})
            while True:
                kind, row = self.event(response)
                if kind == "exit":
                    self.assertEqual(row["offset"], session.ring.end_offset)
                    self.assertIn("code", row)
                    break
            self.assertFalse(response.read())
        self.assertTrue(session.done.is_set())
        self.call("DELETE", url, 404)
        self.assertEqual(self.hub.log.cursor(), cursor)
        self.app.request.assert_not_called()

    def test_listener_and_hub_close_end_stream_without_holding_hub_lock(self):
        result = self.call("POST", BASE, 201, CREATE)
        session = self.app.terminals.get(result["terminal_id"])
        url = BASE + "/" + result["terminal_id"]
        with self.stream(url) as response:
            self.server.listener_closed.set()
            response.read()
        self.server.listener_closed.clear()
        with self.stream(url) as response:
            self.hub.close()
            response.read()
        self.assertTrue(session.done.is_set())

    def test_epoch_change_during_body_read_cannot_launch(self):
        read = Handler._body

        def change_mode(handler, limit):
            body = read(handler, limit)
            self.hub.toggle_demo(True)
            return body

        with patch.object(Handler, "_body", change_mode), patch.object(terminal, "_spawn") as spawn:
            self.call("POST", BASE, 403, CREATE)
            spawn.assert_not_called()

    def test_toggle_demo_closes_live_terminals_and_allows_recreate(self):
        self.app.extensions = None
        first = self.call("POST", BASE, 201, CREATE)
        session = self.app.terminals.get(first["terminal_id"])
        self.hub.toggle_demo(True)
        self.assertTrue(session.done.is_set())
        self.hub.toggle_demo(False)
        self.call("DELETE", BASE + "/" + first["terminal_id"], 404)
        for _ in range(terminal.MAX_TERMINALS):
            self.call("POST", BASE, 201, CREATE)

    def test_toggle_demo_retains_failed_terminal_and_closes_healthy_one(self):
        from hyperade_adapter_base import AdapterError
        self.app.extensions = None
        stuck = self.call("POST", BASE, 201, CREATE)["terminal_id"]
        healthy = self.call("POST", BASE, 201, CREATE)["terminal_id"]
        stuck_session = self.app.terminals.get(stuck)
        healthy_session = self.app.terminals.get(healthy)
        err = OSError("busy")
        with patch.object(stuck_session.backend, "close", side_effect=err), \
                self.assertLogs("hyperade_hub_gateway.gateway", level="WARNING"):
            self.hub.toggle_demo(True)
        self.assertTrue(healthy_session.done.is_set())
        self.assertFalse(stuck_session.reclaimed)
        with self.assertRaises(AdapterError):
            self.app.terminals.close(permanent=False)
        self.hub.toggle_demo(False)
        self.call("DELETE", BASE + "/" + healthy, 404)
        self.assertIs(self.app.terminals.get(stuck), stuck_session)
        for _ in range(terminal.MAX_TERMINALS - 1):
            self.call("POST", BASE, 201, CREATE)
        self.call("POST", BASE, 409, CREATE)
