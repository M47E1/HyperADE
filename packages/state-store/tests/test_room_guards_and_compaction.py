"""Room permission gates, atomic budget and stream projection on real SQLite connections."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import StateStore, db as store_db, events, inbox, rooms


ROOM = "r1"
TARGET = dict(node_id="local", adapter_id="codex", workspace_id="ws", thread_id="shared")
OWNER = dict(is_local_embedded=True, is_loopback_owner=True)
EPOCHS = dict(expected_room_epoch=1, expected_seat_epoch=1)


def frame(kind="turn.delta", *, node="local", **payload):
    return dict(type=kind, node_id=node, adapter_id="codex", thread_id="shared", payload=payload)


class SnapshotMigrationTests(unittest.TestCase):
    def test_v12_upgrade_reopen_and_both_cascades(self):
        with TemporaryDirectory() as folder:
            with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:12]), \
                    closing(StateStore(folder)) as old, old.transaction() as db:
                self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 12)
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='room_stream_snapshots'").fetchone())
                rooms.create_room(db, "Upgrade", "divide", room_id=ROOM)
                db.executemany("""INSERT INTO room_seats(id, room_id, nickname, node_id, adapter_id, workspace_id, thread_id)
                                  VALUES (?, ?, ?, 'local', 'codex', 'ws', 'shared')""",
                               [(name, ROOM, name) for name in ("atlas", "beacon")])
                seats = rooms.list_seats(db, ROOM)
                room = rooms.get_room(db, ROOM)
                db.execute("""INSERT INTO events(ts, node_id, adapter_id, thread_id, type, payload_json)
                              VALUES (1, 'local', 'codex', 'shared', 'turn.started', ?)""",
                           (json.dumps(frame("turn.started", turn_id="one")),))
            for first in (True, False):
                with closing(StateStore(folder)) as store, store.transaction() as db:
                    self.assertEqual([r[0] for r in db.execute("SELECT version FROM schema_version ORDER BY version")],
                                     list(range(1, len(store_db._MIGRATIONS) + 1)))
                    self.assertEqual(rooms.get_room(db, ROOM), room)
                    self.assertEqual(rooms.list_seats(db, ROOM), [
                        dict(s, execution_policy="default", policy_enforcement="prompt_only") for s in seats])
                    if first:
                        for seat in seats:
                            rooms.observe_event(db, seat, frame(turn_id="one", delta="abc"), 2)
                    self.assertEqual(len(rooms.list_active_snapshots(db, ROOM)), 2)
                    self.assertEqual(events.cursor(db), 1)
                    if not first:
                        db.execute("DELETE FROM room_seats WHERE id=?", (seats[0]["id"],))
                        remaining, = rooms.list_active_snapshots(db, ROOM)
                        self.assertEqual(remaining["seat_id"], seats[1]["id"])
                        db.execute("DELETE FROM rooms WHERE id=?", (ROOM,))
                        self.assertEqual(db.execute("SELECT count(*) FROM room_stream_snapshots").fetchone()[0], 0)
                        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                        self.assertEqual(len(events.replay(db, 0)), 1)


class RoomGuards(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.store = StateStore(self.folder)
        self.addCleanup(self.store.close)
        with self.store.transaction() as db:
            rooms.create_room(db, "Example", "divide", room_id=ROOM)
            self.seat = rooms.add_seat(db, ROOM, **TARGET)
            self.sid = self.seat["id"]

    def assert_local_only(self, fn, *args, **kwargs):
        for flags in ({}, {"is_local_embedded": True}, {"is_loopback_owner": True},
                      OWNER | {"is_local_embedded": "true"}, OWNER | {"is_loopback_owner": 1}):
            with self.subTest(fn=fn.__name__, flags=flags), self.assertRaises(rooms.FullAccessLocalOnly) as error:
                fn(*args, **kwargs, **flags)
            self.assertEqual((error.exception.status, error.exception.code), (403, "full_access_local_only"))

    def test_full_access_rechecked_at_every_binding_and_dispatch(self):
        with self.store.transaction() as db:
            args = db, ROOM, self.sid
            self.assertEqual(self.seat["permission_tier"], "ask")
            self.assert_local_only(rooms.add_seat, db, ROOM, permission_tier="full_access", **TARGET)
            self.assert_local_only(rooms.seat_set_permission, *args, "full_access")
            self.assert_local_only(rooms.seat_rebind, *args, permission_tier="full_access", **TARGET)
            self.assertEqual(rooms.list_seats(db, ROOM), [self.seat])
            seat = rooms.seat_set_permission(*args, "full_access", **OWNER)
            self.assert_local_only(rooms.seat_rebind, *args, **(TARGET | {"node_id": "peer"}))
            self.assert_local_only(rooms.seat_afresh, *args)
            self.assert_local_only(rooms.seat_set_status, *args, "busy")
            self.assert_local_only(rooms.seat_touch_activity, *args, thread_id="other")
            self.assert_local_only(rooms.assert_seat_dispatch_allowed, *args, **EPOCHS)
            task = rooms.create_task(db, ROOM, title="Work")
            self.assert_local_only(rooms.claim_task, db, ROOM, task["id"], self.sid, **EPOCHS)
            self.assertEqual(rooms.assert_seat_dispatch_allowed(*args, **EPOCHS, **OWNER), seat)
            rooms.seat_dormant(*args)
            self.assert_local_only(rooms.seat_wake, *args)
            self.assertEqual(rooms.seat_wake(*args, **OWNER)["status"], "idle")
            self.assert_local_only(rooms.assert_seat_dispatch_allowed, *args, **EPOCHS)
            rebound = rooms.seat_rebind(*args, permission_tier="full_access", **TARGET, **OWNER)
            self.assertEqual((rebound["permission_tier"], rebound["epoch"]), ("ask", 2))
            with self.assertRaises(rooms.StaleEpoch):
                rooms.assert_seat_dispatch_allowed(*args, **EPOCHS, **OWNER)
            full = rooms.add_seat(db, ROOM, permission_tier="full_access", **OWNER, **TARGET)
            rooms.stop_seat(*args)
            self.assert_local_only(rooms.resume_room, db, ROOM, expected_room_epoch=2)
            self.assertEqual(rooms.get_room(db, ROOM)["status"], "paused")
            resumed = rooms.resume_room(db, ROOM, expected_room_epoch=2, **OWNER)
            self.assertEqual(resumed["status"], "active")
            self.assert_local_only(rooms.assert_seat_dispatch_allowed, db, ROOM, full["id"],
                                   expected_room_epoch=resumed["epoch"], expected_seat_epoch=1)

    def test_full_access_need_to_doing_requires_fresh_proof_not_result_writes(self):
        with self.store.transaction() as db:
            rooms.seat_set_permission(db, ROOM, self.sid, "full_access", **OWNER)
            tid = rooms.create_task(db, ROOM, title="Work")["id"]
            task = rooms.claim_task(db, ROOM, tid, self.sid, **EPOCHS, **OWNER)
            guards = dict(seat_id=self.sid, **EPOCHS)
            need = rooms.update_task(db, ROOM, tid, status="need", expected_task_epoch=task["epoch"], **guards)
            resume = dict(status="doing", expected_task_epoch=need["epoch"], **guards)
            self.assert_local_only(rooms.update_task, db, ROOM, tid, **resume)
            self.assertEqual(rooms.get_task(db, ROOM, tid), need)
            resumed = rooms.update_task(db, ROOM, tid, **resume, **OWNER)
            self.assertEqual((resumed["status"], resumed["epoch"]), ("doing", need["epoch"] + 1))
            done = rooms.update_task(db, ROOM, tid, status="done", expected_task_epoch=resumed["epoch"], **guards)
            self.assertEqual(done["status"], "done")

    def test_only_explicit_tier_enforcement_without_bypass(self):
        for tier in rooms.PERMISSION_TIERS:
            for adapter in ("codex", "claude-code", "agy-acp", "custom", None,
                            {"approvals": True}, {"capabilities": {"read_only": True}}):
                self.assertEqual(rooms.permission_enforcement(adapter, tier), "prompt_only")
        caps = {"read_only_enforced": True}
        self.assertEqual(rooms.permission_enforcement(caps, "read_only"), "enforced")
        self.assertEqual(rooms.permission_enforcement({"capabilities": caps}, "read_only"), "enforced")
        self.assertEqual(rooms.permission_enforcement({"read_only_mode": "enforced"}, "read_only"), "enforced")
        self.assertEqual(rooms.permission_enforcement(caps, "plan"), "prompt_only")
        self.assertEqual(rooms.permission_enforcement({"plan_enforced": True}, "plan"), "enforced")
        for meta in ({"read_only_enforced": 1}, {"skip_permissions": True, "capabilities": caps},
                     {"id": "agy-acp", "capabilities": dict(caps, approvals=False)},
                     {"is_remote": True, "capabilities": caps}):
            self.assertEqual(rooms.permission_enforcement(meta, "read_only"), "prompt_only")

    def test_policy_support_respects_local_guards(self):
        for tier, policy in (("plan", "read_only"), ("read_only", "read_only"), ("ask", "default"),
                             ("auto_edit", "workspace_auto"), ("full_access", "full_access")):
            meta = {"policy_support": {policy: "enforced"}}
            self.assertEqual(rooms.permission_enforcement(meta, tier), "enforced")
            self.assertEqual(rooms.permission_enforcement({"capabilities": meta}, tier), "enforced")
            for flags in (dict(skip_permissions=True), dict(is_remote=True), dict(is_local_embedded=False),
                          dict(id="agy-acp", capabilities={"approvals": False})):
                self.assertEqual(rooms.permission_enforcement(meta | flags, tier), "prompt_only")
        meta = dict(policy_support={"plan": "prompt_only", "read_only": "enforced"}, plan_enforced=True)
        self.assertEqual(rooms.permission_enforcement(meta, "plan"), "prompt_only")
        for support in ({}, None, {"plan": True}, {"default": "enforced"}):
            self.assertEqual(rooms.permission_enforcement(dict(meta, policy_support=support), "plan"), "prompt_only")

    def test_seat_policy_audit(self):
        audit = dict(execution_policy="read_only", policy_enforcement="enforced")
        with self.store.transaction() as db:
            seat = rooms.add_seat(db, ROOM, **TARGET, **audit)
            self.assertLessEqual(audit.items(), seat.items())
            changed = rooms.seat_set_permission(db, ROOM, seat["id"], "auto_edit",
                                                execution_policy="workspace_auto", policy_enforcement="prompt_only")
            self.assertEqual((changed["execution_policy"], changed["policy_enforcement"]), ("workspace_auto", "prompt_only"))
            rebound = rooms.seat_rebind(db, ROOM, seat["id"], **TARGET, **audit)
            self.assertLessEqual(audit.items(), rebound.items())
            reset = rooms.seat_rebind(db, ROOM, seat["id"], **TARGET, policy_enforcement="enforced")
            self.assertEqual((reset["execution_policy"], reset["policy_enforcement"]), ("default", "prompt_only"))
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.seat_rebind(db, ROOM, seat["id"], **TARGET, **OWNER, execution_policy="full_access")
            self.assert_local_only(rooms.add_seat, db, ROOM, **TARGET, execution_policy="full_access")

    def test_mandatory_decisions_are_pending_even_at_full_access(self):
        with self.store.transaction() as db:
            args = db, ROOM, self.sid
            for tier in rooms.PERMISSION_TIERS:
                rooms.seat_set_permission(*args, tier, **OWNER)
                for tool, kind in (("ExitPlanMode", "approval"), ("AskUserQuestion", "question")):
                    params = dict(request_id=f"{tier}-{tool}", summary="Enter your password", **EPOCHS)
                    row, created = rooms.record_tool_decision(*args, tool, **params)
                    self.assertTrue(created)
                    self.assertEqual((row["source"], row["kind"], row["status"]), ("room", kind, "pending"))
                    self.assertEqual((row["filtered"], row["summary"]), (True, inbox.FILTERED_PLACEHOLDER))
                    self.assertEqual(rooms.record_tool_decision(*args, tool, **params), (row, False))
            self.assertEqual(inbox.pending_count(db), 10)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.record_tool_decision(*args, "ExitPlanMode", request_id="late",
                                           expected_room_epoch=2, expected_seat_epoch=1)
            self.assertEqual(inbox.pending_count(db), 10)

    def test_filtered_prompt_and_request_are_not_persisted_in_cleartext(self):
        raw = "token=private:请求"
        with self.store.transaction() as db:
            for name in ("AskUserQuestion", "ExitPlanMode"):
                item, created = rooms.record_tool_decision(
                    db, ROOM, self.sid, name, request_id=raw, filtered=True,
                    summary="验证码 123456", options=[{"label": "口令 654321"}], **EPOCHS)
                self.assertTrue(created)
                digest = sha256(json.dumps([name, raw], separators=(",", ":")).encode("utf-8")).hexdigest()
                self.assertEqual(item["request_id"], f"rm:{ROOM}:{self.sid}:1:{digest}")
                row = dict(db.execute("SELECT * FROM decision_items WHERE id=?", (item["id"],)).fetchone())
                self.assertEqual((row["filtered"], row["summary"], row["options_json"]), (1, "[redacted]", "[]"))
                for secret in (raw, "private", "验证码", "口令"):
                    self.assertNotIn(secret, str(row))
            first, created = rooms.record_tool_decision(
                db, ROOM, self.sid, "AskUserQuestion", request_id="upgrade", **EPOCHS,
                summary="Enter your password", options=[{"optionId": "a", "label": "中文口令"}], filtered=False,
            )
            self.assertTrue(created)
            second, created2 = rooms.record_tool_decision(
                db, ROOM, self.sid, "AskUserQuestion", request_id="upgrade", **EPOCHS,
                summary="ignored", options=[{"optionId": "b", "label": "ignored"}], filtered=True,
            )
            self.assertFalse(created2)
            self.assertEqual((second["id"], second["status"]), (first["id"], "pending"))
            upgraded = dict(db.execute("SELECT * FROM decision_items WHERE id=?", (first["id"],)).fetchone())
            self.assertEqual((upgraded["filtered"], upgraded["summary"], upgraded["options_json"]), (1, "[redacted]", "[]"))
            self.assertNotIn("中文口令", str(upgraded))

    def test_room_cancellation_uses_literal_prefix_and_only_unsettled_room_items(self):
        with self.store.transaction() as db:
            def put(key, source="room"):
                return inbox.upsert_pending(db, source=source, kind="approval", node_id="local", adapter_id="codex",
                                            thread_id="shared", request_id=key)[0]["id"]

            key = "rm:r_1:s_1:1:abc"
            first, sibling, other = put(key), put("rm:r_1:sx1:1:abc"), put("rm:rx1:s_1:1:abc")
            legacy, native, settled = put("legacy"), put(key, "adapter"), put("rm:r_1:s_1:1:done")
            inbox.claim_resolving(db, first)
            inbox.claim_resolving(db, settled)
            inbox.finalize(db, settled, "accepted")
            self.assertEqual(inbox.cancel_room_decisions(db, "r_1", seat_id="s_1"), [first])
            self.assertEqual(inbox.cancel_room_decisions(db, "r_1"), [sibling])
            self.assertEqual(inbox.cancel_room_decisions(db, "r_1"), [])
            self.assertCountEqual(inbox.cancel_stale_room(db), [other, legacy])
            self.assertEqual(inbox.get_item(db, native)["status"], "pending")
            self.assertEqual(inbox.get_item(db, settled)["status"], "accepted")

    def test_five_connections_contend_for_last_slot_and_pause_once(self):
        with self.store.transaction() as db:
            db.execute("UPDATE rooms SET unassisted_turns=59 WHERE id=?", (ROOM,))
        gate = Barrier(5, timeout=10)

        def reserve(store):
            with store.transaction() as db:
                gate.wait()
                try:
                    return rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=1)
                except rooms.StaleEpoch:
                    # The caller lost to the pause's epoch bump. Observe the new epoch without consuming a slot.
                    return rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=2)

        with ExitStack() as stack:
            stores = [stack.enter_context(closing(StateStore(self.folder))) for _ in range(5)]
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(reserve, stores))
        reserved, = [r for r in results if r["reserved"]]
        paused, = [r for r in results if r["paused_now"]]
        self.assertEqual((reserved["room"]["unassisted_turns"], reserved["room"]["status"]), (60, "active"))
        self.assertEqual(paused["event"]["type"], "room.paused")
        self.assertEqual(sum(r["room"]["status"] == "paused" for r in results), 4)
        self.assertEqual(sum(r.get("event") is not None for r in results), 1)
        with self.store.transaction() as db:
            room = rooms.get_room(db, ROOM)
            self.assertEqual((room["status"], room["epoch"], room["unassisted_turns"]), ("paused", 2, 60))
            msg, = rooms.list_messages(db, ROOM)
            self.assertEqual(msg, paused["system_message"])
            self.assertEqual((msg["kind"], msg["room_epoch"]), ("system", 2))
            self.assertIn("60", msg["body"])
            with self.assertRaises(rooms.StaleEpoch):
                rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=1)
            self.assertEqual(rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=2),
                             dict(reserved=False, paused_now=False, room=room, event=None))
            self.assertEqual(rooms.resume_room(db, ROOM)["unassisted_turns"], 0)

    def test_reservation_and_reset_validate_status_and_epoch(self):
        with self.store.transaction() as db:
            for epoch in (True, "1", None, 2, 2**80):
                with self.assertRaises(rooms.StaleEpoch):
                    rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=epoch)
            self.assertTrue(rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=1)["reserved"])
            rooms.append_message(db, ROOM, root_id="a", kind="peer", body="reply", from_seat_id=self.sid, **EPOCHS)
            msg = dict(root_id="b", kind="user", body="continue")
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.append_message(db, ROOM, from_seat_id=self.sid, **msg, **EPOCHS)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.append_message(db, ROOM, expected_room_epoch=2, **msg)
            self.assertEqual(rooms.get_room(db, ROOM)["unassisted_turns"], 1)
            rooms.append_message(db, ROOM, expected_room_epoch=1, **msg)
            self.assertEqual(rooms.get_room(db, ROOM)["unassisted_turns"], 0)
            rooms.reserve_unassisted_turn(db, ROOM, expected_room_epoch=1)
            self.assertEqual(rooms.reset_unassisted_turns(db, ROOM, expected_room_epoch=1)["unassisted_turns"], 0)
            with self.assertRaises(rooms.RoomNotFound):
                rooms.reserve_unassisted_turn(db, "missing", expected_room_epoch=1)
            for close, error in ((rooms.room_archive, rooms.RoomArchived), (rooms.room_delete, rooms.RoomDeleted)):
                close(db, ROOM)
                for fn in (rooms.reserve_unassisted_turn, rooms.reset_unassisted_turns, rooms.resume_room):
                    with self.assertRaises(error):
                        fn(db, ROOM, expected_room_epoch=1)
                with self.assertRaises(error):
                    rooms.append_message(db, ROOM, **msg)

    def test_stop_invalidates_late_work_and_rolls_back_with_caller(self):
        with self.store.transaction() as db:
            rooms.seat_set_status(db, ROOM, self.sid, "busy")
            other = rooms.add_seat(db, ROOM, **(TARGET | {"node_id": "peer"}))
            pending, _ = rooms.record_tool_decision(db, ROOM, other["id"], "ExitPlanMode", request_id="r", **EPOCHS)
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.store.transaction() as db:
            rooms.stop_seat(db, ROOM, self.sid)
            raise RuntimeError("rollback")
        with self.store.transaction() as db:
            self.assertEqual(rooms.get_seat(db, ROOM, self.sid)["status"], "busy")
            self.assertEqual(inbox.get_item(db, pending["id"])["status"], "pending")
            result = rooms.stop_seat(db, ROOM, self.sid, expected_room_epoch=1)
            self.assertEqual(inbox.get_item(db, pending["id"])["status"], "cancelled")
            self.assertEqual((result["room"]["status"], result["room"]["epoch"]), ("paused", 2))
            self.assertEqual(result["seat"]["status"], "idle")
            self.assertEqual([e["type"] for e in result["events"]], ["room.paused", "room.updated"])
            with self.assertRaises(rooms.StaleEpoch) as error:
                rooms.append_message(db, ROOM, from_seat_id=self.sid, kind="peer", root_id="old", body="late", **EPOCHS)
            self.assertEqual((error.exception.status, error.exception.code), (409, "stale_epoch"))
            with self.assertRaises(rooms.StaleEpoch):
                rooms.seat_touch_activity(db, ROOM, self.sid, status="busy", expected_seat_epoch=1)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.seat_touch_activity(db, ROOM, other["id"], status="waiting", **EPOCHS)
            with self.assertRaises(rooms.RoomPaused):
                rooms.seat_set_status(db, ROOM, other["id"], "busy", expected_room_epoch=2)
            before = rooms.resume_room(db, ROOM)
            single = rooms.stop_seat(db, ROOM, self.sid, pause_room=False)
            self.assertEqual((single["room"]["status"], single["room"]["epoch"]), ("active", before["epoch"]))
            self.assertEqual([e["type"] for e in single["events"]], ["room.updated"])

    def test_thousand_deltas_one_snapshot_no_replay_or_origin_loss(self):
        with self.store.transaction() as db:
            parts = []
            for n in range(1, 1001):
                parts.append(f"字{n}.")
                event = dict(frame(turnId="t", itemId="i", delta=parts[-1]), seq=n, ts="2026-01-01T00:00:00Z")
                seq = events.append(db, event)
                self.assertEqual(seq, n)
                rooms.observe_event(db, self.seat, event, seq)
            self.assertIsNone(events.append(db, event))
            for old in (1000, 995):
                rooms.observe_event(db, self.seat, frame(turn_id="t", item_id="i", text="duplicate"), old)
            row, = rooms.list_active_snapshots(db, ROOM)
            self.assertEqual((row["stream_key"], row["last_seq"], row["text_buf"]),
                             ("turn:1:t:i", 1000, "".join(parts)))
            self.assertEqual(row["meta"], {})
            self.assertEqual((events.floor(db), events.cursor(db)), (0, 1000))
            for cursor in (0, 501):
                self.assertEqual([r["seq"] for r in events.replay(db, cursor, 1000)], list(range(cursor + 1, 1001)))
        self.store.close()
        with closing(StateStore(self.folder)) as restarted, restarted.transaction() as db:
            self.assertEqual(rooms.list_active_snapshots(db, ROOM), [row])
            self.assertIsNone(events.append(db, event))
            end = frame("turn.stopped", turn_id="t")
            rooms.observe_event(db, self.seat, end, events.append(db, end))
            self.assertEqual(rooms.list_active_snapshots(db, ROOM), [])
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1001)
            self.assertEqual([r["seq"] for r in events.replay(db, 0, 1001)], list(range(1, 1002)))

    def test_utf8_byte_limit_is_sticky_and_exact(self):
        with self.store.transaction() as db:
            limit = 262144
            body = "界" * (limit // 3)
            rooms.observe_event(db, self.seat, frame(turn_id="t", text=body), 1)
            rooms.observe_event(db, self.seat, frame(turn_id="t", delta="好"), 2)
            rooms.observe_event(db, self.seat, frame(turn_id="t", delta="a"), 3)
            row, = rooms.list_active_snapshots(db, ROOM)
            self.assertEqual(row["text_buf"], body)
            self.assertEqual(len(row["text_buf"].encode("utf-8")), limit - 1)
            self.assertEqual((row["meta"], row["last_seq"]), ({"truncated": True}, 3))
            rooms.observe_event(db, self.seat, frame(turn_id="t", item_id="2", delta="😀" * (limit // 4)), 4)
            second = rooms.list_active_snapshots(db, ROOM)[1]
            self.assertEqual((len(second["text_buf"].encode()), second["meta"]), (limit, {}))
            rooms.observe_event(db, self.seat, frame(turn_id="t", item_id="2", delta="!"), 5)
            self.assertTrue(rooms.list_active_snapshots(db, ROOM)[1]["meta"]["truncated"])

    def test_colons_in_turn_or_item_do_not_alias_or_cross_delete(self):
        with self.store.transaction() as db:
            for seq, (turn, item) in enumerate((("a", "b:c"), ("a:b", "c")), 1):
                rooms.observe_event(db, self.seat, frame(turn_id=turn, item_id=item, delta=item), seq)
            self.assertEqual([(s["stream_key"], s["text_buf"]) for s in rooms.list_active_snapshots(db, ROOM)],
                             [("turn:1:a:b:c", "b:c"), ("turn:3:a:b:c", "c")])
            rooms.observe_event(db, self.seat, frame("turn.completed", turn_id="a"), 3)
            remaining, = rooms.list_active_snapshots(db, ROOM)
            self.assertEqual(remaining["stream_key"], "turn:3:a:b:c")

    def test_terminal_matches_literal_turn_and_only_the_bound_seat(self):
        with self.store.transaction() as db:
            peer = rooms.add_seat(db, ROOM, **(TARGET | {"node_id": "peer"}))
            turn = r"A%_\name"
            other = (r"Axxz\name", r"A%X\name", r"A%_name", r"a%_\name")
            for name in (*other, turn):
                rooms.observe_event(db, self.seat, frame(turn_id=name, delta="local"), 1)
            rooms.observe_event(db, self.seat, frame(turn_id=turn, item_id="two", text="more"), 2)
            rooms.observe_event(db, peer, frame(node="peer", turn_id=turn, delta="remote"), 3)
            rows = rooms.list_active_snapshots(db, ROOM)
            keys = [(r["seat_id"], r["stream_key"]) for r in rows]
            self.assertEqual(keys, sorted(keys))
            self.assertEqual(len(keys), 7)
            rooms.observe_event(db, self.seat, frame("turn.completed", turnId=turn), 4)
            remaining = rooms.list_active_snapshots(db, ROOM)
            self.assertCountEqual([(r["stream_key"], r["text_buf"]) for r in remaining],
                                  [(f"turn:{len(name)}:{name}:", "local") for name in other]
                                  + [(f"turn:{len(turn)}:{turn}:", "remote")])
            for name in other:
                rooms.observe_event(db, self.seat, frame("turn.failed", turn_id=name), 5)
            last, = rooms.list_active_snapshots(db, ROOM)
            self.assertEqual((last["seat_id"], last["text_buf"]), (peer["id"], "remote"))
            rooms.observe_event(db, peer, frame("turn.stopped", node="peer", turn_id=turn), 6)
            self.assertEqual(rooms.list_active_snapshots(db, ROOM), [])

    def test_revoke_node_invalidates_only_its_live_seats_and_doing_work(self):
        with self.store.transaction() as db:
            rooms.seat_touch_activity(db, ROOM, self.sid, worktree_task_id="rm-test-e1",
                                      worktree_branch="hyperade/rm-test-e1")
            peer = rooms.add_seat(db, ROOM, **(TARGET | {"node_id": "peer"}))
            removed = rooms.seat_remove(db, ROOM, rooms.add_seat(db, ROOM, **TARGET)["id"])
            task = rooms.create_task(db, ROOM, title="In flight")
            doing = rooms.claim_task(db, ROOM, task["id"], self.sid, **EPOCHS)
            entry, _ = rooms.record_tool_decision(db, ROOM, self.sid, "AskUserQuestion", request_id="r", **EPOCHS)
            inbox.claim_resolving(db, entry["id"])
            for seat in (peer, self.seat):
                event = frame(node=seat["node_id"], turn_id="t", delta=seat["node_id"])
                rooms.observe_logged_event(db, event, events.append(db, event))
            self.assertEqual(len(rooms.list_active_snapshots(db, ROOM)), 2)
            self.assertEqual(rooms.revoke_node(db, "local"), [entry["id"]])
            self.assertEqual(inbox.get_item(db, entry["id"])["status"], "cancelled")
            seat = rooms.get_seat(db, ROOM, self.sid)
            self.assertEqual((seat["status"], seat["thread_id"], seat["epoch"]), ("dormant", None, 2))
            self.assertIsNone(seat["worktree_task_id"])
            self.assertIsNone(seat["worktree_branch"])
            self.assertNotIn("worktree_workspace_id", seat)
            note, = rooms.list_messages(db, ROOM)
            self.assertEqual(note["kind"], "system")
            self.assertIn("hyperade/rm-test-e1", note["body"])
            self.assertNotIn(seat["workspace_id"], note["body"])
            self.assertEqual(rooms.get_seat(db, ROOM, removed["id"]), removed)
            self.assertEqual(rooms.get_seat(db, ROOM, peer["id"]), peer)
            task = rooms.get_task(db, ROOM, task["id"])
            self.assertEqual((task["status"], task["owner_seat_id"], task["epoch"]), ("open", None, doing["epoch"] + 1))
            new = frame(turn_id="t", delta="different node")
            rooms.observe_logged_event(db, new, events.append(db, new))
            row, = rooms.list_active_snapshots(db, ROOM)
            self.assertEqual((row["seat_id"], row["text_buf"]), (peer["id"], "peer"))
            self.assertEqual([r["seq"] for r in events.replay(db, 0)], [1, 2, 3])

    def test_observer_ignores_missing_inactive_and_stale_bindings(self):
        with self.store.transaction() as db:
            event = frame(turn_id="t", delta="content")
            rooms.create_room(db, "Other", "divide", room_id="other")
            for invalid in (None, {}, {"id": "", "room_id": ROOM}, dict(self.seat, room_id="missing"),
                            dict(self.seat, room_id="other"), dict(self.seat, id="unknown")):
                rooms.observe_event(db, invalid, event, 1)
            rooms.observe_event(db, self.seat, dict(event, node_id="peer"), 1)
            rooms.observe_event(db, self.seat, frame(turn_id="t", delta="\ud800"), 1)
            self.assertEqual(rooms.list_active_snapshots(db, ROOM), [])
            rooms.observe_event(db, {"room_id": ROOM, "id": self.sid}, event, 1)
            self.assertEqual(len(rooms.list_active_snapshots(db, ROOM)), 1)
            bound = rooms.seat_rebind(db, ROOM, self.sid, **TARGET)
            rooms.observe_event(db, self.seat, event, 2)
            self.assertEqual(rooms.list_active_snapshots(db, ROOM), [])
            rooms.room_delete(db, ROOM)
            rooms.observe_event(db, bound, event, events.append(db, event))
            self.assertEqual(rooms.list_active_snapshots(db, ROOM), [])
            self.assertEqual(len(events.replay(db, 0)), 1)
