"""MCP transports and tools against synthetic files and loopback Hub fixtures."""

from contextlib import closing, contextmanager, redirect_stderr, suppress
import errno
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Condition, Event, Lock, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from hyperade_drop import HEADER_OFFSET, HEADER_SESSION, DropSessionStore
from hyperade_loopback_auth import HEADER_NONCE, HEADER_PROOF, HEADER_TOKEN, proof
from hyperade_loopback_auth.fs import write_private
from hyperade_mcp_server import (
    HubClient, McpServer, ToolError, ToolRegistry, __version__, parse_http_bind, serve_http, serve_stdio,
)
from hyperade_drop.fs import Directory
from hyperade_mcp_server import __main__ as cli
from hyperade_mcp_server import server as mcp_server_mod, tools as mcp_tools_mod


TOKEN = "a" * 64
MIB = 1 << 20
APPROVALS = "/api/approvals/external"
AID = "ext-" + "b" * 24
CID = "ext-" + "e" * 24
WAIT = f"{APPROVALS}/{AID}?wait=1"
CANCEL = f"{APPROVALS}/{AID}/cancel"
CANCEL_CID = f"{APPROVALS}/{CID}/cancel"
PROMPT = {"title": "Check", "summary": "Review the plan", "risk_level": "high"}
WORKER = {"node_id": "local", "adapter_id": "codex", "workspace_id": "base", "prompt": "Check tests"}
AGENT = "/api/nodes/local/agents/codex"
DROP = "/api/nodes/peer/drop"
SESSION = "ab" * 16


def frame(method, req_id=None, **params):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    if req_id is not None:
        msg["id"] = req_id
    return json.dumps(msg).encode() + b"\n"


def tool(name, req_id=1, **args):
    return frame("tools/call", req_id, name="hyperade_" + name, arguments=args)


def sized(line, size):
    # Pad inside the object: leaving even its final brace undrained would break the next frame.
    return line.removesuffix(b"}\n").ljust(size - 1) + b"}\n"


def handoff(diff):
    raw = diff.encode()
    return {
        "schema_version": 1, "handoff_id": "h1", "created_at": "2026-01-01T00:00:00Z",
        "repo_ref": {"remote": "https://example.test/project", "branch": "topic", "base_commit": "1" * 40},
        "patch_sha256": hashlib.sha256(raw).hexdigest(), "patch_bytes": len(raw),
        "done_items": ["change"], "next_step": "test", "open_questions": [], "constraints": [],
        "source_summary": {"adapter_id": "codex", "turn_count": 1},
    }


def target(diff):
    return dict(target_node_id="peer", target_adapter_id="review", target_workspace_id="dest",
                handoff=handoff(diff), patch=diff)


def replies(out):
    return [json.loads(line) for line in out.getvalue().splitlines()]


def stdio(hub, raw):
    out = BytesIO()
    serve_stdio(McpServer(ToolRegistry(hub)), stdin=BytesIO(raw), stdout=out)
    return replies(out)


