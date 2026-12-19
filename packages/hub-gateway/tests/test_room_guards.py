"""Room guards on the live Hub path with isolated SQLite and authenticated loopback SSE."""

from contextlib import contextmanager
import json
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_protocol import validate_agent_event
from hyperade_state_store import events, rooms
from test_hub_gateway import TOKEN, read_events, request, running


ROOM = "room-1"
BINDING = dict(node_id="local", adapter_id="codex", workspace_id="ws", thread_id="shared")


def frame(kind, seq, *, node="local", **payload):
    return validate_agent_event(dict(type=kind, ts=utc_now(), seq=seq, node_id=node, adapter_id="codex",
                                     thread_id="shared", payload=dict(turn_id="turn", **payload)))


class RoomHubTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name

    @contextmanager
    def hub(self, node=None):
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            hub = Gateway(data_dir=self.folder, local_node=node or UnavailableNode())
            with running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server:
                self.port = server.server_port
                yield hub

    def test_live_embedded_and_owner_both_required_and_tools_never_auto_approved(self):
        app = Mock(node_id="local", drop_enabled=True)
        app.name = "Embedded"
        app.stream_events.return_value = ()
        with self.hub(EmbeddedNode(app)) as hub:
            owner = hub.room_permission_context("local", owner_on_loopback=True)
            for node, loopback in (("peer", True), ("local", False), ("local", 1)):
                with self.assertRaises(rooms.FullAccessLocalOnly):
                    rooms.require_permission_allowed("full_access", **hub.room_permission_context(
                        node, owner_on_loopback=loopback))
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                seat = rooms.add_seat(db, ROOM, **BINDING, permission_tier="full_access", **owner)
            dispatch = dict(seat_id=seat["id"], expected_seat_epoch=1, expected_room_epoch=1)
            with self.assertRaises(rooms.FullAccessLocalOnly):
                hub.reserve_unassisted_turn(ROOM, **dispatch)
            result = hub.reserve_unassisted_turn(ROOM, **dispatch, owner_on_loopback=True)
            self.assertEqual(result["room"]["unassisted_turns"], 1)
            cursor = hub.log.cursor()
            handler = Mock(return_value={})
            for name in ("ExitPlanMode", "AskUserQuestion"):
                kwargs = dict(request_id=name, expected_room_epoch=1, expected_seat_epoch=1, summary="Review first")
                item = hub.request_room_tool_decision(ROOM, seat["id"], name, handler=handler, **kwargs)
                self.assertEqual((item["source"], item["status"]), ("room", "pending"))
                self.assertEqual(hub.request_room_tool_decision(ROOM, seat["id"], name, **kwargs), item)
            self.assertEqual(hub.log.cursor(), cursor + 2)
            notices = read_events(self.port, f"/api/events?since={cursor}", 2)
            self.assertEqual([(n["type"], n["payload"]["pending_count"]) for n in notices],
                             [("inbox.updated", 1), ("inbox.updated", 2)])
            status, _, body = request(self.port, "GET", "/api/inbox")
            self.assertEqual(status, 200)
            self.assertCountEqual([i["kind"] for i in json.loads(body)["items"]], ["approval", "question"])
            handler.assert_not_called()
            for _ in range(2):
                status, _, _ = request(self.port, "POST", f"/api/inbox/{item['id']}/resolve",
                                       {"decision": "answer", "answer": "yes"})
                self.assertEqual(status, 200)
            handler.assert_called_once()
            self.assertEqual(handler.call_args.args[1:], ("answer", "", "yes"))
            app.request.assert_not_called()
        with self.hub() as hub:
            # The same node ID now resolves to a fallback, not an EmbeddedNode.
            ctx = hub.room_permission_context("local", owner_on_loopback=True)
            with self.assertRaises(rooms.FullAccessLocalOnly):
                hub.reserve_unassisted_turn(ROOM, **dispatch, owner_on_loopback=True)
            with hub.store.transaction() as db, self.assertRaises(rooms.FullAccessLocalOnly):
                rooms.assert_seat_dispatch_allowed(db, ROOM, seat["id"], expected_room_epoch=1,
                                                   expected_seat_epoch=1, **ctx)

    def test_pause_broadcast_once_and_stop_replays_without_thread(self):
        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", max_turns=1, room_id=ROOM)
                seat = rooms.add_seat(db, ROOM, **BINDING)
            self.assertTrue(hub.reserve_unassisted_turn(ROOM, expected_room_epoch=1)["reserved"])
            result = hub.reserve_unassisted_turn(ROOM, expected_room_epoch=1)
            self.assertTrue(result["paused_now"])
            self.assertFalse(hub.reserve_unassisted_turn(ROOM, expected_room_epoch=2)["paused_now"])
            with self.assertRaises(rooms.StaleEpoch):
                hub.reserve_unassisted_turn(ROOM, expected_room_epoch=1)
            self.assertEqual(hub.log.cursor(), 1)
            with hub.store.transaction() as db:
                room = rooms.resume_room(db, ROOM)
                rooms.seat_set_status(db, ROOM, seat["id"], "busy")
            hub.stop_seat(ROOM, seat["id"], expected_room_epoch=room["epoch"])
            live = read_events(self.port, "/api/events?since=0", 3)
            self.assertEqual([e["type"] for e in live], ["room.paused", "room.paused", "room.updated"])
            self.assertEqual(live[0]["payload"], result["event"]["payload"])
            for event in live:
                self.assertNotIn("thread_id", event)
                self.assertEqual((event["node_id"], event["adapter_id"]), ("hub", "system"))
        with self.hub() as hub:
            self.assertEqual(read_events(self.port, "/api/events?since=0", 3), live)
            hub.toggle_demo(True)
            with self.assertRaises(AdapterError):
                hub.reserve_unassisted_turn(ROOM, expected_room_epoch=room["epoch"])

    def test_cold_and_hot_replay_keep_every_delta_until_real_retention_expiry(self):
        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                rooms.add_seat(db, ROOM, **BINDING)
            frames = [frame("turn.delta", n, itemId="msg", delta=f"字{n}") for n in range(1, 1001)]
            for event in frames:
                hub._publish(event, demo=False)
            hub._publish(frames[-1], demo=False)
            self.assertEqual(hub.log.cursor(), 1000)
            self.assertLess(len(hub.log.rows), len(frames))
            with hub.store.transaction() as db:
                row, = rooms.list_active_snapshots(db, ROOM)
                self.assertEqual((row["last_seq"], row["stream_key"]), (1000, "turn:turn:msg"))
                self.assertEqual(row["text_buf"], "".join(e["payload"]["delta"] for e in frames))
                self.assertEqual((events.floor(db), db.execute("SELECT count(*) FROM events").fetchone()[0]), (0, 1000))
            for since in (0, 410, 880):
                self.assertEqual(read_events(self.port, f"/api/events?since={since}", 1000 - since), frames[since:])
        with self.hub() as hub:
            self.assertEqual(len(hub.log.rows), 0)
            hub._publish(frames[0], demo=False)
            self.assertEqual(hub.log.cursor(), 1000)
            end = frame("turn.stopped", 1001)
            hub._publish(end, demo=False)
            with hub.store.transaction() as db:
                self.assertEqual(rooms.list_active_snapshots(db, ROOM), [])
                self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1001)
                self.assertEqual(events.floor(db), 0)
            self.assertEqual(read_events(self.port, "/api/events?since=0", 1001), frames + [end])
            self.assertEqual(read_events(self.port, "/api/events?since=777", 224), frames[777:] + [end])
            # Only the pre-existing retention policy in this disposable database expires the cursor.
            with hub.store.transaction() as db:
                events.prune(db, now=10**11)
                self.assertEqual(events.floor(db), 1001)
            status, _, raw = request(self.port, "GET", "/api/events?since=0")
            self.assertEqual((status, json.loads(raw)["error"]), (409, "event_cursor_out_of_window"))

    def test_binding_scope_clean_payload_and_projection_failure_do_not_break_log(self):
        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "independent", room_id=ROOM)
                local = rooms.add_seat(db, ROOM, **BINDING)
                peer = rooms.add_seat(db, ROOM, **(BINDING | {"node_id": "peer"}))
            hub.log.add(frame("turn.delta", 11, delta="local"))
            hub.log.add(frame("turn.delta", 11, node="peer", text="remote"))
            hub.log.add(frame("turn.delta", 12, delta="/api/nodes/local/artifacts/img/"))
            hub.log.add(frame("turn.delta", 13, delta="local_" + "a" * 32))
            with hub.store.transaction() as db:
                snapshots = {r["seat_id"]: r for r in rooms.list_active_snapshots(db, ROOM)}
                self.assertEqual(snapshots[peer["id"]]["text_buf"], "remote")
                self.assertEqual(snapshots[local["id"]]["last_seq"], 4)
                self.assertNotIn("a" * 32, snapshots[local["id"]]["text_buf"])
            hub.log.add(frame("turn.failed", 14, node="peer"))
            with patch.object(rooms, "observe_event", side_effect=sqlite3.OperationalError("snapshot unavailable")), \
                    self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"):
                hub.log.add(frame("turn.delta", 15, delta="preserved"))
            with hub.store.transaction() as db:
                row, = rooms.list_active_snapshots(db, ROOM)
                self.assertEqual(row["seat_id"], local["id"])
                self.assertEqual([r["seq"] for r in events.replay(db, 0)], list(range(1, 7)))
                self.assertEqual(json.loads(events.replay(db, 5)[0]["payload_json"])["payload"]["delta"], "preserved")
