"""Seat-scoped discovery, JSON-RPC dispatch and verified loopback transport."""

from contextlib import nullcontext, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from hyperade_loopback_auth.fs import write_private
from hyperade_mcp_server import HubClient, McpServer, ToolError, ToolRegistry, serve_http
from hyperade_mcp_server import __main__ as cli
from hyperade_mcp_server.room_tools import load_room_token
from hyperade_mcp_server.server import McpHttpServer
from test_mcp_server import ServerCase, frame, sized, tool

ROOM_TOKEN = "rmtok-" + "e" * 64
CLI = [sys.executable, "-B", "-X", "utf8", "-S", "-m", "hyperade_mcp_server"]
ROOM_FILE_PREFIXES = ("--r", "--ro", "--roo", "--room", "--room-")
HEADER = "X-HyperADE-Room-Token"
SEAT_EPOCH = "X-HyperADE-Seat-Epoch"
ROOM_EPOCH = "X-HyperADE-Room-Epoch"
BAD_EPOCHS = (0, -1, True, "1", 1.0)
ARGS = {
    "peers": {},
    "send": {"to_seat_id": "b", "message": "Hello 👋"},
    "wait": {"msg_ids": [1]},
    "read": {"msg_id": 1},
    "work": {"action": "claim", "task_id": "t"},
}
ROOM_NAMES = {"hyperade_room_" + op for op in ARGS}