class CliAndStdioTests(unittest.TestCase):
    def test_cli_rejects_non_loopback_hosts_before_startup(self):
        for args in (["--host", "0.0.0.0"], ["--http", "192.0.2.1:0"], ["--hub-host", "example.test"]):
            with (self.subTest(args=args), redirect_stderr(StringIO()), patch.object(cli, "serve_stdio") as pipe,
                  patch.object(cli, "serve_http") as http):
                self.assertEqual(cli.main(args), 2)
                pipe.assert_not_called()
                http.assert_not_called()

    def test_default_stdio_and_explicit_spawn_opt_in(self):
        names = {"hyperade_" + name for name in ("list_nodes", "list_tasks", "create_handoff", "apply_handoff",
                                                "request_approval", "drop_send")}
        for flags in ([], ["--allow-spawn"]):
            raw = frame("tools/list", 0)
            if not flags:
                raw += tool("spawn_worker", **WORKER)
            out = BytesIO()
            with (self.subTest(flags=flags), patch.object(cli, "HubClient") as hub,
                  patch.object(cli, "serve_http") as http,
                  patch.object(sys, "stdin", SimpleNamespace(buffer=BytesIO(raw))),
                  patch.object(sys, "stdout", SimpleNamespace(buffer=out))):
                self.assertEqual(cli.main(flags), 0)
                http.assert_not_called()
                hub.return_value.request_json.assert_not_called()
                listing, *calls = replies(out)
                self.assertEqual(listing["id"], 0)
                self.assertCountEqual([t["name"] for t in listing["result"]["tools"]],
                                      names | ({"hyperade_spawn_worker"} if flags else set()))
                if not flags:
                    result = calls[0]["result"]
                    self.assertTrue(result["isError"])
                    body = json.loads(result["content"][0]["text"])
                    self.assertEqual((body["status"], body["error"]), (403, "forbidden"))

    def test_initialize_notification_and_tool_request_with_zero_id(self):
        hub = Mock(spec=HubClient)
        hub.request_json.return_value = 200, {"tasks": [{"state": "RUNNING"}]}
        init, reply = stdio(hub, frame("initialize", 1, protocolVersion="2025-03-26")
                           + frame("notifications/initialized") + tool("list_tasks", 0))
        self.assertEqual(init, {"jsonrpc": "2.0", "id": 1, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "hyperade", "version": __version__},
        }})
        self.assertEqual((reply["jsonrpc"], reply["id"]), ("2.0", 0))
        result = reply["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], {"tasks": [{"state": "RUNNING"}]})
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        hub.request_json.assert_called_once_with("GET", "/api/tasks")

    def _stdio_by_id(self, hub, raw, *ids):
        rows = stdio(hub, raw)
        self.assertCountEqual([row["id"] for row in rows], ids)
        # Tool replies can trail synchronous frames. Keep both null-ID errors.
        return sorted(rows, key=lambda row: ids.index(row["id"]))

    def test_protocol_errors_do_not_corrupt_following_frames(self):
        raw = (b"\n{\n" + frame("ping", False) + frame("unknown", 2)
               + frame("tools/call", 3, name="hyperade_list_tasks", arguments=[]) + frame("ping", "ok"))
        *errors, ping = self._stdio_by_id(Mock(), raw, None, None, 2, 3, "ok")
        self.assertEqual([(r["id"], r["error"]["code"]) for r in errors],
                         [(None, -32700), (None, -32600), (2, -32601), (3, -32602)])
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": "ok", "result": {}})

    def test_default_one_mib_limit_and_exact_handoff_exception(self):
        hub = Mock(spec=HubClient)
        hub.request_json.return_value = 200, {"ok": True}
        ping = sized(frame("ping", 0), MIB)
        too_big = sized(tool("list_tasks", 1), MIB + 1)
        apply = sized(tool("apply_handoff", 2, **target("x" * (16 * MIB))), 17 * MIB)
        ok, rejected, accepted = self._stdio_by_id(hub, ping + too_big + apply, 0, 1, 2)
        self.assertEqual(ok["result"], {})
        self.assertEqual(rejected["error"]["code"], -32600)
        self.assertEqual(accepted["result"]["structuredContent"], {"ok": True})
        hub.request_json.assert_called_once()
        self.assertEqual(len(hub.request_json.call_args.kwargs["body"]["patch"]), 16 * MIB)

    def test_oversize_handoff_drains_entire_line_before_next_request(self):
        hub = Mock(spec=HubClient)
        for excess in (1, 65538):
            with self.subTest(excess=excess):
                oversized = sized(tool("apply_handoff", 1, **target("diff")), 17 * MIB + excess)
                error, ping = stdio(hub, oversized + frame("ping", 2))
                self.assertEqual((error["id"], error["error"]["code"]), (None, -32600))
                self.assertEqual(ping, {"jsonrpc": "2.0", "id": 2, "result": {}})
        hub.request_json.assert_not_called()

    def test_stdio_exact_17_mib_crlf_frame_accepted_and_plus_one_rejected(self):
        hub = Mock(spec=HubClient)
        hub.request_json.return_value = 200, {"ok": True}
        exact_lf = sized(tool("apply_handoff", 1, **target("x" * (16 * MIB))), 17 * MIB)
        exact_crlf = exact_lf[:-1] + b"\r\n"
        self.assertEqual(len(exact_crlf), 17 * MIB + 2)
        over_crlf = sized(tool("apply_handoff", 2, **target("diff")), 17 * MIB + 1)[:-1] + b"\r\n"
        ok, err, ping = self._stdio_by_id(hub, exact_crlf + over_crlf + frame("ping", 3), 1, None, 3)
        self.assertEqual(ok["result"]["structuredContent"], {"ok": True})
        self.assertEqual(err["error"]["code"], -32600)
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_stdio_short_writes_and_slow_flush_keep_fifo_without_holding_mutex(self):
        first_flush, waiting, release = Event(), Event(), Event()
        mutex, out, observations = Lock(), BytesIO(), []

        class Turns(Condition):
            def wait(self, timeout=None):
                waiting.set()
                return super().wait(timeout)

        class Writer:
            def write(self, data):
                observations.append(("write", mutex.locked()))
                return out.write(data[:7])

            def flush(self):
                observations.append(("flush", mutex.locked()))
                if not first_flush.is_set():
                    first_flush.set()
                    release.wait(5)

        def frames():
            yield tool("list_tasks", 0, note="一\ntwo")
            try:
                self.assertTrue(first_flush.wait(2))
                yield tool("list_tasks", 1, note="three")
                self.assertTrue(waiting.wait(2), "second writer could not reserve a turn")
                self.assertEqual([r["id"] for r in replies(out)], [0])
            finally:
                release.set()
            yield b""  # EOF must not discard queued replies.

        registry, reader = Mock(), Mock()
        registry.call.side_effect = lambda name, args, **kw: args
        reader.readline.side_effect = frames()
        with patch.object(mcp_server_mod, "Condition", return_value=Turns(mutex)):
            serve_stdio(McpServer(registry), stdin=reader, stdout=Writer())
        rows = replies(out)
        self.assertEqual([(r["id"], r["result"]["structuredContent"]["note"]) for r in rows],
                         [(0, "一\ntwo"), (1, "three")])
        self.assertEqual(observations.count(("flush", False)), 2)
        self.assertFalse(any(held for _, held in observations))

    def test_stdio_output_failure_cancels_outside_mutex_and_never_appends_a_new_frame(self):
        for failure in ("zero", "closed", "flush"):
            with self.subTest(failure=failure):
                server, writer, mutex = McpServer(Mock()), Mock(), Lock()
                writer.write.return_value = None
                if failure == "zero":
                    writer.write.return_value = 0
                elif failure == "closed":
                    writer.write.side_effect = ValueError("closed")
                else:
                    writer.flush.side_effect = BrokenPipeError()
                cancelled = []
                with (patch.object(mcp_server_mod, "Condition", return_value=Condition(mutex)),
                      patch.object(server, "_cancel_inflight",
                                   side_effect=lambda **kw: cancelled.append(mutex.locked()))):
                    serve_stdio(server, stdin=BytesIO(frame("ping", 1) + frame("ping", 2)), stdout=writer)
                self.assertEqual(writer.write.call_count, 1)
                self.assertEqual(writer.flush.call_count, int(failure == "flush"))
                self.assertTrue(cancelled)
                self.assertFalse(any(cancelled))

    def test_room_stdio_large_send_exception_remains_scoped(self):
        registry = Mock(_room_token="room")
        registry.call.return_value = {"ok": True}
        server, out = McpServer(registry), BytesIO()
        send = tool("room_send", "room")
        exact = sized(send, mcp_server_mod.MAX_ROOM_SEND_BYTES)
        over = sized(send, mcp_server_mod.MAX_ROOM_SEND_BYTES + 1)
        serve_stdio(server, stdin=BytesIO(exact + over + frame("ping", 2)), stdout=out)
        rows = replies(out)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["result"]["structuredContent"] for r in rows if "structuredContent" in r.get("result", {})],
                         [{"ok": True}])
        self.assertEqual([r["error"]["code"] for r in rows if "error" in r], [-32600])
        registry.call.assert_called_once()
        registry._room_token = None
        self.assertEqual(json.loads(server.handle_raw(exact[:-1]))["error"]["code"], -32600)

    def test_stdio_17th_call_rejected_without_blocking_cancel_or_eof(self):
        started_lock = Lock()
        started_ids = []
        all_started = Event()
        zero_cancelled = Event()
        cancelled_count = [0]
        all_cancelled = Event()

        def blocking_call(name, arguments, *, cancel_event=None):
            with started_lock:
                started_ids.append(arguments["n"])
                if len(started_ids) == 16:
                    all_started.set()
            if cancel_event is not None:
                cancel_event.wait(5)
            with started_lock:
                if arguments["n"] == 0:
                    zero_cancelled.set()
                cancelled_count[0] += 1
                if cancelled_count[0] == 16:
                    all_cancelled.set()
            return {"cancelled": True}

        out_lock = Lock()
        lines = []
        got_16 = Event()
        got_dup = Event()
        got_ping = Event()

        class Writer:
            def write(self, data):
                with out_lock:
                    msg = json.loads(data)
                    lines.append(msg)
                    if msg.get("id") == 16:
                        got_16.set()
                    if msg.get("id") == 1 and "error" in msg:
                        got_dup.set()
                    if msg.get("id") == "p":
                        got_ping.set()

            def flush(self):
                pass

        def frames():
            for i in range(16):
                yield tool("list_tasks", i, n=i)
            self.assertTrue(all_started.wait(3))
            # While all 16/16 slots are full, duplicate in-flight id=1 returns -32600 (not -32000).
            yield tool("list_tasks", 1, n=99)
            self.assertTrue(got_dup.wait(3))
            # A new 17th id still returns -32000 without blocking ping or leaking _inflight.
            yield tool("list_tasks", 16, n=16)
            self.assertTrue(got_16.wait(3))
            self.assertNotIn((mcp_server_mod._DEFAULT_SCOPE, 16), mcp._inflight)
            yield frame("ping", "p")
            self.assertTrue(got_ping.wait(3))
            yield frame("notifications/cancelled", requestId=0)
            self.assertTrue(zero_cancelled.wait(3))
            yield b""

        reader = Mock()
        reader.readline.side_effect = frames()
        registry = ToolRegistry(Mock(spec=HubClient))
        mcp = McpServer(registry)
        with patch.object(registry, "call", side_effect=blocking_call):
            serve_stdio(mcp, stdin=reader, stdout=Writer())
        self.assertTrue(all_cancelled.wait(3))
        by_id = {m.get("id"): m for m in lines if "error" in m or m.get("id") == "p"}
        self.assertEqual(by_id[16]["error"]["code"], -32000)
        self.assertEqual(by_id[1]["error"]["code"], -32600)
        self.assertEqual(by_id["p"]["result"], {})


class HubHandler(BaseHTTPRequestHandler):
    """Keep the probe connection alive; only the subsequent request reaches reply()."""

    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, *_):
        pass

    def handle(self):
        # A client rejecting the proof can reset without reading the health body.
        with suppress(ConnectionResetError, ConnectionAbortedError):
            super().handle()

    def do_GET(self):
        srv = self.server
        code = 200
        if self.path == "/api/health":
            srv.probes.append(self.headers)
            data = {"ok": True}
        else:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            if len(body) != length:
                self.close_connection = True
                return
            data = srv.reply(self.command, self.path, self.headers, body)
            if data is None:  # Caller closed before a response.
                self.close_connection = True
                return
            if isinstance(data, bytes):  # Deliberately malformed HTTP response.
                self.wfile.write(data if data.startswith(b"HTTP/") else b"HTTP/1.1 200 OK\r\n" + data)
                return
            if isinstance(data, tuple) and len(data) == 2 and isinstance(data[0], int):
                code, data = data
        raw = json.dumps(data).encode()
        self.send_response(code)
        if self.path == "/api/health":
            self.send_header(HEADER_PROOF, proof(srv.token, self.headers[HEADER_NONCE]))
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_POST = do_GET


class ServerCase(unittest.TestCase):
    def start(self, server):
        server.daemon_threads = False  # server_close joins request handlers too.
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def listener(self):
        hub = ThreadingHTTPServer(("127.0.0.1", 0), HubHandler)
        hub.token, hub.probes, hub.reply = TOKEN, [], Mock(return_value={})
        hub.client = HubClient(port=hub.server_port, token=TOKEN, timeout=3)
        return self.start(hub)

    @contextmanager
    def tool_error(self, status, code):
        with self.assertRaises(ToolError) as caught:
            yield
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))


