"""Seat-scoped discovery, JSON-RPC dispatch and verified loopback transport."""

from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from hyperade_loopback_auth.fs import write_private
from hyperade_mcp_server import HubClient, McpServer, ToolRegistry
from hyperade_mcp_server import __main__ as cli
from test_mcp_server import ServerCase, frame, tool

ROOM_TOKEN = "rmtok-" + "e" * 64
HEADER = "X-HyperADE-Room-Token"
ARGS = {
    "peers": {},
    "send": {"to_seat_id": "b", "message": "Hello 👋"},
    "wait": {"msg_ids": [1]},
    "read": {"msg_id": 1},
    "work": {"action": "claim", "task_id": "t"},
}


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
                for field in ("room_id", "seat_id", "seat_epoch", "root_id", "room_token"):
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
            self.assertNotIn(ROOM_TOKEN, str(result))
        hub.reply.return_value = {"tasks": []}
        registry.call("hyperade_list_tasks", {})
        self.assertNotIn(HEADER, hub.reply.call_args.args[2])
        self.assertEqual(len(hub.probes), 6)
        self.assertTrue(all(HEADER not in headers for headers in hub.probes))
        hub.token = "b" * 64
        with self.tool_error(503, "hub_unavailable"):
            registry.call("hyperade_room_peers", {})
        self.assertEqual(hub.reply.call_count, 6)

    def test_wait_timeouts_and_required_epoch(self):
        hub = Mock(spec=HubClient)
        hub.request_json.return_value = 200, {"kind": "timeout", "pending": [1]}
        registry = ToolRegistry(hub, room_token=ROOM_TOKEN)
        event = Event()
        for params, expected in (({}, 160), ({"timeout_s": -1}, 11), ({"timeout_s": 1.5}, 11.5),
                                 ({"timeout_s": 999}, 160)):
            registry.call("hyperade_room_wait", {"msg_ids": [1], **params}, cancel_event=event)
            options = hub.request_json.call_args.kwargs
            self.assertEqual(options["timeout"], expected)
            self.assertIs(options["cancel_event"], event)
        for bad in (True, "150", float("nan")):
            with self.tool_error(400, "invalid_arguments"):
                registry.call("hyperade_room_wait", {"msg_ids": [1], "timeout_s": bad})
        for action in ("update", "need", "done"):
            with self.tool_error(400, "invalid_arguments"):
                registry.call("hyperade_room_work", {"action": action, "task_id": "t"})
        self.assertEqual(hub.request_json.call_count, 4)
        event.set()
        with self.tool_error(499, "cancelled"):
            ToolRegistry(HubClient(), room_token=ROOM_TOKEN).call("hyperade_room_wait", ARGS["wait"], cancel_event=event)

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