class RoomToolsTests(ServerCase):
    def test_discovery_and_unbound_calls(self):
        hub = Mock(spec=HubClient)
        for spawn, count in ((True, 7), (False, 6)):
            plain = ToolRegistry(hub, allow_spawn=spawn)
            bound = ToolRegistry(hub, allow_spawn=spawn, room_token=ROOM_TOKEN)
            self.assertEqual(len(plain.list_tools()), count)
            self.assertEqual(len(bound.list_tools()), count + 5)
            self.assertEqual(bound.list_tools()[:count], plain.list_tools())
            listing = json.loads(McpServer(bound).handle_raw(frame("tools/list", 1)))["result"]["tools"]
            self.assertNotIn(ROOM_TOKEN, str(listing))
            self.assertEqual({t["name"] for t in listing[count:]}, {"hyperade_room_" + op for op in ARGS})
            for op, args in ARGS.items():
                with self.tool_error(404, "unknown_tool"):
                    plain.call("hyperade_room_" + op, args)
                for field in ("room_id", "seat_id", "seat_epoch", "room_epoch", "root_id", "room_token"):
                    with self.tool_error(400, "invalid_arguments"):
                        bound.call("hyperade_room_" + op, {**args, field: "spoof"})
        hub.request_json.assert_not_called()

    def test_room_header_only_on_verified_room_requests(self):
        hub = self.listener()
        registry = ToolRegistry(hub.client, room_token=ROOM_TOKEN)
        mcp = McpServer(registry)
        for op, args in ARGS.items():
            result = json.loads(mcp.handle_raw(tool("room_" + op, **args)))["result"]
            self.assertFalse(result["isError"], result)
            method, path, headers, body = hub.reply.call_args.args
            self.assertEqual((method, path, json.loads(body)), ("POST", "/api/rooms/mcp/" + op, args))
            self.assertEqual(headers.get_all(HEADER), [ROOM_TOKEN])
            self.assertNotIn(SEAT_EPOCH, headers)
            self.assertNotIn(ROOM_EPOCH, headers)
            self.assertNotIn(ROOM_TOKEN, str(result))
        hub.reply.return_value = {"tasks": []}
        registry.call("hyperade_list_tasks", {})
        self.assertNotIn(HEADER, hub.reply.call_args.args[2])
        self.assertNotIn(SEAT_EPOCH, hub.reply.call_args.args[2])
        self.assertNotIn(ROOM_EPOCH, hub.reply.call_args.args[2])
        self.assertEqual(len(hub.probes), 6)
        self.assertTrue(all(HEADER not in headers for headers in hub.probes))
        hub.token = "b" * 64
        with self.tool_error(503, "hub_unavailable"):
            registry.call("hyperade_room_peers", {})
        self.assertEqual(hub.reply.call_count, 6)

    def test_only_bound_send_allows_two_mib_escaped_envelope(self):
        hub = self.listener()
        mcp = McpServer(ToolRegistry(hub.client, room_token=ROOM_TOKEN))
        line = tool("room_send", to_seat_id="b", message="payload").replace(b"payload", b"\\u0061" * (256 << 10))
        self.assertGreater(len(line), 1 << 20)
        raw = sized(line, 2 << 20).rstrip(b"\n")
        self.assertFalse(json.loads(mcp.handle_raw(raw))["result"]["isError"])
        method, path, headers, body = hub.reply.call_args.args
        self.assertEqual((method, path, headers[HEADER]), ("POST", "/api/rooms/mcp/send", ROOM_TOKEN))
        self.assertEqual(json.loads(body)["message"], "a" * (256 << 10))
        plain = McpServer(ToolRegistry(hub.client))
        for server, request in ((plain, line), (mcp, raw + b" "), (mcp, sized(tool("list_tasks"), (1 << 20) + 1)),
                                (mcp, sized(tool("room_work", action="claim"), (1 << 20) + 1))):
            self.assertEqual(json.loads(server.handle_raw(request))["error"]["code"], -32600)
        hub.reply.assert_called_once()

    def test_wait_timeouts(self):
        hub = Mock(spec=HubClient)
        hub.request_json.return_value = 200, {"kind": "timeout", "pending": [1]}
        registry = ToolRegistry(hub, room_token=ROOM_TOKEN)
        event = Event()
        for params, expected in (({}, 160), ({"timeout_s": -1}, 11), ({"timeout_s": 1.5}, 11.5),
                                 ({"timeout_s": 999}, 160)):
            registry.call("hyperade_room_wait", {"msg_ids": [1], **params}, cancel_event=event)
            options = hub.request_json.call_args.kwargs
            self.assertEqual(options["timeout"], expected)
            self.assertEqual(options["max_bytes"], 2 << 20)
            self.assertNotIn("seat_epoch", options)
            self.assertNotIn("room_epoch", options)
            self.assertIs(options["cancel_event"], event)
        for bad in (True, "150", float("nan")):
            with self.tool_error(400, "invalid_arguments"):
                registry.call("hyperade_room_wait", {"msg_ids": [1], "timeout_s": bad})
        self.assertEqual(hub.request_json.call_count, 4)
        event.set()
        with self.tool_error(499, "cancelled"):
            ToolRegistry(HubClient(), room_token=ROOM_TOKEN).call("hyperade_room_wait", ARGS["wait"], cancel_event=event)

    def test_work_leases_stay_on_the_hub(self):
        hub = self.listener()
        registry = ToolRegistry(hub.client, room_token=ROOM_TOKEN)
        schema = next(t["inputSchema"] for t in registry.list_tools() if t["name"] == "hyperade_room_work")
        self.assertEqual(schema["required"], ["action"])
        for action in ("claim", "update", "need", "done"):
            registry.call("hyperade_room_work", {"action": action})
            self.assertEqual(json.loads(hub.reply.call_args.args[3]), {"action": action})
        for code in ("task_epoch_required", "stale_epoch"):
            hub.reply.return_value = 409, {"error": code}
            with self.tool_error(409, code):
                registry.call("hyperade_room_work", {"action": "done", "task_id": "t"})

    def test_structured_errors_do_not_disclose_hub_payloads(self):
        hub = self.listener()
        mcp = McpServer(ToolRegistry(hub.client, room_token=ROOM_TOKEN))
        for status, code in ((429, "question_budget_exhausted"), (409, "stale_epoch"),
                             (501, "use_drop_v2_or_handoff"), (413, "payload_too_large")):
            hub.reply.return_value = status, {"error": code, "detail": ROOM_TOKEN}
            result = json.loads(mcp.handle_raw(tool("room_send", **ARGS["send"])))["result"]
            self.assertTrue(result["isError"])
            self.assertNotIn(ROOM_TOKEN, str(result))
            error = result["structuredContent"]
            self.assertEqual((error["status"], error["error"]), (status, code))
            if status == 501:
                self.assertIn("Drop v2", error["message"])

    def test_cli_consumes_environment_and_fails_closed_on_invalid_token(self):
        with patch.dict(os.environ, HYPERADE_ROOM_TOKEN=ROOM_TOKEN), patch.object(cli, "serve_stdio") as serve:
            self.assertEqual(cli.main(["--allow-spawn"]), 0)
            self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
            self.assertEqual(len(serve.call_args.args[0].registry.list_tools()), 12)
        with (patch.dict(os.environ, HYPERADE_ROOM_TOKEN=ROOM_TOKEN + "\nother"),
              patch.object(cli, "serve_stdio") as serve, redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main([]), 2)
            self.assertNotIn(ROOM_TOKEN, err.getvalue())
            serve.assert_not_called()

    def test_cli_private_token_file(self):
        with TemporaryDirectory() as folder, patch.object(cli, "serve_stdio") as serve:
            path = Path(folder) / "seat.token"
            write_private(path, ROOM_TOKEN.encode("ascii"))
            self.assertEqual(cli.main(["--room-token-file", str(path)]), 0)
            registry = serve.call_args.args[0].registry
            self.assertEqual(len(registry.list_tools()), 11)
            with patch.object(registry.hub, "request_json", return_value=(200, {})) as call:
                registry.call("hyperade_room_peers", {})
                self.assertEqual(call.call_args.kwargs["room_token"], ROOM_TOKEN)

    def test_manual_cli_preserves_room_file_prefixes_and_last_value(self):
        with TemporaryDirectory() as folder, patch.object(cli, "serve_stdio") as serve:
            path = str(Path(folder).resolve() / "seat.token")
            write_private(path, ROOM_TOKEN.encode())
            for flag in ROOM_FILE_PREFIXES:
                for args in ([flag, path], [f"{flag}={path}"]):
                    with self.subTest(flag=flag, joined=len(args) == 1):
                        self.assertEqual(cli.main(args), 0)
                        self.assertEqual(len(serve.call_args.args[0].registry.list_tools()), 11)
            for first, last in (("--room-token-file", "--room-token-file"), ("--room", "--room-token-file"),
                                ("--room-token-file", "--room")):
                self.assertEqual(cli.main([first, "", last, path]), 0)
            # Option-like text inside a value is not a mode switch or a legacy option.
            self.assertEqual(cli.main(["--token-file=--room-only", "--room", path]), 0)
            self.assertEqual(cli.main(["--token-file=--room=unused", "--room-token-file", path, "--room-only"]), 0)
            self.assertEqual(serve.call_args.args[0].registry.hub._token_file, "--room=unused")

    def test_agent_paths_rejected_before_reading_room_token(self):
        error = "^Could not read private Room token file$"
        with (TemporaryDirectory() as folder, patch.dict(os.environ, HYPERADE_ROOM_TOKEN=ROOM_TOKEN),
              patch("hyperade_mcp_server.room_tools.read_private", return_value=ROOM_TOKEN.encode()) as read):
            root = Path(folder)
            for name in ("Auth.JSON", ".credentials.json", "credentials.json", "oauth_creds.json", "data.SQLITE-wal",
                         *(f".{agent}{suffix}" for agent in ("codex", "claude") for suffix in (".JSON", "/a.token"))):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, error):
                    load_room_token(root / name)
            with patch.object(Path, "resolve", return_value=root / "auth.json"), self.assertRaisesRegex(ValueError, error):
                load_room_token(root / "alias.token")
            read.assert_not_called()
            self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
            self.assertEqual(load_room_token(root / ".hyperade-private" / "seat.token"), ROOM_TOKEN)

    def test_cli_room_credentials_forbid_http_before_startup(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for args in ([], ["--room-token-file", str(Path(tmp.name) / "seat.token")]):
            with (patch.dict(os.environ, {} if args else {"HYPERADE_ROOM_TOKEN": ROOM_TOKEN}, clear=True),
                  patch("hyperade_mcp_server.room_tools.read_private", return_value=ROOM_TOKEN.encode()),
                  patch.object(cli, "serve_http") as http, patch.object(cli, "serve_stdio") as stdio,
                  redirect_stderr(StringIO()) as err):
                self.assertNotEqual(cli.main(["--http", "127.0.0.1:0", *args]), 0)
                self.assertIn("stdio", err.getvalue())
                self.assertIn("--http", err.getvalue())
                self.assertNotIn(ROOM_TOKEN, err.getvalue())
                http.assert_not_called()
                stdio.assert_not_called()

    def test_http_server_rejects_room_scoped_registry(self):
        hub = Mock(spec=HubClient)
        mcp = McpServer(ToolRegistry(hub, room_token=ROOM_TOKEN))
        with patch("hyperade_mcp_server.server.ThreadingHTTPServer.__init__") as bind:
            for call in (lambda: McpHttpServer(("127.0.0.1", 0), mcp), lambda: serve_http(mcp, "127.0.0.1", 0)):
                with self.assertRaises(ValueError) as ctx:
                    call()
                self.assertIn("stdio", str(ctx.exception))
                self.assertNotIn(ROOM_TOKEN, str(ctx.exception))
            bind.assert_not_called()


class RoomOnlyTests(ServerCase):
    def test_only_room_tools_are_visible_and_callable(self):
        hub = Mock(spec=HubClient)
        registry = ToolRegistry(hub, room_only=True, room_token=ROOM_TOKEN)
        self.assertCountEqual([t["name"] for t in registry.list_tools()], ROOM_NAMES)
        owner = ("list_nodes", "list_tasks", "create_handoff", "apply_handoff", "request_approval",
                 "drop_send", "spawn_worker")
        handler = Mock()
        with patch.multiple(registry, **{"_" + op: handler for op in owner}):
            for op in (*owner, "room_unknown"):
                with self.subTest(op=op):
                    with self.assertRaises(ToolError) as caught:
                        registry.call("hyperade_" + op, {})
                    self.assertEqual(caught.exception.to_dict(), {
                        "status": 403, "error": "forbidden", "message": "Tool is disabled in --room-only mode"})
        handler.assert_not_called()
        self.assertEqual(hub.mock_calls, [])

    def test_registry_requires_a_valid_token_and_forbids_spawn(self):
        hub = Mock(spec=HubClient)
        for token in (None, "", " ", 1, ROOM_TOKEN.encode(), "invalid", ROOM_TOKEN + "\n"):
            with self.assertRaises(ValueError):
                ToolRegistry(hub, room_only=True, room_token=token)
        with self.assertRaises(ValueError):
            ToolRegistry(hub, room_only=True, room_token=ROOM_TOKEN, allow_spawn=True)

    def test_epochs_fail_closed_at_both_boundaries(self):
        client = HubClient()
        path = "/api/rooms/mcp/peers"
        with patch.object(client, "_connect", side_effect=AssertionError("Unexpected Hub connection")) as connect:
            for key in ("seat_epoch", "room_epoch"):
                with self.assertRaises(ValueError):
                    ToolRegistry(client, room_token=ROOM_TOKEN, **{key: 1})
                for bad in BAD_EPOCHS:
                    with self.subTest(key=key, bad=bad):
                        with self.assertRaises(ValueError):
                            ToolRegistry(client, room_only=True, room_token=ROOM_TOKEN, **{key: bad})
                        with self.assertRaises(ValueError):
                            client.request_json("POST", path, room_token=ROOM_TOKEN, **{key: bad})
                for method, route, token in (("GET", path, ROOM_TOKEN), ("POST", path, None),
                                             ("POST", "/api/tasks", ROOM_TOKEN), ("GET", "/api/tasks", None)):
                    with self.subTest(key=key, method=method, route=route), self.assertRaises(ValueError):
                        client.request_json(method, route, room_token=token, **{key: 1})
                for token in ("opaque", ROOM_TOKEN[:-1], ROOM_TOKEN[:-1] + "A", ROOM_TOKEN + "x"):
                    with self.assertRaises(ValueError):
                        client.request_json("POST", path, room_token=token, **{key: 1})
                for op in ("", "unknown", "peers/", "send?x=1", "wait#x", "read/../work"):
                    with self.subTest(key=key, op=op), self.assertRaises(ValueError):
                        client.request_json("POST", "/api/rooms/mcp/" + op, room_token=ROOM_TOKEN, **{key: 1})
            connect.assert_not_called()

    def test_unversioned_room_requests_keep_legacy_transport_validation(self):
        hub = self.listener()
        hub.client.request_json("POST", "/api/rooms/mcp/legacy", room_token="opaque")
        headers = hub.reply.call_args.args[2]
        self.assertEqual(headers.get_all(HEADER), ["opaque"])
        self.assertNotIn(SEAT_EPOCH, headers)
        self.assertNotIn(ROOM_EPOCH, headers)

    def test_epochs_are_independent_and_only_sent_after_listener_proof(self):
        hub = self.listener()
        cases = ((None, None), (1, None), (None, 12), (7, 12))
        for seat, room in cases:
            registry = ToolRegistry(hub.client, room_only=True, room_token=ROOM_TOKEN,
                                    seat_epoch=seat, room_epoch=room)
            for op, args in ARGS.items():
                registry.call("hyperade_room_" + op, args)
                method, path, headers, body = hub.reply.call_args.args
                self.assertEqual((method, path, json.loads(body)), ("POST", "/api/rooms/mcp/" + op, args))
                self.assertEqual(headers.get_all(HEADER), [ROOM_TOKEN])
                for name, value in ((SEAT_EPOCH, seat), (ROOM_EPOCH, room)):
                    self.assertEqual(headers.get_all(name), None if value is None else [str(value)])
        hub.token = "b" * 64
        with self.tool_error(503, "hub_unavailable"):
            registry.call("hyperade_room_peers", {})
        self.assertEqual(hub.reply.call_count, len(cases) * len(ARGS))
        self.assertEqual(len(hub.probes), hub.reply.call_count + 1)
        for probe in hub.probes:
            for name in (HEADER, SEAT_EPOCH, ROOM_EPOCH):
                self.assertNotIn(name, probe)

    def assert_cli_rejected(self, *args, token_file=None, expect_load=False):
        if token_file is not None:
            args = (*args, "--room-token-file", str(token_file))
        with (patch.dict(os.environ, HYPERADE_ROOM_TOKEN=ROOM_TOKEN), redirect_stderr(StringIO()) as err,
              patch.object(cli, "load_room_token", wraps=load_room_token) as load,
              patch.object(cli, "HubClient") as hub, patch.object(cli, "McpServer") as server,
              patch.object(cli, "serve_stdio") as stdio, patch.object(cli, "serve_http") as http):
            self.assertEqual(cli.main(list(args)), 2)
            if expect_load:
                load.assert_called_once()
            else:
                load.assert_not_called()
            hub.assert_not_called()
            server.assert_not_called()
            stdio.assert_not_called()
            http.assert_not_called()
            self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
            self.assertTrue(err.getvalue().strip())
            self.assertNotIn(ROOM_TOKEN, err.getvalue())
            self.assertNotIn("private-seat.token", err.getvalue())
            if token_file:
                self.assertNotIn(str(token_file), err.getvalue())

    def test_cli_rejects_missing_file_unsafe_modes_and_invalid_epochs(self):
        self.assert_cli_rejected("--room-only")
        self.assert_cli_rejected("--room-only", "--room-token-file")
        self.assert_cli_rejected("--room-only", token_file="")
        self.assert_cli_rejected("--room-only", token_file="   ")
        self.assert_cli_rejected("--room-only", ROOM_TOKEN)
        self.assert_cli_rejected("--hub-host", "example.test")
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "seat.token"
            write_private(path, ROOM_TOKEN.encode())
            self.assert_cli_rejected("--room-only", "--http", "127.0.0.1:0", token_file=path)
            self.assert_cli_rejected("--room-only", "--allow-spawn", token_file=path)
            for flag in ("--seat-epoch", "--room-epoch"):
                self.assert_cli_rejected(flag, "1")
                for bad in ("0", "-1", "1.5", "no", ROOM_TOKEN):
                    with self.subTest(flag=flag, bad=bad):
                        self.assert_cli_rejected("--room-only", flag, bad, token_file=path)
            self.assertTrue(path.exists())

    def test_cli_rejects_repeated_room_options_in_either_order(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder).resolve() / "private-seat.token")
            write_private(path, ROOM_TOKEN.encode())
            self.assert_cli_rejected("--room-token-file", path, token_file="", expect_load=True)
            for first, last in (("", path), (path, ""), (path, path)):
                files = ("--room-token-file", first, "--room-token-file", last)
                self.assert_cli_rejected("--room-only", *files)
                self.assert_cli_rejected(*files, "--room-only")
            for flag in ("--seat-epoch", "--room-epoch"):
                for first, last in (("0", "2"), ("-1", "3"), ("2", "0"), ("3", "-1"), ("1", "2")):
                    with self.subTest(flag=flag, first=first, last=last):
                        self.assert_cli_rejected("--room-only", flag, first, flag, last, token_file=path)
                self.assert_cli_rejected(f"{flag}=1", "--room-only", f"{flag}=1", token_file=path)

    def test_cli_rejects_ambiguous_options_without_echoing_values(self):
        secret = f"{ROOM_TOKEN}/private-seat.token"
        for flag in ROOM_FILE_PREFIXES:
            with self.subTest(flag=flag):
                self.assert_cli_rejected("--room-only", f"{flag}={secret}")
                self.assert_cli_rejected(flag, secret, "--room-only")
                self.assert_cli_rejected(f"{flag}={secret}", "--room-epoch", "1")
        self.assert_cli_rejected(f"--hu={secret}")
        self.assert_cli_rejected("--", f"--room={secret}")

    def test_cli_subprocess_redacts_parse_errors_and_preserves_help(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder).resolve() / "private-seat.token")
            write_private(path, ROOM_TOKEN.encode())
            room = ["--room-only", "--room-token-file", path]
            for args in ([f"--unknown={ROOM_TOKEN}"], [f"--hu={path}"], ["--room-only", f"--room={path}"],
                         [*room, f"--room-token-file={path}"], [*room, "--seat-epoch=1", "--seat-epoch=2"],
                         [*room, f"--room-epoch={ROOM_TOKEN}"]):
                with self.subTest(option=args[-1].partition("=")[0]):
                    proc = subprocess.run(CLI + args, input=b"", capture_output=True, timeout=10)
                    self.assertEqual((proc.returncode, proc.stdout), (2, b""))
                    self.assertTrue(proc.stderr.strip())
                    self.assertNotIn(b"rmtok-", proc.stderr)
                    self.assertNotIn(b"private-seat.token", proc.stderr)
        help_proc = subprocess.run(CLI + ["--help"], input=b"", capture_output=True, timeout=10)
        self.assertEqual((help_proc.returncode, help_proc.stderr), (0, b""))
        self.assertIn(b"--room-only", help_proc.stdout)

    def test_cli_forwards_epochs_and_caps_wait(self):
        with (TemporaryDirectory() as folder, patch.dict(os.environ, HYPERADE_ROOM_TOKEN="ignored"),
              patch.object(cli, "serve_stdio") as serve, patch.object(cli, "HubClient") as hub):
            path = Path(folder).resolve() / "seat.token"
            write_private(path, ROOM_TOKEN.encode())
            self.assertEqual(cli.main(["--room-only", "--room-token-file", str(path),
                                       "--seat-epoch", "7", "--room-epoch", "12"]), 0)
            self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
            call = hub.return_value.request_json
            call.return_value = 200, {}
            serve.call_args.args[0].registry.call("hyperade_room_wait", {"msg_ids": [1], "timeout_s": 999})
            opts = call.call_args.kwargs
            self.assertEqual((opts["room_token"], opts["seat_epoch"], opts["room_epoch"]), (ROOM_TOKEN, 7, 12))
            self.assertEqual((opts["timeout"], opts["max_bytes"]), (160, 2 << 20))

    def test_cli_stdio_lists_only_room_tools_and_exits_on_eof(self):
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "seat.token"
            data = ROOM_TOKEN.encode() + b"\r\n"
            write_private(path, data)
            cmd = CLI + ["--room-only", "--room-token-file", str(path)]
            seat, room = ["--seat-epoch", "7"], ["--room-epoch", "12"]
            for flags in ([], seat, room, seat + room):
                with self.subTest(flags=flags):
                    proc = subprocess.run(cmd + flags, input=frame("tools/list", 0), capture_output=True, timeout=10)
                    self.assertEqual((proc.returncode, proc.stderr), (0, b""))
                    listing = json.loads(proc.stdout)["result"]["tools"]
                    self.assertCountEqual([t["name"] for t in listing], ROOM_NAMES)
                    self.assertNotIn(ROOM_TOKEN, str(listing))
            self.assertEqual(path.read_bytes(), data)

    def test_bad_token_files_never_fall_back_or_disclose_values(self):
        token = ROOM_TOKEN.encode()
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "private-seat.token"
            self.assert_cli_rejected("--room-only", token_file=path, expect_load=True)
            self.assert_cli_rejected("--room-only", token_file=path.parent, expect_load=True)
            for data in (b"", b"other-" + token[6:], token[:-1] + b"g", token + b" ", token + b"junk",
                         b"\t" + token, token + b"\xff", token + b"\n" * 59):
                write_private(path, data)
                self.assert_cli_rejected("--room-only", token_file=path, expect_load=True)
                self.assertEqual(path.read_bytes(), data)

    def test_unsafe_paths_rejected_before_resolution_or_read(self):
        error = "^Could not read private Room token file$"
        with (patch.object(Path, "is_symlink") as check, patch.object(Path, "resolve") as resolve,
              patch("hyperade_mcp_server.room_tools.read_private") as read):
            for path in ("", r"\\server\share\seat.token", "//server/share/seat.token", "data.sqlite/seat.token"):
                with self.subTest(path=path), patch.dict(os.environ, HYPERADE_ROOM_TOKEN=ROOM_TOKEN):
                    with self.assertRaisesRegex(ValueError, error):
                        load_room_token(path)
                    self.assertNotIn("HYPERADE_ROOM_TOKEN", os.environ)
            check.assert_not_called()
            resolve.assert_not_called()
            read.assert_not_called()

    def test_symlink_and_bad_permissions_fail_closed(self):
        with TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "private-seat.token"
            write_private(path, ROOM_TOKEN.encode())
            alias = path.with_name("alias.token")
            try:
                alias.symlink_to(path)
                link = nullcontext()
            except (OSError, NotImplementedError):
                link = patch.object(Path, "is_symlink", return_value=True)
            with link, patch.object(Path, "resolve") as resolve:
                self.assert_cli_rejected("--room-only", token_file=alias, expect_load=True)
                resolve.assert_not_called()
            if os.name == "nt":
                error = PermissionError(f"Unsafe DACL: {path} {ROOM_TOKEN}")
                with patch("hyperade_mcp_server.room_tools.read_private", side_effect=error) as read:
                    self.assert_cli_rejected("--room-only", token_file=path, expect_load=True)
                    read.assert_called_once_with(path, max_bytes=128)
            else:
                path.chmod(0o644)
                self.assert_cli_rejected("--room-only", token_file=path, expect_load=True)
            self.assertEqual(path.read_bytes(), ROOM_TOKEN.encode())