class HubClientTests(ServerCase):
    def test_failed_listener_proof_never_receives_token(self):
        hub = self.listener()
        hub.token = "c" * 64
        with self.tool_error(503, "hub_unavailable"):
            hub.client.request_json("GET", "/api/tasks")
        self.assertEqual(len(hub.probes), 1)
        self.assertIn(HEADER_NONCE, hub.probes[0])
        self.assertNotIn(HEADER_TOKEN, hub.probes[0])
        hub.reply.assert_not_called()

    def test_missing_invalid_and_rotated_token_file(self):
        hub = self.listener()
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "loopback.token"
            client = HubClient(port=hub.server_port, token_file=path, timeout=3)
            with self.tool_error(503, "hub_auth_unavailable"):
                client.request_json("GET", "/api/tasks")
            write_private(path, b"!" * 64)
            with self.tool_error(503, "hub_auth_unavailable"):
                client.request_json("GET", "/api/tasks")
            self.assertFalse(hub.probes)
            for token in (TOKEN, "d" * 64):
                write_private(path, token.encode())
                hub.token = token
                self.assertEqual(client.request_json("GET", "/api/tasks"), (200, {}))
                self.assertEqual(hub.reply.call_args.args[2][HEADER_TOKEN], token)
        self.assertEqual(len(hub.probes), 2)
        self.assertTrue(all(HEADER_TOKEN not in probe for probe in hub.probes))

    def test_untrusted_response_framing_and_size(self):
        hub = self.listener()
        for response, error in (
            (b"Content-Length: 9\r\n\r\n{}", (502, "response_too_large")),
            (b"Connection: close\r\n\r\n" + b"x" * 9, (502, "response_too_large")),
            (b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n", (503, "hub_unavailable")),
            (b"Content-Length: -1\r\n\r\n{}", (503, "hub_unavailable")),
            (b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}", (503, "hub_unavailable")),
            (b"Content-Length: 3\r\n\r\n{}", (503, "hub_unavailable")),
            (b"Content-Length: 1\r\n\r\n{", (502, "invalid_hub_response")),
        ):
            with self.subTest(response=response), self.tool_error(*error):
                hub.reply.return_value = response
                hub.client.request_json("GET", "/api/tasks", max_bytes=8)


class HttpTransportTests(ServerCase):
    def listen(self, bind="127.0.0.1:0"):
        mcp = McpServer(ToolRegistry(HubClient(token=TOKEN)))
        return self.start(serve_http(mcp, *parse_http_bind(bind)))

    def post(self, server, raw=None, *, duplicate=None, **headers):
        body = frame("ping", 0) if raw is None else raw
        fields = {HEADER_TOKEN: TOKEN, "Content-Type": "application/json",
                  "Content-Length": str(len(body)), "Connection": "close"} | headers
        with closing(HTTPConnection(*server.server_address[:2], timeout=3)) as conn:
            conn.putrequest("POST", "/mcp", skip_host="Host" in fields)
            for name, value in fields.items():
                if value is not None:
                    conn.putheader(name, value)
            if duplicate:
                conn.putheader(duplicate, fields[duplicate])
            conn.endheaders(body)
            with conn.getresponse() as response:
                return response.status, response.read()

    def test_ipv4_request_and_empty_notification_response(self):
        server = self.listen()
        status, body = self.post(server)
        self.assertEqual((status, json.loads(body)), (200, {"jsonrpc": "2.0", "id": 0, "result": {}}))
        self.assertEqual(self.post(server, frame("notifications/initialized")), (202, b""))

    def test_ipv6_loopback(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 unavailable")
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::1", 0))
        except OSError as exc:
            if exc.errno not in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
                raise
            self.skipTest(f"No IPv6 loopback: {exc}")
        server = self.listen("[::1]:0")
        self.assertEqual(server.server_address[0], "::1")
        status, body = self.post(server)
        self.assertEqual((status, json.loads(body)["result"]), (200, {}))

    def test_auth_origin_media_and_request_size(self):
        server = self.listen()
        for headers, expected in (
            ({HEADER_TOKEN: None}, 401), ({HEADER_TOKEN: "b" * 64}, 401),
            ({"Host": "other.test"}, 403), ({"Origin": "https://other.test"}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Content-Type": "text/plain"}, 415),
            ({"Content-Length": str(17 * MIB + 1)}, 413), ({"Content-Length": "-1"}, 400),
            ({"Transfer-Encoding": "chunked"}, 400),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.post(server, b"", **headers)[0], expected)

    def test_duplicate_headers_are_bad_requests(self):
        server = self.listen()
        for name in (HEADER_TOKEN, "Host", "Content-Type", "Content-Length", "Transfer-Encoding"):
            extra = {"Host": f"127.0.0.1:{server.server_port}"}
            if name == "Transfer-Encoding":
                extra[name] = "chunked"
            with self.subTest(header=name):
                self.assertEqual(self.post(server, b"", duplicate=name, **extra)[0], 400)

    def test_invalid_or_duplicate_session_id_with_body_returns_400_immediately(self):
        server = self.listen()
        body = frame("ping", 1)
        for label, extra in (
            ("invalid", "Mcp-Session-Id: bad session\r\n"),
            ("duplicate", "Mcp-Session-Id: sess-1\r\nMcp-Session-Id: sess-2\r\n"),
        ):
            with self.subTest(label=label):
                raw_req = (
                    f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n"
                    f"{HEADER_TOKEN}: {TOKEN}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: keep-alive\r\n{extra}\r\n"
                ).encode() + body
                with closing(socket.create_connection(server.server_address, timeout=2)) as sock:
                    sock.sendall(raw_req)
                    chunks = []
                    while part := sock.recv(4096):
                        chunks.append(part)
                head, _, payload = b"".join(chunks).partition(b"\r\n\r\n")
                self.assertTrue(head.startswith(b"HTTP/1.1 400 "), head)
                self.assertIn(b"connection: close", head.lower())
                self.assertEqual(json.loads(payload), {"error": "invalid_request"})


class ApprovalTransportTests(ServerCase):
    def setUp(self):
        self.waiting, self.cancelled = Event(), Event()
        self.aid = None
        self.hub = self.listener()
        self.addCleanup(self.cancelled.set)
        self.hub.reply.side_effect = self.respond
        self.server = McpServer(ToolRegistry(self.hub.client))

    def respond(self, method, path, headers, raw):
        if path == APPROVALS:
            body = json.loads(raw)
            self.assertNotIn("id", body)
            self.assertRegex(body["client_id"], r"^ext-[0-9a-f]{24}$")
            self.aid = "ext-" + "f" * 24
            self.assertNotEqual(self.aid, body["client_id"])
            return (201, {"id": self.aid})
        if self.aid and path == f"{APPROVALS}/{self.aid}?wait=1":
            self.waiting.set()
            self.cancelled.wait(5)
            return None
        if self.aid and path == f"{APPROVALS}/{self.aid}/cancel":
            self.cancelled.set()
        return {"tasks": []}

    def run_pipe(self, followup, out):
        def frames():
            yield tool("request_approval", 0, **PROMPT)
            self.assertTrue(self.waiting.wait(3), "approval was not pending")
            yield from followup
            yield b""

        reader = Mock()
        reader.readline.side_effect = frames()
        serve_stdio(self.server, stdin=reader, stdout=out)
        self.assert_cancelled()

    def assert_cancelled(self):
        self.assertTrue(self.cancelled.wait(3), "no cancellation before transport shutdown")
        self.assertIsNotNone(self.aid)
        self.assertEqual([c.args[:2] for c in self.hub.reply.call_args_list if c.args[1].startswith(APPROVALS)],
                         [("POST", APPROVALS),
                          ("GET", f"{APPROVALS}/{self.aid}?wait=1"),
                          ("POST", f"{APPROVALS}/{self.aid}/cancel")])

    def test_concurrent_call_completes_then_notification_cancels_only_pending_call(self):
        flushed, out = Event(), BytesIO()
        writer = SimpleNamespace(write=out.write, flush=flushed.set)

        def followup():
            yield tool("list_tasks", "fast")
            self.assertTrue(flushed.wait(3), "second call blocked behind approval")
            self.assertFalse(self.cancelled.is_set())
            yield frame("notifications/cancelled", requestId=0)
            self.assertTrue(self.cancelled.wait(3), "cancellation required EOF")

        self.run_pipe(followup(), writer)
        fast, cancelled = replies(out)
        self.assertEqual((fast["id"], fast["result"]["structuredContent"]), ("fast", {"tasks": []}))
        self.assertEqual(cancelled["id"], 0)
        self.assertEqual(cancelled["result"]["structuredContent"],
                         dict(approved=False, status="cancelled", reason="client_disconnected", approval_id=self.aid))

    def test_malformed_or_truncated_409_does_not_cancel(self):
        reg = ToolRegistry(self.hub.client)
        for label, raw in (
            ("invalid_json", b"HTTP/1.1 409 Conflict\r\nContent-Length: 3\r\nConnection: close\r\n\r\n{no"),
            ("truncated", b"HTTP/1.1 409 Conflict\r\nContent-Length: 24\r\nConnection: close\r\n\r\n{\"a\""),
        ):
            with self.subTest(label=label):
                self.hub.reply.reset_mock()
                seen = []
                def _reply(method, path, headers, body, _raw=raw):
                    seen.append((method, path))
                    if path == APPROVALS:
                        return _raw
                    return {"ok": True}
                self.hub.reply.side_effect = _reply
                with self.assertRaises(ToolError) as caught:
                    reg.call("hyperade_request_approval", PROMPT)
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual([x for x in seen if x[1].startswith(APPROVALS)], [("POST", APPROVALS)])

    def test_stdin_eof_cancels_active_approval(self):
        out = BytesIO()
        self.run_pipe([], out)
        result = replies(out)[0]["result"]["structuredContent"]
        self.assertIs(result["approved"], False)
        self.assertEqual(result["reason"], "client_disconnected")

    def test_broken_worker_stdout_cancels_even_while_stdin_is_idle(self):
        reading = Event()
        writer = Mock()

        def broken_pipe(data):
            reading.wait(3)
            raise BrokenPipeError

        writer.write.side_effect = broken_pipe

        def followup():
            yield tool("list_tasks", "fast")
            reading.set()
            self.assertTrue(self.cancelled.wait(3), "broken stdout required another stdin frame")

        self.run_pipe(followup(), writer)
        writer.write.assert_called()
        writer.flush.assert_not_called()

    def test_http_socket_close_cancels_without_server_shutdown(self):
        httpd = self.start(serve_http(self.server, "127.0.0.1", 0))
        with closing(HTTPConnection(*httpd.server_address, timeout=3)) as conn:
            conn.request("POST", "/mcp", tool("request_approval", 0, **PROMPT),
                         {HEADER_TOKEN: TOKEN, "Content-Type": "application/json"})
            self.assertTrue(self.waiting.wait(3))
        self.assert_cancelled()

    def test_http_same_req_id_isolated_across_clients_and_scoped_by_session(self):
        events = {}
        started = {}
        release = Event()
        lock = Lock()

        def call_impl(name, arguments, *, cancel_event=None):
            tag = arguments["tag"]
            with lock:
                events[tag] = cancel_event
                started.setdefault(tag, Event()).set()
            while not release.is_set() and (cancel_event is None or not cancel_event.is_set()):
                release.wait(0.02)
            return {"tag": tag, "cancelled": bool(cancel_event and cancel_event.is_set())}

        registry = ToolRegistry(HubClient(token=TOKEN))
        httpd = self.start(serve_http(McpServer(registry), "127.0.0.1", 0))
        self.addCleanup(release.set)

        def post_sync(payload, extra=None):
            headers = {HEADER_TOKEN: TOKEN, "Content-Type": "application/json", "Connection": "close"} | (extra or {})
            with closing(HTTPConnection(*httpd.server_address, timeout=3)) as conn:
                conn.request("POST", "/mcp", payload, headers)
                with conn.getresponse() as resp:
                    return resp.status, json.loads(resp.read()) if resp.status == 200 else resp.read()

        with patch.object(registry, "call", side_effect=call_impl):
            started["c1"] = Event()
            started["c2"] = Event()
            started["sa"] = Event()
            conn1 = HTTPConnection(*httpd.server_address, timeout=3)
            self.addCleanup(conn1.close)
            conn1.request("POST", "/mcp", tool("list_tasks", 0, tag="c1"),
                          {HEADER_TOKEN: TOKEN, "Content-Type": "application/json"})
            res2 = {}
            t2 = Thread(target=lambda: res2.setdefault("v", post_sync(tool("list_tasks", 0, tag="c2"))))
            t2.start()
            self.assertTrue(started["c1"].wait(3) and started["c2"].wait(3))
            conn1.close()
            self.assertTrue(events["c1"].wait(3))
            Event().wait(0.1)
            self.assertFalse(events["c2"].is_set())

            resa = {}
            ta = Thread(target=lambda: resa.setdefault(
                "v", post_sync(tool("list_tasks", 0, tag="sa"), {"Mcp-Session-Id": "sess-a"})))
            ta.start()
            self.assertTrue(started["sa"].wait(3))
            # ping with same id in same session succeeds and does not disturb inflight tool call.
            self.assertEqual(post_sync(frame("ping", 0), {"Mcp-Session-Id": "sess-a"}),
                             (200, {"jsonrpc": "2.0", "id": 0, "result": {}}))
            # Duplicate tools/call id=0 in same session is rejected with -32600 and Connection: close.
            dup_body_bytes = tool("list_tasks", 0, tag="dup")
            with closing(HTTPConnection(*httpd.server_address, timeout=3)) as dup_conn:
                dup_conn.request("POST", "/mcp", dup_body_bytes, {
                    HEADER_TOKEN: TOKEN, "Content-Type": "application/json",
                    "Connection": "keep-alive", "Mcp-Session-Id": "sess-a",
                })
                with dup_conn.getresponse() as dup_resp:
                    self.assertEqual(dup_resp.status, 200)
                    self.assertEqual((dup_resp.getheader("Connection") or "").lower(), "close")
                    self.assertEqual(json.loads(dup_resp.read())["error"]["code"], -32600)
            self.assertFalse(events["sa"].is_set())
            # Cancel from another session does not affect sess-a.
            self.assertEqual(post_sync(frame("notifications/cancelled", requestId=0),
                                       {"Mcp-Session-Id": "sess-b"}), (202, b""))
            self.assertFalse(events["sa"].is_set())
            # Cancel from matching session cancels sess-a only.
            self.assertEqual(post_sync(frame("notifications/cancelled", requestId=0),
                                       {"Mcp-Session-Id": "sess-a"}), (202, b""))
            self.assertTrue(events["sa"].wait(3))
            self.assertFalse(events["c2"].is_set())
            release.set()
            t2.join(timeout=3)
            ta.join(timeout=3)
        self.assertEqual(res2["v"][1]["result"]["structuredContent"], {"tag": "c2", "cancelled": False})

    def test_http_peer_disconnect_with_trailing_bytes_does_not_spin(self):
        started, got_cancel = Event(), []
        calls = [0]
        orig_check = mcp_server_mod._McpHttpHandler._peer_disconnected

        def counted_check(handler):
            calls[0] += 1
            return orig_check(handler)

        def call_impl(name, arguments, *, cancel_event=None):
            got_cancel.append(cancel_event)
            started.set()
            cancel_event.wait(5)
            return {}

        registry = ToolRegistry(HubClient(token=TOKEN))
        httpd = self.start(serve_http(McpServer(registry), "127.0.0.1", 0))
        body = tool("list_tasks", 1)
        req = (
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{httpd.server_port}\r\n"
            f"{HEADER_TOKEN}: {TOKEN}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        with patch.object(registry, "call", side_effect=call_impl), \
                patch.object(mcp_server_mod._McpHttpHandler, "_peer_disconnected", counted_check):
            sock = socket.create_connection(httpd.server_address, timeout=3)
            self.addCleanup(sock.close)
            sock.sendall(req)
            self.assertTrue(started.wait(3))
            before = calls[0]
            sock.sendall(b"POST /mcp HTTP/1.1\r\n\r\n")
            Event().wait(0.15)
            self.assertFalse(got_cancel[0].is_set())
            self.assertLessEqual(calls[0] - before, 10)
            sock.close()
            self.assertTrue(got_cancel[0].wait(3))

    def test_http_peer_drain_never_exceeds_64_kib(self):
        reads = []
        handler = mcp_server_mod._McpHttpHandler.__new__(mcp_server_mod._McpHttpHandler)
        handler._drained = 100
        left = [70000]
        timeout = [30.0]

        class FakeSock:
            def gettimeout(self):
                return timeout[0]

            def settimeout(self, value):
                timeout[0] = value

            def recv(self, n):
                reads.append(n)
                take = min(n, left[0])
                left[0] -= take
                return b"x" * take

        handler.connection = FakeSock()
        with patch.object(mcp_server_mod.select, "select", side_effect=lambda r, w, x, t: (r, [], [])):
            self.assertTrue(handler._peer_disconnected())
        self.assertEqual(handler._drained, 65536)
        self.assertEqual(100 + sum(reads), 65536)
        self.assertEqual(reads[-1], (65536 - 100) % 4096)

    def test_http_slot_held_until_slow_worker_exits(self):
        started, release = Event(), Event()
        self.addCleanup(release.set)

        def slow_call(name, arguments, *, cancel_event=None):
            started.set()
            release.wait(5)
            return {}

        registry = ToolRegistry(HubClient(token=TOKEN))
        httpd = self.start(serve_http(McpServer(registry), "127.0.0.1", 0))
        httpd._slots = BoundedSemaphore(1)
        with patch.object(mcp_server_mod, "_WORKER_JOIN_TIMEOUT", 0.05), \
                patch.object(registry, "call", side_effect=slow_call):
            conn = HTTPConnection(*httpd.server_address, timeout=3)
            conn.request("POST", "/mcp", tool("list_tasks", 1),
                         {HEADER_TOKEN: TOKEN, "Content-Type": "application/json"})
            self.assertTrue(started.wait(3))
            conn.close()
            Event().wait(0.2)
            # Handler exited after join timeout, yet worker still holds the single slot.
            self.assertFalse(httpd._slots.acquire(blocking=False))
            release.set()
            acquired = httpd._slots.acquire(timeout=3)
            self.assertTrue(acquired)
            httpd._slots.release()


class ToolTests(ServerCase):
    def setUp(self):
        self.hub = Mock(spec=HubClient)
        self.request = self.hub.request_json
        self.registry = ToolRegistry(self.hub, allow_spawn=True)

    def test_nodes_allowlist_at_both_levels(self):
        caps = dict(steer=True, approvals=False, media=True, models=False, workspaces=True)
        adapter = dict(id="codex", display_name="Codex", status="ready", online=True,
                       version="1", capabilities=dict(caps, token="secret", url="http://x", extra="no", steer_bad=1))
        bad_adapter = dict(id="bad", capabilities=["tools", "secret"])
        node = dict(id="peer", name="Peer", online=True, rtt_ms=14, transport="direct")
        private = dict(url="private", public_key="key", token="secret", secrets=["hidden"])
        row = dict(node, **private, adapters=[dict(adapter, **private), bad_adapter, "other", None])
        self.request.return_value = 200, {"nodes": [row, None], **private}
        expected_adapter = dict(adapter, capabilities=caps)
        self.assertEqual(self.registry.call("hyperade_list_nodes", {}),
                         {"nodes": [dict(node, adapters=[expected_adapter, {"id": "bad", "capabilities": {}}, "other"])]})
        self.request.assert_called_once_with("GET", "/api/mesh/state")

    def test_task_filters_and_validation_before_request(self):
        filters = dict(node_id="peer", adapter_id="codex", state="WAITING_APPROVAL")
        self.request.return_value = 200, {"tasks": [filters], "extra": 1}
        self.assertEqual(self.registry.call("hyperade_list_tasks", filters), {"tasks": [filters]})
        for bad in ({"state": "UNKNOWN"}, {"state": []}, {"node_id": "../peer"},
                    {"adapter_id": "a&state=DONE"}, {"unexpected": True}):
            with self.subTest(bad=bad), self.tool_error(400, "invalid_arguments"):
                self.registry.call("hyperade_list_tasks", bad)
        self.request.assert_called_once_with("GET", "/api/tasks?node_id=peer&adapter_id=codex&state=WAITING_APPROVAL")

    def test_prepare_then_apply_handoff_translates_target_fields(self):
        diff = "--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n"
        args = target(diff)
        record = args["handoff"]
        source = dict(node_id="local", adapter_id="codex", thread_id="t1", workspace_id="src",
                      done_items=record["done_items"], next_step=record["next_step"],
                      open_questions=[], constraints=[], include_patch=True)
        prepared = {"handoff": record, "patch": diff, "warnings": ["redacted"]}
        self.request.side_effect = [(200, prepared), (201, {"applied": True})]
        result = self.registry.call("hyperade_create_handoff", source)
        self.assertEqual(result, dict(prepared, patch_sha256=record["patch_sha256"]))
        self.request.assert_called_once_with("POST", "/api/handoff/prepare", body=source,
                                             max_bytes=17 * MIB, timeout=60)
        flags = dict(use_worktree=True, allow_base_mismatch=False)
        self.assertEqual(self.registry.call("hyperade_apply_handoff", args | flags), {"applied": True})
        expected = dict(target_node_id="peer", adapter_id="review", workspace_id="dest",
                        handoff=record, patch=diff, **flags)
        self.request.assert_called_with("POST", "/api/handoff/apply", body=expected, timeout=60)

    def test_invalid_handoff_schema_arguments_and_patch_byte_limit(self):
        source = dict(node_id="local", adapter_id="codex", thread_id="t1", done_items=[], next_step="test")
        for bad in ({"done_items": [1]}, {"include_patch": 1}, {"next_step": "  "}):
            with self.subTest(bad=bad), self.tool_error(400, "invalid_arguments"):
                self.registry.call("hyperade_create_handoff", source | bad)
        args = target("diff")
        for bad in ({"schema_version": 2}, {"repo_ref": {}}, {"patch_sha256": "bad"}, {"extra": 1}):
            with self.subTest(bad=bad), self.tool_error(400, "invalid_handoff"):
                self.registry.call("hyperade_apply_handoff", dict(args, handoff=args["handoff"] | bad))
        with self.tool_error(400, "invalid_arguments"):
            self.registry.call("hyperade_apply_handoff", dict(args, patch="x" * (16 * MIB - 1) + "é"))
        self.request.assert_not_called()

    def test_handoff_input_parity_and_explicit_null_booleans(self):
        base = dict(node_id="local", adapter_id="codex", thread_id="t" * 1000, workspace_id="w" * 1000,
                    done_items=["a" * 4096], open_questions=["b" * 4096], constraints=["c" * 4096],
                    next_step="d" * 8192)
        empty_record = dict(handoff("x"), patch_sha256=None, patch_bytes=0)
        self.request.side_effect = [(200, {"handoff": empty_record, "patch": None, "warnings": []}),
                                    (200, {"applied": True})]
        self.assertEqual(self.registry.call("hyperade_create_handoff", base),
                         {"handoff": empty_record, "patch_sha256": None, "warnings": []})
        apply_args = dict(target("diff"), target_workspace_id="w" * 1000)
        self.assertEqual(self.registry.call("hyperade_apply_handoff", apply_args), {"applied": True})
        self.request.reset_mock()
        for bad in ({"done_items": ["a" * 4097]}, {"open_questions": None}, {"constraints": None},
                    {"next_step": "d" * 8193}, {"include_patch": None}, {"workspace_id": None}):
            with self.subTest(create=bad), self.tool_error(400, "invalid_arguments"):
                self.registry.call("hyperade_create_handoff", base | bad)
        for bad in ({"use_worktree": None}, {"allow_base_mismatch": None}, {"patch": None}):
            with self.subTest(apply=bad), self.tool_error(400, "invalid_arguments"):
                self.registry.call("hyperade_apply_handoff", apply_args | bad)
        with self.tool_error(400, "invalid_arguments"):
            self.registry.call("hyperade_apply_handoff",
                               dict(apply_args, handoff=empty_record, patch=None))
        self.request.assert_not_called()

    def test_create_handoff_validates_response_envelope_and_patch_integrity(self):
        source = dict(node_id="local", adapter_id="codex", thread_id="t1", done_items=[], next_step="test")
        record = handoff("diff")
        empty_record = dict(record, patch_sha256=None, patch_bytes=0)
        for bad_resp in (
            {"handoff": record | {"env": {"SECRET": "1"}}, "patch": "diff"},
            {"handoff": {"schema_version": 1}, "patch": "diff"},
            {"handoff": record, "patch": "tampered"},
            {"handoff": dict(record, patch_bytes=99), "patch": "diff"},
            {"handoff": record, "patch": None},
            {"handoff": empty_record, "patch": "unexpected"},
            {"handoff": record, "patch": "diff", "warnings": "not-a-list"},
            {"handoff": record, "patch": "diff", "warnings": None},
        ):
            with self.subTest(bad_resp=list(bad_resp)), self.tool_error(502, "invalid_hub_response"):
                self.request.return_value = 200, bad_resp
                self.registry.call("hyperade_create_handoff", source)

    def test_only_explicit_approval_returns_true(self):
        for state in ("approved", "denied", "cancelled"):
            with self.subTest(state=state), patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24):
                self.request.reset_mock()
                active_snapshots = []

                def step(method, path, **kwargs):
                    active_snapshots.append(set(self.registry._active_approvals))
                    if method == "POST":
                        return 201, {"id": AID}
                    return (200, {"id": AID, "status": "pending"}) if len(active_snapshots) == 2 else (200, {"id": AID, "status": state})

                self.request.side_effect = step
                result = self.registry.call("hyperade_request_approval", PROMPT)
                self.registry.cancel_active()
                self.assertEqual(active_snapshots, [{CID}, {AID}, {AID}])
                self.assertEqual(self.registry._active_approvals, set())
                self.assertIs(result["approved"], state == "approved")
                self.assertEqual(result, dict(approved=state == "approved", status=state, approval_id=AID))
                self.assertEqual(self.request.call_args_list, [
                    call("POST", APPROVALS, body=PROMPT | {"client_id": CID}, timeout=None, cancel_event=None),
                    call("GET", WAIT, timeout=30, cancel_event=None),
                    call("GET", WAIT, timeout=30, cancel_event=None),
                ])

    def test_approval_deadline_cancels_after_pending_or_poll_timeout(self):
        self.registry.approval_timeout = 0.25
        for poll in ((200, {"id": AID, "status": "pending"}), ToolError(504, "hub_timeout", "timeout")):
            with (self.subTest(poll=poll), patch("hyperade_mcp_server.tools.time") as clock,
                  patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24)):
                clock.monotonic.side_effect = [0, 0, 0, 0.25]
                self.request.reset_mock()
                self.request.side_effect = [(201, {"id": AID}), poll, (200, {})]
                result = self.registry.call("hyperade_request_approval", PROMPT)
                self.assertEqual(result, dict(approved=False, status="cancelled", reason="timeout", approval_id=AID))
                self.assertEqual(self.request.call_args_list, [
                    call("POST", APPROVALS, body=PROMPT | {"client_id": CID}, timeout=0.25, cancel_event=None),
                    call("GET", WAIT, timeout=0.25, cancel_event=None),
                    call("POST", CANCEL, timeout=3),
                ])

    def test_approval_long_poll_rechecks_cancel_deadline_id_and_tiny_timeout(self):
        with patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24):
            # Late cancel after GET returned approved.
            cancel = Event()
            def approve_and_cancel(method, path, **kwargs):
                if method == "POST" and path == APPROVALS:
                    return 201, {"id": AID}
                if method == "GET":
                    cancel.set()
                    return 200, {"id": AID, "status": "approved"}
                return 200, {}
            self.request.side_effect = approve_and_cancel
            res = self.registry.call("hyperade_request_approval", PROMPT, cancel_event=cancel)
            self.assertEqual(res, dict(approved=False, status="cancelled", reason="client_disconnected", approval_id=AID))
            self.request.assert_called_with("POST", CANCEL, timeout=3)

            # Tiny remaining time (0.01 < 0.05) is NOT clamped up, and late deadline overrides approved.
            self.registry.approval_timeout = 0.01
            with patch("hyperade_mcp_server.tools.time") as clock:
                clock.monotonic.side_effect = [0, 0, 0, 0.02]
                self.request.reset_mock()
                self.request.side_effect = [(201, {"id": AID}), (200, {"id": AID, "status": "approved"}), (200, {})]
                res = self.registry.call("hyperade_request_approval", PROMPT)
            self.assertEqual(res, dict(approved=False, status="cancelled", reason="timeout", approval_id=AID))
            self.assertAlmostEqual(self.request.call_args_list[1].kwargs["timeout"], 0.01)

            # Mismatched approval ID fails closed.
            self.registry.approval_timeout = None
            self.request.reset_mock()
            self.request.side_effect = [(201, {"id": AID}), (200, {"id": "ext-" + "c" * 24, "status": "approved"}), (200, {})]
            res = self.registry.call("hyperade_request_approval", PROMPT)
            self.assertEqual(res, dict(approved=False, status="cancelled", reason="hub_error", approval_id=AID))
            self.request.assert_called_with("POST", CANCEL, timeout=3)

    def test_approval_lost_create_response_cancels_pregenerated_id(self):
        with patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24):
            self.request.side_effect = [ToolError(503, "hub_unavailable", "lost 201"), (200, {})]
            with self.tool_error(503, "hub_unavailable"):
                self.registry.call("hyperade_request_approval", PROMPT)
            self.assertEqual(self.request.call_args_list, [
                call("POST", APPROVALS, body=PROMPT | {"client_id": CID}, timeout=None, cancel_event=None),
                call("POST", CANCEL_CID, timeout=3),
            ])
            self.assertEqual(self.registry._active_approvals, set())

            self.request.reset_mock()
            self.request.side_effect = [mcp_tools_mod._Cancelled(), (200, {})]
            res = self.registry.call("hyperade_request_approval", PROMPT, cancel_event=Event())
            self.assertEqual(res, dict(approved=False, status="cancelled", reason="client_disconnected", approval_id=CID))
            self.request.assert_called_with("POST", CANCEL_CID, timeout=3)

            # Explicit 409 duplicate does not cancel an existing approval.
            self.request.reset_mock()
            self.request.side_effect = [ToolError(409, "duplicate_approval_id", "dup")]
            with self.tool_error(409, "duplicate_approval_id"):
                self.registry.call("hyperade_request_approval", PROMPT)
            self.assertEqual(len(self.request.call_args_list), 1)

    def test_hub_errors_fail_closed_even_when_cancel_also_fails(self):
        offline = ToolError(503, "hub_unavailable", "offline")
        for poll, reason in ((offline, "hub_unavailable"), ((502, {"id": AID, "status": "approved"}), "hub_error"),
                             ((200, None), "hub_error")):
            with self.subTest(poll=poll), patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24):
                self.request.side_effect = [(201, {"id": AID}), poll, offline]
                result = self.registry.call("hyperade_request_approval", PROMPT)
                self.assertEqual(result, dict(approved=False, status="cancelled", reason=reason, approval_id=AID))
                self.request.assert_called_with("POST", CANCEL, timeout=3)

    def test_invalid_approval_input_and_untrusted_id(self):
        for bad in ({"title": "line\nbreak"}, {"risk_level": "safe"}, {"command": "a\0b"}):
            with self.subTest(bad=bad), self.tool_error(400, "invalid_arguments"):
                self.registry.call("hyperade_request_approval", PROMPT | bad)
        with patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24):
            self.request.side_effect = [(201, {"id": "../bad"}), (200, {})]
            with self.tool_error(502, "invalid_hub_response"):
                self.registry.call("hyperade_request_approval", PROMPT)
        self.assertEqual(self.request.call_args_list, [
            call("POST", APPROVALS, body=PROMPT | {"client_id": CID}, timeout=None, cancel_event=None),
            call("POST", CANCEL_CID, timeout=3),
        ])
        for bad_reply in ((200, {"id": AID}), (202, {"id": AID}), (201, {"id": CID}), (201, [])):
            with self.subTest(bad_reply=bad_reply), patch.object(mcp_tools_mod.secrets, "token_hex", return_value="e" * 24):
                self.request.reset_mock()
                self.request.side_effect = [bad_reply, (200, {})]
                with self.tool_error(502, "invalid_hub_response"):
                    self.registry.call("hyperade_request_approval", PROMPT)
                self.assertEqual(self.request.call_args_list, [
                    call("POST", APPROVALS, body=PROMPT | {"client_id": CID}, timeout=None, cancel_event=None),
                    call("POST", CANCEL_CID, timeout=3),
                ])

    def test_spawn_uses_new_workspace_for_turn(self):
        tree = {"workspace_id": "isolated", "branch": "hyperade/test"}
        self.request.side_effect = [(201, tree), (200, {"thread_id": "thread", "turn_id": "turn"})]
        options = dict(model="test", effort="low")
        result = self.registry.call("hyperade_spawn_worker", dict(WORKER, use_worktree=True, **options))
        task = self.request.call_args_list[0].kwargs["body"]["task_id"]
        self.assertRegex(task, r"^mcp-[0-9a-f]{12}$")
        self.assertEqual(self.request.call_args_list, [
            call("POST", AGENT + "/worktrees", body=dict(workspace_id="base", task_id=task),
                 timeout=60, cancel_event=None),
            call("POST", AGENT + "/turns", timeout=60, cancel_event=None,
                 body=dict(workspace_id="isolated", prompt=WORKER["prompt"], **options)),
        ])
        self.assertEqual(result, dict(node_id="local", adapter_id="codex", workspace_id="isolated",
                                      thread_id="thread", turn_id="turn", task_id="turn",
                                      worktree_branch=tree["branch"]))

    def test_spawn_without_worktree_only_starts_turn(self):
        self.request.return_value = 200, {"thread_id": "t"}
        result = self.registry.call("hyperade_spawn_worker", dict(WORKER, use_worktree=False))
        self.request.assert_called_once_with("POST", AGENT + "/turns", timeout=60, cancel_event=None,
                                             body=dict(workspace_id="base", prompt=WORKER["prompt"]))
        self.assertEqual(result["workspace_id"], "base")
        self.assertNotIn("worktree_branch", result)

    def test_spawn_validates_model_effort_and_use_worktree_before_worktree(self):
        for bad in ({"model": ""}, {"model": "  "}, {"model": None},
                    {"effort": ""}, {"effort": None}, {"use_worktree": None}):
            with self.subTest(bad=bad), self.tool_error(400, "invalid_arguments"):
                self.registry.call("hyperade_spawn_worker", WORKER | bad)
        self.request.assert_not_called()

    def test_spawn_cancel_during_worktree_skips_turns_and_leaves_worktree_intact(self):
        cancel = Event()
        def create_and_cancel(method, path, **kwargs):
            cancel.set()
            return 201, {"workspace_id": "isolated"}
        self.request.side_effect = create_and_cancel
        with self.assertRaises(ToolError) as caught:
            self.registry.call("hyperade_spawn_worker", WORKER, cancel_event=cancel)
        self.assertEqual((caught.exception.status, caught.exception.code), (499, "cancelled"))
        self.assertIn("left intact", str(caught.exception))
        self.assertEqual([c.args for c in self.request.call_args_list], [("POST", AGENT + "/worktrees")])

    def test_turn_failure_preserves_worktree_and_reports_task_id(self):
        self.request.side_effect = [(201, {"workspace_id": "isolated"}), (409, {"error": "thread_busy"})]
        with self.assertRaises(ToolError) as caught:
            self.registry.call("hyperade_spawn_worker", WORKER)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "thread_busy"))
        self.assertEqual([c.args for c in self.request.call_args_list],
                         [("POST", AGENT + "/worktrees"), ("POST", AGENT + "/turns")])
        self.assertIn(self.request.call_args_list[0].kwargs["body"]["task_id"], str(caught.exception))
        self.assertIn("left intact", str(caught.exception))


