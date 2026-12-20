"""Room guards on the live Hub path with isolated SQLite and authenticated loopback SSE."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_protocol import validate_agent_event
from hyperade_state_store import events, inbox, rooms
from test_hub_gateway import TOKEN, read_events, request, running


ROOM = "room-1"
BINDING = dict(node_id="local", adapter_id="codex", workspace_id="ws", thread_id="shared")
EPOCHS = dict(expected_room_epoch=1, expected_seat_epoch=1)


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

    def decision(self, hub, seat, key, handler=None):
        return hub.request_room_tool_decision(
            seat["room_id"], seat["id"], "ExitPlanMode", request_id=key, handler=handler,
            expected_room_epoch=1, expected_seat_epoch=seat["epoch"])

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
            # Neither the original request nor the last resolution grants loopback authority.
            blocked = self.decision(hub, seat, "blocked", handler)
            guard = hub._decision_handlers[blocked["id"]]
            status, _, raw = hub.resolve_decision(blocked["id"], "accept", owner_on_loopback=False)
            self.assertEqual((status, json.loads(raw)["error"]), (403, "full_access_local_only"))
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, blocked["id"])["status"], "pending")
            self.assertIs(hub._decision_handlers[blocked["id"]], guard)
            handler.assert_called_once()
            app.request.assert_not_called()
        with self.hub() as hub:
            # The same node ID now resolves to a fallback, not an EmbeddedNode.
            ctx = hub.room_permission_context("local", owner_on_loopback=True)
            with self.assertRaises(rooms.FullAccessLocalOnly):
                hub.reserve_unassisted_turn(ROOM, **dispatch, owner_on_loopback=True)
            with hub.store.transaction() as db, self.assertRaises(rooms.FullAccessLocalOnly):
                rooms.assert_seat_dispatch_allowed(db, ROOM, seat["id"], expected_room_epoch=1,
                                                   expected_seat_epoch=1, **ctx)

    def test_shared_thread_request_keeps_separate_handlers_across_seats_and_rebind(self):
        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                a, b = [rooms.add_seat(db, ROOM, **BINDING) for _ in range(2)]
            first, second, third, duplicate = [Mock(return_value={}) for _ in range(4)]
            one = self.decision(hub, a, "same", first)
            two = self.decision(hub, b, "same", second)
            self.assertEqual(self.decision(hub, a, "same", duplicate), one)
            self.assertNotEqual(one["id"], two["id"])
            self.assertEqual(hub.list_inbox({})["pending_count"], 2)
            self.assertEqual(hub.resolve_decision(one["id"], "accept")[0], 200)
            first.assert_called_once()
            second.assert_not_called()
            duplicate.assert_not_called()
            with hub.write_scope(), hub.lock, hub._room_transaction() as (db, ids):
                rebound = rooms.seat_rebind(db, ROOM, a["id"], **BINDING, cancelled_decision_ids=ids)
            three = self.decision(hub, rebound, "same", third)
            self.assertEqual(len({i["request_id"] for i in (one, two, three)}), 3)
            self.assertEqual(hub.resolve_decision(two["id"], "decline")[0], 200)
            self.assertEqual(hub.resolve_decision(three["id"], "accept")[0], 200)
            self.assertEqual(second.call_args.args[0]["id"], two["id"])
            self.assertEqual(third.call_args.args[0]["id"], three["id"])

    def test_retired_decisions_cancel_pending_and_claimed_and_block_captured_callbacks(self):
        with self.hub() as hub:
            for action in ("stop", "single", "rebind", "remove", "budget", "archive", "delete"):
                with self.subTest(action=action):
                    with hub.store.transaction() as db:
                        rooms.create_room(db, "Room", "divide", room_id=action, max_turns=1)
                        seat = rooms.add_seat(db, action, **BINDING)
                    handler = Mock(return_value={})
                    pending, claimed = [self.decision(hub, seat, key, handler) for key in ("pending", "claimed")]
                    with hub.store.transaction() as db:
                        ok, claimed = inbox.claim_resolving(db, claimed["id"])
                        self.assertTrue(ok)
                    with hub._decision_handlers_lock:
                        captured = hub._decision_handlers.pop(claimed["id"])
                    if action in ("stop", "single"):
                        hub.stop_seat(action, seat["id"], pause_room=action == "stop")
                    elif action == "budget":
                        hub.reserve_unassisted_turn(action, expected_room_epoch=1)
                        self.assertTrue(hub.reserve_unassisted_turn(action, expected_room_epoch=1)["paused_now"])
                    else:
                        with hub.write_scope(), hub.lock, hub._room_transaction() as (db, ids):
                            if action == "rebind":
                                rooms.seat_rebind(db, action, seat["id"], **BINDING, cancelled_decision_ids=ids)
                            elif action == "remove":
                                rooms.seat_remove(db, action, seat["id"], cancelled_decision_ids=ids)
                            else:
                                close = rooms.room_archive if action == "archive" else rooms.room_delete
                                close(db, action, cancelled_decision_ids=ids)
                    self.assertNotIn(pending["id"], hub._decision_handlers)
                    with hub.store.transaction() as db:
                        for item in (pending, claimed):
                            self.assertEqual(inbox.get_item(db, item["id"])["status"], "cancelled")
                    self.assertEqual(hub.resolve_decision(pending["id"], "accept")[0], 409)
                    with self.assertRaises(rooms.RoomError):
                        captured(claimed, "accept", "", None, owner_on_loopback=True)
                    handler.assert_not_called()

    def test_seat_removed_after_claim_reports_already_cancelled(self):
        entered, release = Event(), Event()
        handler = Mock(return_value={})
        with self.hub() as hub, ThreadPoolExecutor(1) as pool:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                seat = rooms.add_seat(db, ROOM, **BINDING)
            item_id = self.decision(hub, seat, "claimed", handler)["id"]

            def pause(*args, **kwargs):
                entered.set()
                release.wait(5)
                return guarded(*args, **kwargs)

            with hub._decision_handlers_lock:
                guarded = hub._decision_handlers[item_id]
                hub._decision_handlers[item_id] = pause
            pending = pool.submit(hub.resolve_decision, item_id, "accept")
            try:
                self.assertTrue(entered.wait(2))
                with hub.write_scope(), hub.lock, hub._room_transaction() as (db, ids):
                    self.assertEqual(inbox.get_item(db, item_id)["status"], "resolving")
                    rooms.seat_remove(db, ROOM, seat["id"], cancelled_decision_ids=ids)
                    self.assertEqual(inbox.get_item(db, item_id)["status"], "cancelled")
            finally:
                release.set()
            status, _, raw = pending.result(2)
            result = json.loads(raw)
            self.assertEqual((status, result["error"], result["status"]), (409, "stale_epoch", "cancelled"))
            self.assertTrue(result["already_settled"])
            handler.assert_not_called()

    def test_room_rollback_keeps_handler_and_external_cancellation_blocks_dispatch(self):
        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                seat = rooms.add_seat(db, ROOM, **BINDING)
            handler = Mock(return_value={})
            item_id = self.decision(hub, seat, "pending", handler)["id"]
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with hub.write_scope(), hub.lock, hub._room_transaction() as (db, ids):
                    rooms.seat_remove(db, ROOM, seat["id"], cancelled_decision_ids=ids)
                    self.assertEqual(ids, [item_id])
                    raise RuntimeError("rollback")
            self.assertIn(item_id, hub._decision_handlers)
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, item_id)["status"], "pending")
                # A ledger-only writer has no access to the Hub's handler map.
                rooms.seat_remove(db, ROOM, seat["id"])
            self.assertEqual(hub.resolve_decision(item_id, "accept")[0], 409)
            self.assertNotIn(item_id, hub._decision_handlers)
            handler.assert_not_called()

    def test_resolve_rechecks_live_permission_and_dormancy_before_calling_handler(self):
        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                seat = rooms.add_seat(db, ROOM, **BINDING)
            handler = Mock(return_value={})
            first, second = [self.decision(hub, seat, key, handler) for key in ("privilege", "dormant")]
            with hub.store.transaction() as db:
                rooms.seat_set_permission(db, ROOM, seat["id"], "full_access",
                                          is_local_embedded=True, is_loopback_owner=True)
            status, _, raw = hub.resolve_decision(first["id"], "accept", owner_on_loopback=True)
            self.assertEqual((status, json.loads(raw)["error"]), (403, "full_access_local_only"))
            self.assertNotIn(first["id"], hub._decision_handlers)
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, first["id"])["status"], "cancelled")
                rooms.seat_dormant(db, ROOM, seat["id"])
            status, _, raw = hub.resolve_decision(second["id"], "accept", owner_on_loopback=True)
            self.assertEqual((status, json.loads(raw)["error"]), (409, "stale_epoch"))
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)
            handler.assert_not_called()

    def test_demo_restart_and_missing_callbacks_never_acknowledge_lost_answers(self):
        handler = Mock(return_value={})

        def unresolved(hub, key):
            items = [self.decision(hub, seat, key + str(i), handler) for i in range(2)]
            with hub.store.transaction() as db:
                inbox.claim_resolving(db, items[1]["id"])
            return [item["id"] for item in items]

        def check_cancelled(hub, ids, reason):
            with hub.store.transaction() as db:
                for item_id in ids:
                    row = inbox.get_item(db, item_id)
                    self.assertEqual((row["status"], row["reason"]), ("cancelled", reason))
                    self.assertNotIn(item_id, hub._decision_handlers)

        with self.hub() as hub:
            with hub.store.transaction() as db:
                rooms.create_room(db, "Room", "divide", room_id=ROOM)
                seat = rooms.add_seat(db, ROOM, **BINDING)
            demo = unresolved(hub, "demo")
            with patch.object(inbox, "cancel_stale_room", side_effect=sqlite3.OperationalError("locked")):
                with self.assertRaises(sqlite3.OperationalError):
                    hub.toggle_demo(True)
            self.assertFalse(hub.demo_mode)
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, demo[0])["status"], "pending")
            for item_id in demo:
                self.assertIn(item_id, hub._decision_handlers)
            hub.toggle_demo(True)
            check_cancelled(hub, demo, "demo_mode_enabled")
            hub.toggle_demo(False)
            stale = unresolved(hub, "restart")
        with self.hub() as hub:
            check_cancelled(hub, stale, "hub_restarted")
            missing = self.decision(hub, seat, "no-handler")["id"]
            for item_id in [missing, *demo, *stale]:
                status, _, raw = request(self.port, "POST", f"/api/inbox/{item_id}/resolve", {"decision": "accept"})
                self.assertEqual((status, json.loads(raw)["error"]), (409, "decision_handler_missing"))
            check_cancelled(hub, [missing], "decision_handler_missing")
            handler.assert_not_called()

    def test_mesh_orphan_and_ssh_revoke_retire_room_bindings_before_node_id_reuse(self):
        with self.hub() as hub:
            for node in ("mesh", "orphan", "ssh"):
                with self.subTest(node=node):
                    with hub.store.transaction() as db:
                        rooms.create_room(db, "Room", "divide", room_id=node)
                        seat = rooms.add_seat(db, node, **(BINDING | {"node_id": node}))
                        tid = rooms.create_task(db, node, title="In flight")["id"]
                        doing = rooms.claim_task(db, node, tid, seat["id"], **EPOCHS)
                        if node != "ssh":
                            db.execute("INSERT INTO node_generations VALUES (?, 'old')", (node,))
                    handler = Mock(return_value={})
                    item = self.decision(hub, seat, "request", handler)
                    hub.log.add(frame("turn.delta", 1, node=node, delta="old"), node_generation="old")
                    with hub.store.transaction() as db:
                        self.assertEqual(len(rooms.list_active_snapshots(db, node)), 1)
                    with hub.lock:
                        if node == "mesh":
                            hub._purge_mesh_db([node])
                        elif node == "orphan":
                            hub._load_mesh_generations()
                        else:
                            hub.ssh_nodes._purge_revoked(node, "old")
                    self.assertNotIn(item["id"], hub._decision_handlers)
                    hub.log.add(frame("turn.delta", 1, node=node, delta="new"), node_generation="new")
                    with hub.store.transaction() as db:
                        self.assertEqual(rooms.list_active_snapshots(db, node), [])
                        live = rooms.get_seat(db, node, seat["id"])
                        self.assertEqual((live["status"], live["thread_id"], live["epoch"]), ("dormant", None, 2))
                        task = rooms.get_task(db, node, tid)
                        self.assertEqual((task["status"], task["owner_seat_id"], task["epoch"]),
                                         ("open", None, doing["epoch"] + 1))
                        self.assertEqual(inbox.get_item(db, item["id"])["status"], "cancelled")
                        replay = events.replay(db, 0)
                        self.assertEqual([r["seq"] for r in replay], list(range(1, events.cursor(db) + 1)))
                        self.assertEqual(json.loads(replay[-1]["payload_json"])["payload"]["delta"], "new")
                    handler.assert_not_called()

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
                self.assertEqual((row["last_seq"], row["stream_key"]), (1000, "turn:4:turn:msg"))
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
