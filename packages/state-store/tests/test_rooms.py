"""Room ledger tests against real SQLite stores, including separate writer locks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import StateStore, db as store_db, push, rooms


ROOM = "r-1"
BINDING = dict(node_id="node-a", adapter_id="codex", workspace_id="ws")
EPOCHS = dict(expected_room_epoch=1, expected_seat_epoch=1)
LOCAL_OWNER = dict(is_local_embedded=True, is_loopback_owner=True)
MESSAGE = dict(root_id="root", kind="user", body="Hello")
PEER_MESSAGE = dict(MESSAGE, kind="peer")


class MigrationTests(unittest.TestCase):
    def test_empty_and_v11_upgrade_then_reopen(self):
        for version in (0, 11):
            with self.subTest(version=version), TemporaryDirectory() as folder:
                if version:
                    with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:11]), \
                            closing(StateStore(folder)) as legacy, legacy.transaction() as db:
                        self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 11)
                        self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='rooms'").fetchone())
                        sub = push.subscribe(db, "https://push.example/one", "public", "secret")
                for first in (True, False):
                    with closing(StateStore(folder)) as store, store.transaction() as db:
                        versions = [r[0] for r in db.execute("SELECT version FROM schema_version ORDER BY version")]
                        self.assertEqual(versions, list(range(1, len(store_db._MIGRATIONS) + 1)))
                        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                        indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'idx_room_%'")}
                        self.assertEqual(indexes, {"idx_room_messages_room_id", "idx_room_tasks_room_status",
                                                   "idx_room_review_once"})
                        if version:
                            self.assertEqual(push.ids(db), (sub,))
                        if first:
                            room = rooms.create_room(db, "Test", "divide")
                        self.assertEqual(rooms.list_rooms(db), [room])


class RoomTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.store = StateStore(tmp.name)
        self.addCleanup(self.store.close)
        with self.store.transaction() as db:
            self.room = rooms.create_room(db, "Example", "divide", room_id=ROOM, now=0)

    def test_error_contract(self):
        for error, status, code in (
            (rooms.RoomNotFound, 404, "room_not_found"), (rooms.SeatNotFound, 404, "seat_not_found"),
            (rooms.TaskNotFound, 404, "task_not_found"), (rooms.RoomArchived, 409, "room_archived"),
            (rooms.RoomDeleted, 410, "room_deleted"), (rooms.RoomPaused, 409, "room_paused"),
            (rooms.StaleEpoch, 409, "stale_epoch"), (rooms.CyclicDependency, 400, "cyclic_dependency"),
            (rooms.DuplicateReviewTask, 409, "review_task_exists"), (rooms.InvalidRoomInput, 400, "invalid_request"),
            (rooms.UnmetDependencies, 409, "unmet_dependencies"),
        ):
            self.assertIsInstance(error(), rooms.RoomError)
            self.assertEqual((error().status, error().code), (status, code))

    def test_room_defaults_validation_and_scoped_reads(self):
        with self.store.transaction() as db:
            self.assertEqual(self.room, dict(id=ROOM, title="Example", mode="divide", status="active",
                                             lead_seat_id=None, phase="idle", epoch=1, unassisted_turns=0,
                                             max_turns=60, created_at=0, updated_at=0, deleted_at=None))
            other = rooms.create_room(db, "x" * 200, "independent", max_turns=200, now=1)
            self.assertRegex(other["id"], r"^[0-9a-f]{24}$")
            self.assertEqual(rooms.list_rooms(db, limit=1), [other])
            for changes in ({"title": ""}, {"title": "  "}, {"title": "x" * 201}, {"title": "a\nb"},
                            {"title": "x\x7f"}, {"title": "x\x80"}, {"title": "\ud800"}, {"mode": "other"},
                            {"room_id": "a/b"}, {"room_id": ROOM}, {"max_turns": 0}, {"max_turns": 201},
                            {"max_turns": True}, {"max_turns": 1.5}):
                with self.subTest(changes=changes), self.assertRaises(rooms.InvalidRoomInput):
                    rooms.create_room(db, **(dict(title="Test", mode="divide") | changes))
            for limit in (0, 201, True, 1.0):
                with self.assertRaises(rooms.InvalidRoomInput):
                    rooms.list_rooms(db, limit=limit)
                with self.assertRaises(rooms.InvalidRoomInput):
                    rooms.list_messages(db, ROOM, limit=limit)
            with self.assertRaises(rooms.RoomNotFound):
                rooms.add_seat(db, "missing", **BINDING)
            seat = rooms.add_seat(db, ROOM, **BINDING)
            task = rooms.create_task(db, ROOM, title="Task")
            with self.assertRaises(rooms.SeatNotFound):
                rooms.get_seat(db, other["id"], seat["id"])
            with self.assertRaises(rooms.TaskNotFound):
                rooms.admin_update_task(db, other["id"], task["id"], status="done")

    def test_nicknames_reserve_removed_seats_and_bound_suffixes(self):
        with self.store.transaction() as db:
            first = rooms.add_seat(db, ROOM, is_starter=True, **BINDING)
            self.assertIs(first["is_starter"], True)
            self.assertEqual(rooms.get_room(db, ROOM)["lead_seat_id"], first["id"])
            rooms.seat_remove(db, ROOM, first["id"])
            for _ in range(26):
                rooms.add_seat(db, ROOM, **BINDING)
            seats = rooms.list_seats(db, ROOM)
            self.assertEqual(tuple(s["nickname"] for s in seats), (*rooms.NICKNAMES, "atlas-2"))
            self.assertEqual(rooms.get_room(db, ROOM)["lead_seat_id"], seats[1]["id"])
            for name, expected in (("atlas", "atlas-3"), ("custom", "custom"), ("custom", "custom-2"),
                                   ("custom", "custom-3"), ("x" * 32, "x" * 32), ("x" * 32, "x" * 30 + "-2")):
                self.assertEqual(rooms.add_seat(db, ROOM, nickname=name, **BINDING)["nickname"], expected)
            for bad in ("", "A", "-abc", "a_b", "b\n", "x" * 33, True):
                with self.assertRaises(rooms.InvalidRoomInput):
                    rooms.add_seat(db, ROOM, nickname=bad, **BINDING)
            other = rooms.create_room(db, "Other", "divide")
            self.assertEqual(rooms.add_seat(db, other["id"], **BINDING)["nickname"], "atlas")

    def test_activity_dormancy_wake_and_afresh_preserve_binding_and_epoch(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            task = rooms.create_task(db, ROOM, title="Task")
            binding = dict(thread_id="thread", worktree_branch="hyperade/test", worktree_task_id="wt")
            rooms.seat_touch_activity(db, ROOM, sid, now=1, **binding)
            active = rooms.seat_set_status(db, ROOM, sid, "waiting", now=2)
            self.assertEqual((active["status"], active["last_activity_at"]), ("waiting", 2))
            self.assertEqual(rooms.seat_touch_activity(db, ROOM, sid, now=3), active | {"last_activity_at": 3})
            dormant = rooms.seat_dormant(db, ROOM, sid, expected_seat_epoch=1)
            self.assertEqual(dormant["status"], "dormant")
            self.assertEqual({k: dormant[k] for k in binding}, binding)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.claim_task(db, ROOM, task["id"], sid, **EPOCHS)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.update_task(db, ROOM, task["id"], seat_id=sid, status="done", expected_task_epoch=1, **EPOCHS)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.append_message(db, ROOM, from_seat_id=sid, **PEER_MESSAGE, **EPOCHS)
            with self.assertRaises(rooms.RoomError):
                rooms.seat_set_status(db, ROOM, sid, "idle")
            awake = rooms.seat_wake(db, ROOM, sid)
            self.assertEqual((awake["status"], awake["thread_id"]), ("idle", "thread"))
            fresh = rooms.seat_afresh(db, ROOM, sid, expected_seat_epoch=1)
            self.assertEqual((fresh["thread_id"], fresh["epoch"], fresh["worktree_task_id"]), (None, 1, "wt"))
            for status in ("removed", "dormant", "invalid", None):
                with self.assertRaises(rooms.InvalidRoomInput):
                    rooms.seat_set_status(db, ROOM, sid, status)
            cleared = rooms.seat_set_status(db, ROOM, sid, "busy", worktree_branch=None, thread_id="next")
            self.assertEqual((cleared["worktree_branch"], cleared["thread_id"]), (None, "next"))

    def test_binding_validation_and_rebinding_a_dormant_seat(self):
        with self.store.transaction() as db:
            for changes in ({"node_id": "bad/id"}, {"adapter_id": ""}, {"workspace_id": " "},
                            {"is_starter": 1}, {"permission_tier": "admin"}, {"thread_id": 1}):
                with self.subTest(changes=changes), self.assertRaises(rooms.InvalidRoomInput):
                    rooms.add_seat(db, ROOM, **(BINDING | changes))
            seat = rooms.add_seat(db, ROOM, thread_id="old", permission_tier="full_access", **BINDING, **LOCAL_OWNER)
            sid = seat["id"]
            rooms.seat_touch_activity(db, ROOM, sid, worktree_branch="hyperade/old", worktree_task_id="old", **LOCAL_OWNER)
            rooms.seat_dormant(db, ROOM, sid)
            rebound = rooms.seat_rebind(db, ROOM, sid, **BINDING, **LOCAL_OWNER)
            self.assertEqual((rebound["permission_tier"], rebound["status"], rebound["epoch"]), ("ask", "dormant", 2))
            self.assertEqual((rebound["thread_id"], rebound["worktree_branch"], rebound["worktree_task_id"]),
                             (None, None, None))
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.seat_set_permission(db, ROOM, sid, "admin")
            with self.assertRaises(rooms.StaleEpoch):
                rooms.seat_remove(db, ROOM, sid, expected_seat_epoch=1)
            self.assertEqual(rooms.get_seat(db, ROOM, sid), rebound)

    def test_remove_releases_all_doing_only_and_cannot_wake(self):
        with self.store.transaction() as db:
            sid, other = [rooms.add_seat(db, ROOM, **BINDING)["id"] for _ in range(2)]
            a, b, done, keep = [rooms.create_task(db, ROOM, title=str(i))["id"] for i in range(4)]
            for tid in (a, b, done):
                rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)
            finished = rooms.update_task(db, ROOM, done, status="done", seat_id=sid, expected_task_epoch=2, **EPOCHS)
            unrelated = rooms.claim_task(db, ROOM, keep, other, **EPOCHS)
            removed = rooms.seat_remove(db, ROOM, sid, expected_seat_epoch=1, now=7)
            self.assertEqual((removed["status"], removed["epoch"]), ("removed", 2))
            self.assertEqual(rooms.get_room(db, ROOM)["lead_seat_id"], other)
            released = rooms.list_tasks(db, ROOM, status="open")
            self.assertEqual([(t["id"], t["owner_seat_id"], t["epoch"], t["updated_at"]) for t in released],
                             [(a, None, 3, 7), (b, None, 3, 7)])
            self.assertEqual(rooms.get_task(db, ROOM, done), finished)
            self.assertEqual(rooms.get_task(db, ROOM, keep), unrelated)
            for fn, opts in ((rooms.seat_dormant, {}), (rooms.seat_wake, {}), (rooms.seat_remove, {}),
                             (rooms.seat_rebind, BINDING), (rooms.seat_afresh, {}), (rooms.seat_touch_activity, {}),
                             (rooms.seat_set_permission, {"permission_tier": "plan"})):
                with self.subTest(fn=fn.__name__), self.assertRaises(rooms.SeatNotFound):
                    fn(db, ROOM, sid, **opts)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.claim_task(db, ROOM, a, sid, expected_room_epoch=1, expected_seat_epoch=2)
            self.assertEqual(rooms.claim_task(db, ROOM, a, other, expected_task_epoch=3, **EPOCHS)["epoch"], 4)

    def test_rebind_discards_privileges_history_survives_and_rollback_is_atomic(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, thread_id="old", **BINDING)["id"]
            rooms.seat_set_permission(db, ROOM, sid, "full_access", **LOCAL_OWNER)
            seat = rooms.seat_set_status(db, ROOM, sid, "busy", **LOCAL_OWNER)
            msg = rooms.append_message(db, ROOM, root_id="root", kind="peer", body="Hi", from_seat_id=sid, **EPOCHS)
            task = rooms.create_task(db, ROOM, title="Task")
            claimed = rooms.claim_task(db, ROOM, task["id"], sid, **EPOCHS, **LOCAL_OWNER)
        with self.assertRaisesRegex(RuntimeError, "abort"), self.store.transaction() as db:
            rooms.seat_remove(db, ROOM, sid)
            raise RuntimeError("abort")
        with self.store.transaction() as db:
            self.assertEqual(rooms.get_seat(db, ROOM, sid), seat)
            self.assertEqual(rooms.get_task(db, ROOM, task["id"]), claimed)
            self.assertEqual(rooms.get_room(db, ROOM)["lead_seat_id"], sid)
            new = dict(node_id="node-b", adapter_id="agy-acp", workspace_id="ws2", thread_id="new",
                       worktree_branch="hyperade/new", worktree_task_id="wt")
            rebound = rooms.seat_rebind(db, ROOM, sid, expected_seat_epoch=1, permission_tier="full_access",
                                        **new, **LOCAL_OWNER)
            self.assertEqual({k: rebound[k] for k in new}, new)
            self.assertEqual((rebound["nickname"], rebound["permission_tier"], rebound["epoch"], rebound["status"]),
                             (seat["nickname"], "ask", 2, "idle"))
            self.assertEqual(rooms.list_messages(db, ROOM), [msg])
            reopened = rooms.get_task(db, ROOM, task["id"])
            self.assertEqual((reopened["status"], reopened["owner_seat_id"], reopened["epoch"]), ("open", None, 3))
            with self.assertRaises(rooms.StaleEpoch):
                rooms.seat_set_permission(db, ROOM, sid, "full_access", expected_seat_epoch=1)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.seat_touch_activity(db, ROOM, sid, thread_id="late", expected_seat_epoch=1)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.append_message(db, ROOM, from_seat_id=sid, **PEER_MESSAGE, **EPOCHS)
            self.assertEqual(rooms.get_seat(db, ROOM, sid), rebound)

    def test_paused_allows_setup_but_not_dispatch_or_guarded_updates(self):
        with self.store.transaction() as db:
            db.execute("UPDATE rooms SET status='paused' WHERE id=?", (ROOM,))
            seat = rooms.add_seat(db, ROOM, **BINDING)
            task = rooms.create_task(db, ROOM, title="Task")
            rooms.append_message(db, ROOM, **MESSAGE)
            self.assertEqual(rooms.list_rooms(db), [])
            self.assertEqual(rooms.list_rooms(db, status="paused"), rooms.list_rooms(db, status="all"))
            with self.assertRaises(rooms.RoomPaused):
                rooms.claim_task(db, ROOM, task["id"], seat["id"], **EPOCHS)
            with self.assertRaises(rooms.RoomPaused):
                rooms.append_message(db, ROOM, from_seat_id=seat["id"], **PEER_MESSAGE, **EPOCHS)
            for opts in ({"seat_id": seat["id"], **EPOCHS}, {"expected_room_epoch": 1}, {"expected_task_epoch": 1}):
                with self.assertRaises(rooms.RoomPaused):
                    rooms.update_task(db, ROOM, task["id"], status="done", **opts)
            self.assertEqual(rooms.list_tasks(db, ROOM), [task])

    def test_archive_is_readable_and_deleted_is_a_monotonic_tombstone(self):
        with self.store.transaction() as db:
            seat = rooms.add_seat(db, ROOM, **BINDING)
            sid = seat["id"]
            task = rooms.create_task(db, ROOM, title="Task")
            msg = rooms.append_message(db, ROOM, **MESSAGE)
            archived = rooms.room_archive(db, ROOM, expected_room_epoch=1, now=10)
            self.assertEqual((archived["status"], archived["epoch"]), ("archived", 2))
            self.assertEqual(rooms.list_rooms(db, status="archived"), [archived])
            self.assertEqual(rooms.list_seats(db, ROOM), [seat])
            self.assertEqual(rooms.list_tasks(db, ROOM), [task])
            self.assertEqual(rooms.list_messages(db, ROOM), [msg])
            for error in (rooms.RoomArchived, rooms.RoomDeleted):
                if error is rooms.RoomDeleted:
                    deleted = rooms.room_delete(db, ROOM, now=20)
                    self.assertEqual((deleted["status"], deleted["epoch"], deleted["deleted_at"]), ("deleted", 3, 20))
                    with self.assertRaises(error):
                        rooms.room_delete(db, ROOM, now=21)
                    with self.assertRaises(error):
                        rooms.create_room(db, "Again", "divide", room_id=ROOM)
                for fn, args, opts in (
                    (rooms.room_archive, (), {"expected_room_epoch": 1}),
                    (rooms.add_seat, (), BINDING), (rooms.seat_remove, (sid,), {}),
                    (rooms.seat_rebind, (sid,), BINDING), (rooms.seat_touch_activity, (sid,), {}),
                    (rooms.seat_set_permission, (sid, "full_access"), {}),
                    (rooms.create_task, (), {"title": "New"}), (rooms.claim_task, (task["id"], sid), EPOCHS),
                    (rooms.update_task, (task["id"],), {"status": "done"}),
                    (rooms.admin_update_task, (task["id"],), {"status": "open"}),
                    (rooms.append_message, (), MESSAGE), (rooms.append_message, (), PEER_MESSAGE),
                ):
                    with self.subTest(error=error.code, fn=fn.__name__), self.assertRaises(error):
                        fn(db, ROOM, *args, **opts)
            self.assertEqual(rooms.get_room(db, ROOM), deleted)

    def test_only_old_archives_are_purged_with_children_and_replies(self):
        with self.store.transaction() as db:
            rooms.add_seat(db, ROOM, **BINDING)
            rooms.create_task(db, ROOM, title="Task")
            msg = rooms.append_message(db, ROOM, **MESSAGE)
            rooms.append_message(db, ROOM, reply_to_msg_id=msg["id"], **MESSAGE)
            rooms.room_archive(db, ROOM, now=10)
            for key in ("newer", "gone", "live"):
                rooms.create_room(db, "Other", "divide", room_id=key, now=0)
            rooms.room_archive(db, "newer", now=12)
            rooms.room_delete(db, "gone", now=0)
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.purge_archived_rooms(db, older_than_seconds=-1)
            self.assertEqual(rooms.purge_archived_rooms(db, now=30 * 86400 + 9), 0)
            self.assertEqual(rooms.purge_archived_rooms(db, now=30 * 86400 + 11), 1)
            self.assertEqual({r["id"] for r in rooms.list_rooms(db, status="all")}, {"newer", "gone", "live"})
            with self.assertRaises(rooms.RoomNotFound):
                rooms.get_room(db, ROOM)
            for table in ("room_seats", "room_tasks", "room_messages"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_two_connections_claim_once(self):
        with self.store.transaction() as db:
            seats = [rooms.add_seat(db, ROOM, **BINDING)["id"] for _ in range(2)]
            tid = rooms.create_task(db, ROOM, title="Task")["id"]
        barrier = Barrier(2, timeout=5)

        def claim(store, sid):
            try:
                with store.transaction() as db:
                    barrier.wait()
                    return rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)["owner_seat_id"]
            except rooms.StaleEpoch:
                return "stale"

        with closing(StateStore(self.folder)) as other, ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, (self.store, other), seats))
        with self.store.transaction() as db:
            task = rooms.get_task(db, ROOM, tid)
            self.assertEqual((task["status"], task["epoch"]), ("doing", 2))
            self.assertIn(task["owner_seat_id"], seats)
            self.assertCountEqual(results, ["stale", task["owner_seat_id"]])

    def test_update_task_cannot_omit_all_guards(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            tid = rooms.create_task(db, ROOM, title="Task")["id"]
            claimed = rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.update_task(db, ROOM, tid, status="done", result_summary="late")
            for opts in ({"expected_room_epoch": 2}, {"expected_task_epoch": 1}):
                with self.assertRaises(rooms.StaleEpoch):
                    rooms.admin_update_task(db, ROOM, tid, status="open", **opts)
            self.assertEqual(rooms.get_task(db, ROOM, tid), claimed)

    def test_removed_owner_cannot_resume_need_task(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            tid = rooms.create_task(db, ROOM, title="Task")["id"]
            claimed = rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)
            need = rooms.update_task(db, ROOM, tid, status="need", seat_id=sid,
                                     expected_task_epoch=claimed["epoch"], **EPOCHS)
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.admin_update_task(db, ROOM, tid, status="doing")
            removed = rooms.seat_remove(db, ROOM, sid)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.update_task(db, ROOM, tid, status="doing")
            with self.assertRaises(rooms.StaleEpoch):
                rooms.update_task(db, ROOM, tid, status="doing", seat_id=sid, expected_room_epoch=1,
                                  expected_seat_epoch=removed["epoch"], expected_task_epoch=need["epoch"])
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.admin_update_task(db, ROOM, tid, status="doing")
            self.assertEqual(rooms.get_task(db, ROOM, tid), need)

    def test_same_seat_reclaim_requires_current_task_epoch_and_ownership(self):
        with self.store.transaction() as db:
            sid, other = [rooms.add_seat(db, ROOM, **BINDING)["id"] for _ in range(2)]
            tid = rooms.create_task(db, ROOM, title="Task")["id"]
            first = rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)
            opened = rooms.update_task(db, ROOM, tid, status="open", seat_id=sid,
                                       expected_task_epoch=first["epoch"], **EPOCHS)
            self.assertIsNone(opened["owner_seat_id"])
            with self.assertRaises(rooms.StaleEpoch):
                rooms.update_task(db, ROOM, tid, status="done", seat_id=sid,
                                  expected_task_epoch=opened["epoch"], **EPOCHS)
            current = rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)
            self.assertEqual((first["epoch"], opened["epoch"], current["epoch"]), (2, 3, 4))
            for opts in ({"seat_id": sid, "expected_task_epoch": 2}, {"seat_id": sid},
                         {"seat_id": other, "expected_task_epoch": 4}):
                with self.subTest(opts=opts), self.assertRaises(rooms.StaleEpoch):
                    rooms.update_task(db, ROOM, tid, status="done", **opts, **EPOCHS)
            self.assertEqual(rooms.get_task(db, ROOM, tid), current)

    def test_message_kinds_enforce_sender_in_active_and_paused_rooms(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            accepted = []
            for status in ("active", "paused"):
                db.execute("UPDATE rooms SET status=? WHERE id=?", (status, ROOM))
                for kind in ("peer", "question", "answer", "review"):
                    msg = dict(MESSAGE, kind=kind)
                    for opts in ({}, EPOCHS):
                        with self.subTest(status=status, kind=kind, opts=opts), self.assertRaises(rooms.InvalidRoomInput):
                            rooms.append_message(db, ROOM, **msg, **opts)
                    if status == "paused":
                        with self.assertRaises(rooms.RoomPaused):
                            rooms.append_message(db, ROOM, from_seat_id=sid, **msg, **EPOCHS)
                    else:
                        accepted.append(rooms.append_message(db, ROOM, from_seat_id=sid, **msg, **EPOCHS))
                for kind in ("user", "system"):
                    msg = dict(MESSAGE, kind=kind)
                    for opts in ({"from_seat_id": sid}, {"expected_seat_epoch": 1}, {"from_seat_id": sid, **EPOCHS}):
                        with self.subTest(status=status, kind=kind, opts=opts), self.assertRaises(rooms.InvalidRoomInput):
                            rooms.append_message(db, ROOM, **msg, **opts)
                    with self.assertRaises(rooms.StaleEpoch):
                        rooms.append_message(db, ROOM, expected_room_epoch=2, **msg)
                    accepted.append(rooms.append_message(db, ROOM, expected_room_epoch=1, **msg))
            self.assertEqual(rooms.list_messages(db, ROOM), accepted[::-1])

    def test_stale_generations_and_missing_sender_epochs_cannot_write(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            task = rooms.create_task(db, ROOM, title="Task")
            tid = task["id"]
            with self.assertRaises(rooms.StaleEpoch):
                rooms.room_archive(db, ROOM, expected_room_epoch=2)
            for field in ("expected_room_epoch", "expected_seat_epoch", "expected_task_epoch"):
                for value in (0, 2, True):
                    opts = EPOCHS | {field: value}
                    with self.subTest(opts=opts), self.assertRaises(rooms.StaleEpoch):
                        rooms.claim_task(db, ROOM, tid, sid, **opts)
                    with self.assertRaises(rooms.StaleEpoch):
                        rooms.update_task(db, ROOM, tid, seat_id=sid, status="done", **opts)
                    if field != "expected_task_epoch":
                        with self.assertRaises(rooms.StaleEpoch):
                            rooms.append_message(db, ROOM, from_seat_id=sid, **PEER_MESSAGE, **opts)
            for opts in ({}, {"expected_seat_epoch": 1}, {"expected_room_epoch": 1}):
                with self.assertRaises(rooms.StaleEpoch):
                    rooms.append_message(db, ROOM, from_seat_id=sid, **PEER_MESSAGE, **opts)
                with self.assertRaises(rooms.StaleEpoch):
                    rooms.update_task(db, ROOM, tid, seat_id=sid, status="done", **opts)
            for opts in (EPOCHS, {"expected_task_epoch": 1}, {"expected_room_epoch": 1}):
                with self.assertRaises(rooms.RoomError):
                    rooms.update_task(db, ROOM, tid, status="done", **opts)
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.admin_update_task(db, ROOM, tid, status="doing")
            self.assertEqual(rooms.get_task(db, ROOM, tid), task)
            self.assertEqual(rooms.list_messages(db, ROOM), [])
            current = rooms.claim_task(db, ROOM, tid, sid, expected_task_epoch=1, **EPOCHS)
            with self.assertRaises(rooms.StaleEpoch):
                rooms.update_task(db, ROOM, tid, seat_id=sid, status="done", expected_task_epoch=1, **EPOCHS)
            self.assertEqual(rooms.get_task(db, ROOM, tid), current)
            done = rooms.update_task(db, ROOM, tid, seat_id=sid, status="done", expected_task_epoch=2, **EPOCHS)
            self.assertEqual((done["status"], done["epoch"]), ("done", 3))

    def test_needs_are_same_room_acyclic_and_all_must_be_done(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            other = rooms.create_room(db, "Other", "divide")
            foreign = rooms.create_task(db, other["id"], title="Foreign")["id"]
            a = rooms.create_task(db, ROOM, title="A")
            b = rooms.create_task(db, ROOM, title="B", needs=[a["id"]])
            c = rooms.create_task(db, ROOM, title="C", needs=(b["id"],))
            for needs in ([foreign], ["missing"], [None], a["id"], [a["id"], a["id"]]):
                with self.subTest(needs=needs), self.assertRaises(rooms.InvalidRoomInput):
                    rooms.create_task(db, ROOM, title="Bad", needs=needs)
                with self.assertRaises(rooms.InvalidRoomInput):
                    rooms.admin_update_task(db, ROOM, b["id"], needs=needs)
            with patch.object(rooms.secrets, "token_hex", return_value="self"), self.assertRaises(rooms.CyclicDependency):
                rooms.create_task(db, ROOM, title="Self", needs=["self"])
            # A -> C -> B -> A has no shorter cycle that could mask a shallow check.
            for target in (a, b, c):
                with self.assertRaises(rooms.CyclicDependency):
                    rooms.admin_update_task(db, ROOM, a["id"], needs=[target["id"]])
            self.assertEqual(rooms.list_tasks(db, ROOM), [a, b, c])
            updated = rooms.admin_update_task(db, ROOM, c["id"], needs=[a["id"], b["id"]])
            self.assertEqual((updated["needs"], updated["epoch"]), ([a["id"], b["id"]], 2))
            for target in (a, b):
                with self.assertRaises(rooms.UnmetDependencies):
                    rooms.claim_task(db, ROOM, c["id"], sid, **EPOCHS)
                rooms.admin_update_task(db, ROOM, target["id"], status="done")
            self.assertEqual(rooms.claim_task(db, ROOM, c["id"], sid, **EPOCHS)["status"], "doing")

    def test_review_index_guards_insert_and_reopen_until_terminal(self):
        with self.store.transaction() as db:
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            review = dict(title="Review", kind="review")
            tid = rooms.create_task(db, ROOM, **review)["id"]
            other = rooms.create_room(db, "Other", "divide")
            rooms.create_task(db, other["id"], **review)
            for status in ("open", "doing", "need"):
                if status == "doing":
                    rooms.claim_task(db, ROOM, tid, sid, **EPOCHS)
                if status == "need":
                    rooms.update_task(db, ROOM, tid, status=status, seat_id=sid, expected_task_epoch=2, **EPOCHS)
                with self.subTest(status=status), self.assertRaises(rooms.DuplicateReviewTask):
                    rooms.create_task(db, ROOM, **review)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO room_tasks(id,room_id,title,kind,updated_at) VALUES ('t',?,'R','review',1)", (ROOM,))
            rooms.update_task(db, ROOM, tid, status="done", seat_id=sid, expected_task_epoch=3, **EPOCHS)
            new = rooms.create_task(db, ROOM, **review)
            with self.assertRaises(rooms.DuplicateReviewTask):
                rooms.admin_update_task(db, ROOM, tid, status="open")
            rooms.admin_update_task(db, ROOM, new["id"], status="cancelled")
            opened = rooms.admin_update_task(db, ROOM, tid, status="open")
            self.assertEqual((opened["status"], opened["owner_seat_id"]), ("open", None))

    def test_message_scope_unicode_and_exclusive_pagination(self):
        with self.store.transaction() as db:
            other = rooms.create_room(db, "Other", "divide")["id"]
            sid = rooms.add_seat(db, ROOM, **BINDING)["id"]
            body = "😀界e\u0301\r\nline two"
            first = rooms.append_message(db, ROOM, root_id="r", kind="user", body=body, to_seat_id=sid, now=5)
            self.assertEqual((first["head_line"], first["char_len"], first["room_epoch"]), ("😀界e\u0301", len(body), 1))
            foreign = rooms.append_message(db, other, **MESSAGE)
            with self.assertRaises(rooms.InvalidRoomInput):
                rooms.append_message(db, ROOM, reply_to_msg_id=foreign["id"], **MESSAGE)
            with self.assertRaises(rooms.MessageNotFound):
                rooms.get_message(db, other, first["id"])
            with self.assertRaises(rooms.SeatNotFound):
                rooms.append_message(db, other, to_seat_id=sid, **MESSAGE)
            reply = rooms.append_message(db, ROOM, root_id="r", kind="answer", body="😀" * 201 + "\rX",
                                         from_seat_id=sid, reply_to_msg_id=first["id"], now=5, **EPOCHS)
            self.assertEqual((reply["head_line"], reply["char_len"]), ("😀" * 200, 203))
            self.assertEqual(rooms.get_message(db, ROOM, reply["id"]), reply)
            last = rooms.append_message(db, ROOM, now=5, **MESSAGE)
            page = rooms.list_messages(db, ROOM, limit=2)
            self.assertEqual(page, [last, reply])
            self.assertEqual(rooms.list_messages(db, ROOM, before_id=page[-1]["id"], limit=2), [first])
            self.assertEqual(rooms.list_messages(db, ROOM, before_id=first["id"]), [])

    def test_artifact_links_stripped_before_storage_and_message_measurement(self):
        grant = "/api/nodes/node-a/artifacts/image/example-grant"
        with self.store.transaction() as db:
            room = rooms.create_room(db, grant, "divide")
            task = rooms.create_task(db, room["id"], title=grant, description=grant)
            updated = rooms.admin_update_task(db, room["id"], task["id"], result_summary=grant)
            msg = rooms.append_message(db, room["id"], kind="system", root_id="r", body=grant)
            for field in (room["title"], task["title"], task["description"], updated["result_summary"],
                          msg["head_line"], msg["body"]):
                self.assertEqual(field, "[attachment]")
            self.assertEqual(msg["char_len"], len("[attachment]"))