class DropTests(ServerCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.file = self.root / "payload.bin"
        self.data = b"a\x00b\r\ncdefg"
        self.file.write_bytes(self.data)

    def send(self, hub, path, *, cancel_event=None):
        return ToolRegistry(hub).call("hyperade_drop_send", dict(target_node_id="peer", local_path=str(path)),
                                      cancel_event=cancel_event)

    def _init_ok(self, chunk_size=4):
        return {"session_id": SESSION, "node_id": "peer", "name": self.file.name,
                "size": len(self.data), "chunk_size": chunk_size}

    def _chunk_ok(self, received):
        return {"ok": True, "session_id": SESSION, "received": received, "size": len(self.data)}

    def _finish_ok(self, saved_at=1700000000.5):
        return {"ok": True, "node_id": "peer", "name": self.file.name,
                "size": len(self.data), "saved_at": saved_at}

    def test_streams_negotiated_chunks_with_offsets_and_hashes(self):
        hub = self.listener()
        hub.reply.side_effect = [
            self._init_ok(4),
            self._chunk_ok(4), self._chunk_ok(8), self._chunk_ok(len(self.data)),
            self._finish_ok(1700000000.5),
        ]
        result = self.send(hub.client, self.file)
        self.assertEqual(result, dict(ok=True, node_id="peer", name=self.file.name, size=len(self.data),
                                      sha256=hashlib.sha256(self.data).hexdigest(), saved_at=1700000000.5))
        init, *chunks, finish = hub.reply.call_args_list
        self.assertEqual(len(hub.probes), 5)
        self.assertTrue(all(HEADER_TOKEN not in probe for probe in hub.probes))
        self.assertEqual(init.args[:2], ("POST", DROP + "/init"))
        self.assertEqual(json.loads(init.args[3]), {"name": self.file.name, "size": len(self.data)})
        self.assertEqual(len(chunks), 3)
        for index, chunk in enumerate(chunks):
            method, path, headers, body = chunk.args
            self.assertEqual((method, path), ("POST", DROP + "/chunk"))
            self.assertEqual(body, self.data[4 * index:4 * index + 4])
            self.assertEqual(headers[HEADER_TOKEN], TOKEN)
            self.assertEqual(headers[HEADER_SESSION], SESSION)
            self.assertEqual(headers[HEADER_OFFSET], str(4 * index))
            self.assertEqual(headers["X-HyperADE-Content-SHA256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(finish.args[:2], ("POST", DROP + "/finish"))
        self.assertEqual(json.loads(finish.args[3]), {"session_id": SESSION})

    def test_mid_upload_truncation_cancels_instead_of_finishing(self):
        hub = self.listener()
        truncated = [False]
        orig_read = os.read

        def reply(method, path, headers, body):
            if path == DROP + "/init":
                if os.name == "nt":
                    # Directory.open_read denies in-place write sharing on Windows.
                    with self.assertRaises(PermissionError):
                        self.file.write_bytes(b"short")
                return self._init_ok(4)
            if path == DROP + "/chunk":
                truncated[0] = True
                return self._chunk_ok(int(headers[HEADER_OFFSET]) + len(body))
            return {"ok": True}

        def read_with_truncation(fd, n):
            if truncated[0]:
                return b""
            return orig_read(fd, n)

        hub.reply.side_effect = reply
        with patch.object(mcp_tools_mod.os, "read", side_effect=read_with_truncation), \
                self.tool_error(409, "file_changed"):
            self.send(hub.client, self.file)
        self.assertEqual([c.args[:2] for c in hub.reply.call_args_list],
                         [("POST", DROP + suffix) for suffix in ("/init", "/chunk", "/cancel")])
        self.assertEqual(json.loads(hub.reply.call_args.args[3]), {"session_id": SESSION})

    def test_same_size_cross_chunk_mutation_fails_digest_check(self):
        hub = self.listener()
        mutated = [False]
        orig_read = os.read

        def reply(method, path, headers, body):
            if path == DROP + "/init":
                return self._init_ok(4)
            if path == DROP + "/chunk":
                if int(headers[HEADER_OFFSET]) == 0:
                    mutated[0] = True
                    return self._chunk_ok(4)
                return None
            return {"ok": True}

        def read_with_mutation(fd, n):
            data = orig_read(fd, n)
            return b"Z" * len(data) if mutated[0] and data else data

        hub.reply.side_effect = reply
        with patch.object(mcp_tools_mod.os, "read", side_effect=read_with_mutation), \
                self.tool_error(409, "file_changed"):
            self.send(hub.client, self.file)
        paths = [c.args[1] for c in hub.reply.call_args_list]
        self.assertIn(DROP + "/cancel", paths)
        self.assertNotIn(DROP + "/finish", paths)

    def test_drop_rejects_incomplete_or_mismatched_receipts(self):
        cases = (
            [{"session_id": SESSION, "node_id": "other", "name": self.file.name, "size": len(self.data), "chunk_size": 4}],
            [{"session_id": SESSION, "node_id": "peer", "name": self.file.name, "size": len(self.data), "chunk_size": 0}],
            [self._init_ok(4), {}],
            [self._init_ok(4), {"ok": False, "session_id": SESSION, "received": 4, "size": len(self.data)}],
            [self._init_ok(4), {"ok": True, "session_id": SESSION, "received": 3, "size": len(self.data)}],
            [self._init_ok(16), self._chunk_ok(len(self.data)), {}],
            [self._init_ok(16), self._chunk_ok(len(self.data)), self._finish_ok(saved_at=0)],
            [self._init_ok(16), self._chunk_ok(len(self.data)), {"ok": True, "node_id": "peer", "name": "a", "size": len(self.data), "saved_at": "now"}],
            [self._init_ok(16), self._chunk_ok(len(self.data)), dict(self._finish_ok(), ok=False)],
        )
        for seq in cases:
            with self.subTest(seq=seq):
                hub = self.listener()
                hub.reply.side_effect = [*seq, {"ok": True}]
                with self.tool_error(502, "invalid_hub_response"):
                    self.send(hub.client, self.file)
                paths = [c.args[1] for c in hub.reply.call_args_list]
                if DROP + "/finish" not in paths:
                    self.assertIn(DROP + "/cancel", paths)

    def test_drop_cancel_between_chunks_cancels_session(self):
        hub = self.listener()
        cancel = Event()

        def reply(method, path, headers, body):
            if path == DROP + "/init":
                return self._init_ok(4)
            if path == DROP + "/chunk":
                cancel.set()
                return self._chunk_ok(4)
            return {"ok": True}

        hub.reply.side_effect = reply
        with self.tool_error(499, "cancelled"):
            self.send(hub.client, self.file, cancel_event=cancel)
        paths = [c.args[1] for c in hub.reply.call_args_list]
        self.assertEqual(paths, [DROP + "/init", DROP + "/chunk", DROP + "/cancel"])

    def test_drop_cancel_while_reading_init_response_still_cancels_session(self):
        hub = self.listener()
        cancel = Event()

        def reply(method, path, headers, body):
            if path == DROP + "/init":
                cancel.set()
                Event().wait(0.05)
                return self._init_ok(4)
            return {"ok": True}

        hub.reply.side_effect = reply
        with self.tool_error(499, "cancelled"):
            self.send(hub.client, self.file, cancel_event=cancel)
        self.assertEqual([c.args[:2] for c in hub.reply.call_args_list],
                         [("POST", DROP + "/init"), ("POST", DROP + "/cancel")])
        self.assertEqual(json.loads(hub.reply.call_args.args[3]), {"session_id": SESSION})

    def test_large_chunk_mutated_before_send_transmits_zero_chunk_bytes(self):
        hub = self.listener()
        big = self.root / "big.bin"
        big_data = b"A" * (70 * 1024)
        big.write_bytes(big_data)
        self.file, self.data = big, big_data
        prehash_done = [False]
        mutated = [False]
        orig_read = os.read
        orig_lseek = os.lseek

        def read_with_late_mutation(fd, n):
            pos = orig_lseek(fd, 0, os.SEEK_CUR)
            data = orig_read(fd, n)
            if not prehash_done[0] and data == b"":
                prehash_done[0] = True
                return data
            if prehash_done[0] and data and pos + len(data) > 65536:
                mutated[0] = True
                return data[:-1] + b"Z"
            return data

        hub.reply.side_effect = [self._init_ok(128 * 1024), {"ok": True}]
        with patch.object(mcp_tools_mod.os, "read", side_effect=read_with_late_mutation), \
                self.tool_error(409, "file_changed"):
            self.send(hub.client, big)
        self.assertTrue(mutated[0])
        self.assertEqual([c.args[:2] for c in hub.reply.call_args_list],
                         [("POST", DROP + "/init"), ("POST", DROP + "/cancel")])
        self.assertEqual(len(hub.probes), 2)

    def test_drop_renews_session_status_during_long_prehash_and_caps_chunks(self):
        hub = self.listener()
        ticks = [0.0]

        def fake_monotonic():
            ticks[0] += 35.0
            return ticks[0]

        status_ok = {"ok": True, "session_id": SESSION, "node_id": "peer", "name": self.file.name,
                     "size": len(self.data), "received": 0, "chunk_size": 4, "busy": False}

        def reply(method, path, headers, body):
            if path == DROP + "/init":
                return self._init_ok(4)
            if path == DROP + "/status":
                self.assertEqual(json.loads(body), {"session_id": SESSION})
                return status_ok
            if path == DROP + "/chunk":
                return self._chunk_ok(int(headers[HEADER_OFFSET]) + len(body))
            if path == DROP + "/finish":
                return self._finish_ok()
            return {"ok": True}

        hub.reply.side_effect = reply
        with patch.object(mcp_tools_mod.time, "monotonic", side_effect=fake_monotonic):
            result = self.send(hub.client, self.file)
        self.assertTrue(result["ok"])
        paths = [c.args[:2] for c in hub.reply.call_args_list]
        self.assertIn(("POST", DROP + "/status"), paths)
        self.assertLess(paths.index(("POST", DROP + "/status")), paths.index(("POST", DROP + "/chunk")))

        hub2 = self.listener()
        hub2.reply.side_effect = [self._init_ok(4), {"ok": True}]
        with patch.object(mcp_tools_mod, "_MAX_DROP_CHUNKS", 2), \
                self.tool_error(502, "invalid_hub_response"):
            self.send(hub2.client, self.file)
        self.assertEqual([c.args[:2] for c in hub2.reply.call_args_list],
                         [("POST", DROP + "/init"), ("POST", DROP + "/cancel")])

    def test_drop_renew_accepts_store_prefix_sha256_and_finishes(self):
        dest = self.root / "received"
        dest.mkdir()
        store = DropSessionStore(dest, node_id="peer")
        self.addCleanup(store.close)
        hub = self.listener()
        prefixes = []

        def reply(method, path, headers, body):
            if path == DROP + "/chunk":
                return store.chunk(headers[HEADER_SESSION], int(headers[HEADER_OFFSET]), len(body), BytesIO(body))
            if path == DROP + "/init":
                return store.init(json.loads(body))
            sid = json.loads(body)["session_id"]
            if path == DROP + "/status":
                code, receipt = store.status(sid)
                prefixes.append(receipt.get("prefix_sha256"))
                return code, receipt
            return {DROP + "/finish": store.finish, DROP + "/cancel": store.cancel}[path](sid)

        hub.reply.side_effect = reply
        with patch.object(mcp_tools_mod, "_DROP_RENEW_INTERVAL", 0):
            result = self.send(hub.client, self.file)
        self.assertEqual(set(prefixes), {hashlib.sha256(b"").hexdigest()})
        self.assertEqual(result["sha256"], hashlib.sha256(self.data).hexdigest())
        self.assertEqual((dest / self.file.name).read_bytes(), self.data)
        self.assertNotIn(DROP + "/cancel", [c.args[1] for c in hub.reply.call_args_list])

    def test_drop_renew_rejects_invalid_prefix_or_keys_before_upload(self):
        status = dict(self._init_ok(), ok=True, received=0, busy=False)
        bad = [dict(status, prefix_sha256=value) for value in (
            None, False, 123, [], "", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 64 + "\n")]
        valid = dict(status, prefix_sha256="f" * 64)
        bad.extend((dict(status, extra=1), dict(valid, extra=1),
                    {k: v for k, v in valid.items() if k != "busy"}))
        for receipt in bad:
            hub = Mock(spec=HubClient)
            hub.request_json.side_effect = [(201, self._init_ok()), (200, receipt), (200, {"ok": True})]
            with self.subTest(receipt=receipt), patch.object(mcp_tools_mod, "_DROP_RENEW_INTERVAL", 0):
                with self.tool_error(502, "invalid_hub_response"):
                    self.send(hub, self.file)
                hub.send_chunk.assert_not_called()
                self.assertEqual([c.args[1] for c in hub.request_json.call_args_list],
                                 [DROP + "/init", DROP + "/status", DROP + "/cancel"])
                self.assertEqual(hub.request_json.call_args.kwargs["body"], {"session_id": SESSION})

    def test_drop_rejects_expanded_sensitive_parent_or_short_name_alias(self):
        hub = Mock(spec=HubClient)

        class ExpandedParent(Directory):
            def __init__(self, path):
                super().__init__(path)
                self.path = path.parent / "node_modules"

        with patch.object(mcp_tools_mod, "Directory", ExpandedParent), self.tool_error(403, "unsafe_path"):
            self.send(hub, self.file)

        @contextmanager
        def reject_alias(self_dir, name, **kwargs):
            raise OSError("Not a plain local path")
            yield  # pragma: no cover

        with patch.object(Directory, "open_read", reject_alias), self.tool_error(403, "unsafe_path"):
            self.send(hub, self.file)
        hidden_dir = self.root / ".hidden"
        hidden_dir.mkdir()
        hidden_child = hidden_dir / "report.txt"
        hidden_child.write_bytes(self.data)
        with self.tool_error(403, "unsafe_path"):
            self.send(hub, hidden_child)

        class ExpandedHiddenParent(Directory):
            def __init__(self, path):
                super().__init__(path)
                self.path = path.parent / ".hidden"

        with patch.object(mcp_tools_mod, "Directory", ExpandedHiddenParent), self.tool_error(403, "unsafe_path"):
            self.send(hub, self.file)
        hub.request_json.assert_not_called()

    def test_empty_traversal_hidden_and_sensitive_files_never_start_upload(self):
        hub = Mock(spec=HubClient)
        empty = self.root / "empty"
        empty.touch()
        with self.tool_error(400, "invalid_request"):
            self.send(hub, empty)
        for path in ("", self.root / "child" / ".." / self.file.name):
            with self.subTest(path=path), self.tool_error(400, "invalid_path"):
                self.send(hub, path)
        for name in (".hidden", ".env", ".env.local", "private.PEM", "nodes.json", "notify.json", "secrets.json"):
            path = self.root / name
            path.write_bytes(self.data)
            with self.subTest(name=name), self.tool_error(403, "unsafe_path"):
                self.send(hub, path)
        hub.request_json.assert_not_called()

    def test_private_files_rejected_before_open_or_upload(self):
        hub = Mock(spec=HubClient)
        with patch.object(mcp_tools_mod, "Directory") as opened:
            for name in ("BRIDGE.json", "tracker.json", "Channels.JSON", ".hyperade-private/report.txt",
                         ".credentials.json", "credentials.json", "oauth_creds.json", "AUTH.JSON",
                         *(f".{agent}{suffix}" for agent in ("codex", "claude") for suffix in (".json", "/a.txt"))):
                with self.subTest(name=name), self.tool_error(403, "unsafe_path"):
                    self.send(hub, self.root / name)
            opened.assert_not_called()
        self.assertEqual(hub.mock_calls, [])

    def check_link(self, link):
        alias = self.root / "alias.bin"
        try:
            link(self.file, alias)
        except NotImplementedError:
            self.skipTest(f"{link.__name__} unavailable")
        except OSError as exc:
            if (exc.errno not in (errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.ENOSYS)
                    and getattr(exc, "winerror", None) not in (1, 50, 1314)):
                raise
            self.skipTest(f"{link.__name__} unavailable: {exc.strerror}")
        with self.tool_error(403, "unsafe_path"):
            self.send(Mock(spec=HubClient), alias)

    def test_file_symlink_refused(self):
        self.check_link(os.symlink)

    def test_hardlink_refused(self):
        self.check_link(os.link)

    def test_directory_junction_or_symlink_refused(self):
        directory = self.root / "files"
        directory.mkdir()
        path = directory / self.file.name
        path.write_bytes(self.data)
        link = self.root / "alias"
        if os.name == "nt":
            cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            result = subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", link.name, directory.name],
                                    cwd=self.root, capture_output=True, timeout=5)
            if result.returncode:
                self.skipTest(f"Junction unavailable: {result.stderr!r}")
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(directory, target_is_directory=True)
        self.assertTrue((link / path.name).samefile(path))
        with self.tool_error(403, "unsafe_path"):
            self.send(Mock(spec=HubClient), link / path.name)


if __name__ == "__main__":
    unittest.main()
