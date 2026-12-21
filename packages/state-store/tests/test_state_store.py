import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from time import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import InvalidTransitionError, StateStore, events, push, tasks, worktrees
from hyperade_state_store.db import add_clip, delete_clip, list_clips


KEY = ("local", "codex", "thread")


def event(kind, **payload):
    return dict(node_id=KEY[0], adapter_id=KEY[1], thread_id=KEY[2], type=kind, payload=payload)


def windows_dacl(path):
    import ctypes as c

    api = c.WinDLL("advapi32", use_last_error=True)
    size, text = c.c_ulong(), c.c_void_p()
    api.GetFileSecurityW(str(path), 4, None, 0, c.byref(size))
    buf = c.create_string_buffer(size.value)
    if not api.GetFileSecurityW(str(path), 4, buf, size, c.byref(size)):
        raise c.WinError(c.get_last_error())
    if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(buf, 1, 4, c.byref(text), None):
        raise c.WinError(c.get_last_error())
    try:
        return c.wstring_at(text)
    finally:
        c.windll.kernel32.LocalFree(text)


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root)
        self.addCleanup(lambda: self.store.close())

    def restart(self):
        self.store.close()
        self.store = StateStore(self.root)

    def test_schema_pragmas_and_permissions(self):
        self.assertEqual(self.store.path, self.root / "state.db")
        for _ in range(2):
            with self.store.transaction() as db:
                for name, value in (("journal_mode", "wal"), ("synchronous", 1), ("foreign_keys", 1),
                                    ("busy_timeout", 5000)):
                    self.assertEqual(db.execute("PRAGMA " + name).fetchone()[0], value)
                self.assertEqual([row[0] for row in db.execute("SELECT version FROM schema_version")], list(range(1, 19)))
            for suffix in ("", "-wal", "-shm"):
                path = self.root / ("state.db" + suffix)
                if os.name == "nt":
                    self.assertRegex(windows_dacl(path), r"^D:P(?:AI|AR)*\(A;;FA;;;(?:OW|S-1-3-4)\)$")
                else:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.restart()

    def test_v15_upgrade_and_policy_audit(self):
        from contextlib import closing
        from unittest.mock import patch
        from hyperade_state_store import db as store_db, rooms

        path = self.root / "v15"
        policies = {"ask": "default", "read_only": "read_only", "plan": "read_only",
                    "auto_edit": "workspace_auto", "full_access": "full_access"}
        with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:15]), closing(StateStore(path)) as old:
            with old.transaction() as db:
                task_id = tasks.create(db, *KEY)
                rooms.create_room(db, "Existing", "divide", room_id="r")
                db.execute("""INSERT INTO room_seats(id, room_id, nickname, node_id, adapter_id, workspace_id)
                              VALUES ('s', 'r', 'atlas', 'local', 'codex', 'ws')""")
                seat = rooms.get_seat(db, "r", "s")
                self.assertNotIn("execution_policy", seat)
                db.executemany("""INSERT INTO room_seats(id, room_id, nickname, node_id, adapter_id, workspace_id, permission_tier)
                                  VALUES (?, 'r', ?, 'local', 'codex', 'ws', ?)""", [(t, t, t) for t in policies])
        with closing(StateStore(path)) as store, store.transaction() as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 18)
            self.assertEqual(worktrees.list_slots(db), [])
            self.assertEqual(rooms.get_seat(db, "r", seat["id"]),
                             dict(seat, execution_policy="default", policy_enforcement="prompt_only"))
            for tier, policy in policies.items():
                migrated = rooms.get_seat(db, "r", tier)
                self.assertEqual((migrated["execution_policy"], migrated["policy_enforcement"]), (policy, "prompt_only"))
            task, = tasks.list_tasks(db)
            self.assertEqual((task["id"], task["execution_policy"], task["policy_enforcement"]),
                             (task_id, "default", "prompt_only"))
            tasks.start(db, KEY, dict(execution_policy="workspace_auto", policy_enforcement="enforced"))
            tasks.observe(db, event("thread.updated", execution_policy=[], policy_enforcement="bad"))
            task, = tasks.list_tasks(db)
            self.assertEqual((task["execution_policy"], task["policy_enforcement"]), ("workspace_auto", "enforced"))

    def test_v16_upgrade_adds_automations_schedule_json_without_breaking_cascade(self):
        from contextlib import closing
        from unittest.mock import patch
        from hyperade_state_store import db as store_db

        path = self.root / "v16"
        with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:16]), closing(StateStore(path)) as old:
            with old.transaction() as db:
                self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 16)
                cols = {row[1] for row in db.execute("PRAGMA table_info(automations)")}
                self.assertNotIn("schedule_json", cols)
                db.execute("""INSERT INTO automations(id, name, enabled, trigger_kind, interval_s, target_kind,
                              target_json, prompt_template, created_at, updated_at)
                              VALUES ('a-1', 'Legacy', 1, 'interval', 60, 'room', '{"room_id":"r"}', 'ping', 1, 1)""")
                db.execute("INSERT INTO automation_runs(run_id, auto_id, started_at) VALUES ('run-1', 'a-1', 2)")
        with closing(StateStore(path)) as store, store.transaction() as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 18)
            cols = {row[1] for row in db.execute("PRAGMA table_info(automations)")}
            self.assertIn("schedule_json", cols)
            row = db.execute("SELECT id, schedule_json FROM automations WHERE id='a-1'").fetchone()
            self.assertEqual((row["id"], row["schedule_json"]), ("a-1", None))
            self.assertEqual(db.execute("SELECT count(*) FROM automation_runs WHERE auto_id='a-1'").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            db.execute("DELETE FROM automations WHERE id='a-1'")
            self.assertEqual(db.execute("SELECT count(*) FROM automation_runs WHERE auto_id='a-1'").fetchone()[0], 0)

    def test_v17_upgrade_adds_automation_runs_digest_json(self):
        from contextlib import closing
        from unittest.mock import patch
        from hyperade_state_store import db as store_db

        path = self.root / "v17"
        with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:17]), closing(StateStore(path)) as old:
            with old.transaction() as db:
                self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 17)
                cols = {row[1] for row in db.execute("PRAGMA table_info(automation_runs)")}
                self.assertNotIn("digest_json", cols)
                db.execute("""INSERT INTO automations(id, name, enabled, trigger_kind, interval_s, target_kind,
                              target_json, prompt_template, created_at, updated_at)
                              VALUES ('a-17', 'Daily', 1, 'interval', 86400, 'thread',
                                      '{"node_id":"local","adapter_id":"codex","workspace_id":"ws"}', 'ping', 1, 1)""")
                db.execute("INSERT INTO automation_runs(run_id, auto_id, started_at) VALUES ('run-17', 'a-17', 2)")
        with closing(StateStore(path)) as store, store.transaction() as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 18)
            cols = {row[1] for row in db.execute("PRAGMA table_info(automation_runs)")}
            self.assertIn("digest_json", cols)
            row = db.execute("SELECT run_id, digest_json FROM automation_runs WHERE run_id='run-17'").fetchone()
            self.assertEqual((row["run_id"], row["digest_json"]), ("run-17", None))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_policy_resets_only_for_a_new_turn(self):
        with self.store.transaction() as db:
            first = dict(turn_id="one", execution_policy="read_only", policy_enforcement="enforced")
            tasks.start(db, KEY, first, explicit=True)
            tasks.start(db, KEY, {"turn_id": "one"}, explicit=True)
            tasks.observe(db, event("turn.started", turn_id="one"))
            tasks.observe(db, event("turn.completed", turn_id="one"))
            task, = tasks.list_tasks(db)
            self.assertEqual((task["turn_count"], task["execution_policy"], task["policy_enforcement"]),
                             (1, "read_only", "enforced"))
            tasks.start(db, KEY, {"turn_id": "two"}, explicit=True)
            task, = tasks.list_tasks(db)
            self.assertEqual((task["turn_count"], task["execution_policy"], task["policy_enforcement"]),
                             (2, "default", "prompt_only"))

    def test_worktree_slots_are_global_and_reusable(self):
        fixture = Path(__file__).resolve().parents[2] / "protocol" / "fixtures" / "worktree_runtime.json"
        for vector in json.loads(fixture.read_bytes())["slot_vectors"]:
            self.assertEqual(worktrees.port_base(vector["slot_id"]), vector["port_base"])
        with self.store.transaction() as db:
            first = worktrees.allocate_slot(db, "a", "task", linked_dirs=["target"], now=0)
            self.assertTrue(db.in_transaction)
            self.assertEqual((first["slot_id"], first["linked_dirs"], first["created_at"]), (1, ["target"], 0))
            second = worktrees.allocate_slot(db, "b", "task")
            self.assertEqual(second["port_base"], 19020)
            self.assertEqual(worktrees.list_slots(db, "a"), [first])
            self.assertEqual(worktrees.list_slots(db), [first, second])
            for slot in range(3, 65):
                self.assertEqual(worktrees.allocate_slot(db, "a", str(slot))["slot_id"], slot)
            self.assertEqual(worktrees.allocate_slot(db, "a", "task"), first)
            with self.assertRaises(worktrees.WorktreeSlotExhausted):
                worktrees.allocate_slot(db, "c", "task")
            self.assertTrue(worktrees.release_slot(db, "a", "task"))
            self.assertFalse(worktrees.release_slot(db, "a", "task"))
            self.assertIsNone(worktrees.get_slot(db, "a", "task"))
            self.assertEqual(worktrees.allocate_slot(db, "c", "task")["slot_id"], 1)

    def test_v13_upgrade_room_budget_and_wait_edge_lifetime(self):
        from unittest.mock import patch
        from hyperade_state_store import db as store_db, rooms

        with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:13]):
            legacy = StateStore(self.root / "v13")
            self.addCleanup(legacy.close)
            with legacy.transaction() as db:
                rooms.create_room(db, "Existing", "divide", room_id="room")
            legacy.close()
        upgraded = StateStore(self.root / "v13")
        self.addCleanup(upgraded.close)
        with upgraded.transaction() as db:
            self.assertEqual(rooms.get_room(db, "room")["title"], "Existing")
            db.execute("INSERT INTO room_budgets(root_id,room_id,updated_at) VALUES ('root','room',1)")
            self.assertEqual(tuple(db.execute("SELECT used_count,max_count FROM room_budgets").fetchone()), (0, 20))
            db.execute("INSERT INTO room_wait_edges VALUES ('room','a','b',1,10)")
            db.execute("DELETE FROM rooms WHERE id='room'")
            self.assertFalse(db.execute("SELECT 1 FROM room_budgets").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM room_wait_edges").fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_push_v10_upgrade_limit_and_rotation(self):
        from unittest.mock import patch
        from hyperade_state_store import db as store_db

        with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:10]):
            legacy = StateStore(self.root / "legacy")
            with legacy.transaction() as db:
                task = tasks.create(db, *KEY)
            legacy.close()
        store = StateStore(self.root / "legacy")
        self.addCleanup(store.close)
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchone()[0], task)
            for i in range(32):
                sid = push.subscribe(db, f"https://push.example/{i}", "public", "secret")
            self.assertRegex(sid, r"^psub-[0-9a-f]{32}$")
            self.assertEqual(push.subscribe(db, "https://push.example/31", "public", "secret"), sid)
            with self.assertRaises(OverflowError):
                push.subscribe(db, "https://push.example/32", "public", "secret")
            new = push.subscribe(db, "https://push.example/31", "new", "secret")
            self.assertNotEqual(sid, new)
            self.assertFalse(push.remove(db, sid))
            self.assertIsNone(push.get(db, new)["last_used_at"])
            self.assertEqual(len(push.ids(db)), 32)

    def test_task_window_is_sql_limited_ordered_and_filters_before_limit(self):
        with self.store.transaction() as db:
            db.executemany("""INSERT INTO tasks(node_id, adapter_id, thread_id, state, created_at, updated_at, revoked)
                              VALUES (?, 'codex', ?, 'DONE', 0, ?, ?)""",
                           (("local" if i != 502 else "peer", str(i), i // 2, i == 503) for i in range(504)))
            sql = []
            db.set_trace_callback(sql.append)
            rows = tasks.list_tasks(db, node_id="local", state="DONE", limit=2)
            self.assertEqual([row["thread_id"] for row in rows], ["501", "500"])
            self.assertIn("ORDER BY updated_at DESC, id DESC LIMIT 2", sql[-1])
            self.assertEqual(len(tasks.list_tasks(db, limit=10**30)), 500)
            self.assertEqual(tasks.list_tasks(db, limit=-1)[0]["thread_id"], "502")
            self.assertEqual(tasks.list_tasks(db, limit=0, include_revoked=True)[0]["thread_id"], "503")
            self.assertEqual(len(tasks.list_tasks(db)), 503)
            for bad in (True, 1.5, "1; DELETE FROM tasks"):
                with self.subTest(limit=bad), self.assertRaises(ValueError):
                    tasks.list_tasks(db, limit=bad)

    def test_task_window_survives_legacy_projection_without_leaking_to_other_calls(self):
        from contextvars import Context

        with self.store.transaction() as db:
            for i in range(4):
                tasks.create(db, "local", "codex", str(i))
            with self.assertRaises(RuntimeError), tasks.recent_window(2):
                self.assertEqual(len(tasks.list_tasks(db)), 2)
                self.assertEqual(len(tasks.list_tasks(db, limit=3)), 2)
                self.assertEqual(len(tasks.list_tasks(db, limit=1)), 1)
                self.assertEqual(len(Context().run(tasks.list_tasks, db)), 4)
                raise RuntimeError("projection failed")
            self.assertEqual(len(tasks.list_tasks(db)), 4)

    def test_all_transitions_and_explicit_restarts(self):
        allowed = {"IDLE": {"RUNNING"}, "RUNNING": {"WAITING_APPROVAL", "DONE", "ABORTED"},
                   "WAITING_APPROVAL": {"RUNNING", "ABORTED"}, "DONE": set(), "ABORTED": set()}
        with self.store.transaction() as db:
            for source in allowed:
                for target in (*allowed, "UNKNOWN"):
                    with self.subTest(source=source, target=target):
                        tid = tasks.create(db, "local", "codex", source + target)
                        if source != "IDLE":
                            tasks.transition(db, tid, "RUNNING")
                        if source not in ("IDLE", "RUNNING"):
                            tasks.transition(db, tid, source)
                        if target in allowed[source]:
                            tasks.transition(db, tid, target)
                        else:
                            with self.assertLogs("hyperade_state_store.tasks", "WARNING"), \
                                    self.assertRaises(InvalidTransitionError):
                                tasks.transition(db, tid, target)
                            self.assertEqual(db.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0],
                                             source)
                        if source in ("DONE", "ABORTED") and target == "RUNNING":
                            tasks.transition(db, tid, target, new_turn=True)
                            row = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
                            self.assertEqual((row["turn_count"], row["finished_at"], row["duration_ms"]), (2, None, None))

    def test_approval_and_duplicate_events_do_not_restart_turns(self):
        with self.store.transaction() as db:
            events.append(db, event("turn.started", turn_id="one"))
            events.append(db, event("turn.approval_required", request_id="p"))
            events.append(db, event("turn.started", turn_id="one"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")
            events.append(db, event("turn.approval_required", request_id="q"))
            tasks.answer(db, KEY, "p", "accept")
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")
            tasks.answer(db, KEY, "q", "accept")
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "RUNNING")
            events.append(db, event("turn.completed", turn_id="one"))
            events.append(db, event("turn.started", turn_id="two"))
            tasks.start(db, KEY, {"turn_id": "one"}, explicit=True)
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["turn_count"]), ("DONE", 1))
            self.assertGreaterEqual(row["duration_ms"], 0)
            tasks.start(db, KEY, {"turn_id": "two"}, explicit=True)
            events.append(db, event("turn.failed", turn_id="one"))
            events.append(db, event("turn.failed", turn_id="two", message="fixture error"))
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["turn_count"], row["last_error"]), ("ABORTED", 2, "fixture error"))

    def test_one_rejection_preserves_other_approvals_and_invalidates_stale_reconciliation(self):
        with self.store.transaction() as db:
            events.append(db, event("turn.approval_required", request_id="first"))
            before_add, = tasks.pending(db)
            events.append(db, event("turn.approval_required", request_id="second"))
            tasks.reconcile(db, before_add, {"running": False})
            before_answer, = tasks.pending(db)
            tasks.answer(db, KEY, "first", "decline")
            tasks.reconcile(db, before_answer, {"pending_approvals": [{"request_id": "first"}]})
            row, = tasks.list_tasks(db)
            self.assertEqual(row["state"], "WAITING_APPROVAL")
            tasks.answer(db, KEY, "second", "accept")
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "RUNNING")

    def test_confirmed_answers_survive_restart_and_do_not_hide_new_prompts(self):
        with self.store.transaction() as db:
            events.append(db, event("turn.started", turn_id="a"))
            tasks.answer(db, KEY, "p", "accept")
        self.restart()
        with self.store.transaction() as db:
            events.append(db, event("turn.approval_required", turnId="a", request_id="p"))
            current, = tasks.pending(db)
            tasks.reconcile(db, current, {"running": True, "pending_approvals": [{"request_id": "p"}]})
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "RUNNING")
            events.append(db, event("turn.approval_required", turnId="a", request_id="q"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")

    def test_remote_resolution_only_clears_the_matching_approval(self):
        with self.store.transaction() as db:
            for rid in ("one", "two"):
                events.append(db, event("turn.approval_required", request_id=rid))
            events.append(db, event("thread.updated", resolved_approval_id="one"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")
            events.append(db, event("turn.approval_required", request_id="one"))
            events.append(db, event("thread.updated", resolved_approval_id="two"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "RUNNING")
            events.append(db, event("turn.completed"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "DONE")

    def test_decline_leaves_turn_outcome_to_the_node(self):
        with self.store.transaction() as db:
            for kind, outcome in (("completed", "DONE"), ("failed", "ABORTED"), ("stopped", "ABORTED")):
                with self.subTest(kind=kind):
                    tasks.start(db, KEY, {"turn_id": kind}, explicit=True)
                    events.append(db, event("turn.approval_required", turn_id=kind, request_id="p"))
                    self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")
                    tasks.answer(db, KEY, "p", "decline")
                    self.assertEqual(tasks.list_tasks(db)[0]["state"], "RUNNING")
                    events.append(db, event("turn." + kind, turn_id=kind))
                    self.assertEqual(tasks.list_tasks(db)[0]["state"], outcome)

    def test_new_turn_id_wins_over_expired_request_and_native_old_approvals(self):
        with self.store.transaction() as db:
            first = dict(request_id="same", turn_id="old", turn_seq=1)
            tasks.start(db, KEY, first, explicit=True)
            events.append(db, event("turn.completed", turn_id="old"))
        self.restart()
        with self.store.transaction() as db:
            second = dict(first, turn_id="new")
            for receipt in (second, second, first):
                tasks.start(db, KEY, receipt, explicit=True)
            events.append(db, event("turn.approval_required", turnId="old", request_id="p"))
            row, = tasks.list_tasks(db)
            self.assertEqual((row["turn_count"], row["state"]), (2, "RUNNING"))
            events.append(db, event("turn.approval_required", turnId="new", request_id="q"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")

    def test_cached_receipts_do_not_reopen_earlier_turns(self):
        with self.store.transaction() as db:
            for seq in (1, 2):
                tasks.start(db, KEY, {"turn_seq": seq}, explicit=True)
                events.append(db, event("turn.completed", turn_id=str(seq)))
        self.restart()
        with self.store.transaction() as db:
            tasks.start(db, KEY, {"turn_seq": 1}, explicit=True)
            tasks.start(db, KEY, {"turn_id": "1"}, explicit=True)
            row, = tasks.list_tasks(db)
            self.assertEqual((row["turn_count"], row["state"]), (2, "DONE"))

    def test_count_and_age_pruning_and_empty_log_cursor(self):
        with self.store.transaction() as db:
            for _ in range(60_000):
                events.append(db, {"type": "turn.delta"}, now=100)
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 50_000)
            self.assertEqual(events.floor(db), 10_000)
            events.append(db, {"type": "turn.delta"}, now=101)
            events.prune(db, 100 + 7 * 86400)
            self.assertEqual([r[0] for r in events.replay(db, 0)], [60_001])
            events.prune(db, 101 + 7 * 86400)
            self.assertEqual(events.floor(db), 60_001)
        self.restart()
        with self.store.transaction() as db:
            self.assertEqual(events.cursor(db), 60_001)
            self.assertEqual(events.append(db, {"type": "next"}), 60_002)

    def test_restart_replay_and_upstream_dedup(self):
        first = dict(event("turn.started"), seq=7, ts="2026-01-01T00:00:00Z")
        with self.store.transaction() as db:
            cursor = events.append(db, first)
            events.append(db, event("turn.delta", delta="hello"))
            events.append(db, event("turn.completed"), local_only=True)
        self.restart()
        with self.store.transaction() as db:
            self.assertIsNone(events.append(db, first))
            rows = events.replay(db, cursor)
            self.assertEqual([r["seq"] for r in rows], [2, 3])
            self.assertEqual(json.loads(rows[0]["payload_json"]), event("turn.delta", delta="hello"))
            self.assertTrue(rows[1]["local_only"])

    def test_transactional_outbox_rollback_and_retry(self):
        box = events.Outbox(self.store, "notify")
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.store.transaction() as db:
            events.append(db, event("turn.approval_required"), outbox=box)
            raise RuntimeError("rollback")
        with self.store.transaction() as db:
            self.assertEqual(events.cursor(db), 0)
            self.assertEqual(tasks.list_tasks(db), [])
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
            events.append(db, event("turn.approval_required"), outbox=box)
        self.restart()
        box = events.Outbox(self.store, "notify")
        row_id, payload = box.next()
        self.assertEqual(payload["seq"], 1)
        box.finish(row_id, False)
        self.assertIsNone(box.next())
        with self.store.transaction() as db:
            self.assertEqual(tuple(db.execute("SELECT attempts, status FROM outbox").fetchone()), (1, "pending"))
            db.execute("UPDATE outbox SET next_retry_at=0")
        self.assertEqual(box.next()[0], row_id)
        box.finish(row_id, True)
        self.assertIsNone(box.next())

    def test_outbox_keeps_only_recent_compact_delivery_rows(self):
        box = events.Outbox(self.store, "notify", channels=2, max_queue=4)
        with self.store.transaction() as db:
            events.Outbox(self.store, "other").put(db, event("node.online"))
            for index in range(5):
                payload = dict(turn_id=str(index), text="x" * 64000, tool_call={"args": "private"})
                events.append(db, event("turn.completed", **payload), outbox=box)
            rows = db.execute("SELECT payload_json FROM outbox WHERE kind='notify' ORDER BY id").fetchall()
            items = [json.loads(row[0]) for row in rows]
            self.assertEqual([(i["seq"], i["_channel"]) for i in items], [(4, 0), (4, 1), (5, 0), (5, 1)])
            self.assertTrue(all(len(row[0]) < 2048 and "private" not in row[0] for row in rows))
            self.assertEqual(json.loads(events.replay(db, 4)[0]["payload_json"])["payload"], payload)
            self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE kind='other'").fetchone()[0], 1)

    def test_restart_reconciliation_never_resumes_a_wait(self):
        with self.store.transaction() as db:
            for key in ("finished", "gone", "pending", "waiting", "expired", "changed"):
                task = tasks.start(db, ("local", "codex", key), {})
                if key in ("waiting", "expired"):
                    tasks.transition(db, task, "WAITING_APPROVAL")
        self.restart()
        with self.store.transaction() as db:
            pending = {row["thread_id"]: row for row in tasks.pending(db)}
            tasks.reconcile(db, pending["finished"], {"running": False, "pending_approvals": []})
            tasks.reconcile(db, pending["gone"], None)
            tasks.reconcile(db, pending["pending"], {"running": True, "pending_approvals": [{"request_id": "a"}]})
            tasks.reconcile(db, pending["waiting"], {"running": True, "pending_approvals": []})
            tasks.reconcile(db, pending["expired"], {"running": False})
            tasks.transition(db, pending["changed"]["id"], "WAITING_APPROVAL")
            tasks.reconcile(db, pending["changed"], {"running": False})
            self.assertEqual({r["thread_id"]: r["state"] for r in tasks.list_tasks(db)},
                             dict(finished="DONE", gone="ABORTED", pending="WAITING_APPROVAL",
                                  waiting="WAITING_APPROVAL", expired="ABORTED", changed="WAITING_APPROVAL"))

    def test_clip_retention_and_restart(self):
        now = time()
        with self.store.transaction() as db:
            for i in range(11):
                add_clip(db, dict(id=str(i), text="clip", created_at=now+i, expires_at=now+i+86400))
        self.restart()
        with self.store.transaction() as db:
            clips = list_clips(db, now + 20)
            self.assertEqual([r["id"] for r in clips], [str(i) for i in range(10, 0, -1)])
            self.assertNotIn("target_node", clips[0])
            self.assertTrue(delete_clip(db, "10", now + 20))
            self.assertFalse(delete_clip(db, "10", now + 20))
            self.assertEqual(list_clips(db, now + 86410), [])

    def test_node_generation_isolation_and_revoke_node(self):
        with self.store.transaction() as db:
            k1 = ("box", "codex", "t1")
            k2 = ("box", "codex", "t2")
            t1 = tasks.start(db, k1, {"turn_id": "a1"}, node_generation="genA")
            t2 = tasks.start(db, k2, {"turn_id": "a2"}, node_generation="genA")
            tasks.transition(db, t2, "WAITING_APPROVAL")
            self.assertEqual(len(tasks.pending(db, "box", node_generation="genA")), 2)
            self.assertEqual(tasks.pending(db, "box", node_generation="genB"), [])
            snap = tasks.pending(db, "box", node_generation="genA")[0]
            tasks.revoke_node(db, "box", "genA")
            self.assertEqual(tasks.pending(db, "box"), [])
            self.assertEqual(tasks.list_tasks(db, node_id="box"), [])
            revoked = tasks.list_tasks(db, node_id="box", include_revoked=True)
            self.assertEqual({r["state"] for r in revoked}, {"ABORTED"})
            self.assertEqual({r["last_error"] for r in revoked}, {"node_removed"})
            self.assertEqual({r["revoked"] for r in revoked}, {1})
            # Reusing the same node_id and thread_id under a fresh generation succeeds cleanly.
            b1 = tasks.start(db, k1, {"turn_id": "b1"}, node_generation="genB")
            self.assertIsNotNone(b1)
            self.assertNotEqual(b1, t1)
            # Stale genA reconcile/observe/start cannot affect genB.
            tasks.reconcile(db, snap, {"running": False})
            tasks.observe(db, dict(node_id="box", adapter_id="codex", thread_id="t1",
                                   type="turn.failed", payload={"turn_id": "b1"}), node_generation="genA")
            self.assertIsNone(tasks.start(db, k1, {"turn_id": "a3"}, explicit=True, node_generation="genA"))
            row, = tasks.list_tasks(db, node_id="box")
            self.assertEqual((row["state"], row["node_generation"]), ("RUNNING", "genB"))

    def test_inferred_reconcile_done_superseded_by_late_turn_failed(self):
        with self.store.transaction() as db:
            tasks.start(db, KEY, {"turn_id": "t1"}, explicit=True)
            snap, = tasks.pending(db)
            tasks.reconcile(db, snap, {"running": False})
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["terminal_inferred"]), ("DONE", 1))
            # Unrelated turn_id is ignored.
            events.append(db, event("turn.failed", turn_id="t0", message="wrong turn"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "DONE")
            # Matching turn_id supersedes inferred DONE -> ABORTED (confirmed).
            events.append(db, event("turn.failed", turn_id="t1", message="acp failed"))
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["terminal_inferred"], row["last_error"], row["turn_count"]),
                             ("ABORTED", 0, "acp failed", 1))
            # Confirmed ABORTED cannot flip back to DONE.
            events.append(db, event("turn.completed", turn_id="t1"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "ABORTED")
            # Confirmed DONE via authoritative status+turn_id is immutable.
            tasks.start(db, KEY, {"turn_id": "t2"}, explicit=True)
            snap2, = tasks.pending(db)
            tasks.reconcile(db, snap2, {"running": False, "status": "completed", "turn_id": "t2"})
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["terminal_inferred"]), ("DONE", 0))
            events.append(db, event("turn.failed", turn_id="t2", message="too late"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "DONE")

    def test_out_of_order_start_receipt_does_not_roll_back_newer_turn_seq(self):
        with self.store.transaction() as db:
            tasks.start(db, KEY, {"turn_id": "b", "turn_seq": 3, "node_instance_id": "inst1"}, explicit=True)
            events.append(db, event("turn.approval_required", turn_id="b", request_id="req1"))
            self.assertEqual(tasks.list_tasks(db)[0]["state"], "WAITING_APPROVAL")
            # Late receipt for turn A (turn_seq=2) on the same instance is ignored.
            self.assertIsNone(tasks.start(db, KEY, {"turn_id": "a", "turn_seq": 2, "node_instance_id": "inst1"},
                                          explicit=True))
            # Same turn_seq with different turn_id is also ignored.
            self.assertIsNone(tasks.start(db, KEY, {"turn_id": "c", "turn_seq": 3, "node_instance_id": "inst1"},
                                          explicit=True))
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["turn_count"], row["turn_seq"]), ("WAITING_APPROVAL", 1, 3))
            # Restarted instance resets turn_seq to 1 and is accepted when it matches live_instance.
            self.assertIsNotNone(tasks.start(db, KEY, {"turn_id": "d", "turn_seq": 1, "node_instance_id": "inst2"},
                                             explicit=True, live_instance="inst2"))
            # Dead inst1 receipt is rejected when live_instance is inst2.
            self.assertIsNone(tasks.start(db, KEY, {"turn_id": "e", "turn_seq": 9, "node_instance_id": "inst1"},
                                          explicit=True, live_instance="inst2"))
            row, = tasks.list_tasks(db)
            self.assertEqual((row["state"], row["turn_count"], row["node_instance_id"], row["turn_seq"]),
                             ("RUNNING", 2, "inst2", 1))

    def test_revb_revoked_generation_events_reconcile_and_receipt_partition(self):
        k = ("box", "codex", "t1")
        with self.store.transaction() as db:
            # #1: revoked generation cannot recreate a task even after a newer generation clears the row.
            tasks.start(db, k, {"turn_id": "a1"}, explicit=True, node_generation="genA")
            events.append(db, dict(node_id="box", adapter_id="codex", thread_id="t1",
                                   type="turn.failed", payload={"turn_id": "b1"}), node_generation="genA")
            tasks.revoke_node(db, "box", "genA")
            self.assertIsNone(tasks.start(db, k, {"turn_id": "a2"}, explicit=True, node_generation="genA"))
            with self.assertRaises(tasks.InvalidTransitionError):
                tasks.create(db, *k, node_generation="genA")
            # #3: starting genB does not replay genA's turn.failed event, even before purge_node.
            self.assertIsNotNone(tasks.start(db, k, {"turn_id": "b1"}, explicit=True, since=0, node_generation="genB"))
            self.assertEqual(tasks.list_tasks(db, node_id="box")[0]["state"], "RUNNING")
            # #3: purge_node deletes all events for box.
            events.purge_node(db, "box")
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE node_id='box'").fetchone()[0], 0)
            # #7: reconcile returns early on mismatched turn_id before metadata/approvals/terminal.
            snap, = tasks.pending(db, "box", node_generation="genB")
            tasks.reconcile(db, snap, {"turn_id": "other", "running": False, "title": "stolen",
                                       "pending_approvals": [{"request_id": "ap1"}]})
            row, = tasks.list_tasks(db, node_id="box")
            self.assertEqual((row["state"], row["title"]), ("RUNNING", None))
            # #7: missing/empty node_generation never matches or supersedes a non-empty generation task.
            tasks.reconcile(db, snap, {"running": False})
            self.assertEqual(tasks.list_tasks(db, node_id="box")[0]["terminal_inferred"], 1)
            events.append(db, dict(node_id="box", adapter_id="codex", thread_id="t1",
                                   type="turn.failed", payload={"turn_id": "b1"}))
            events.append(db, dict(node_id="box", adapter_id="codex", thread_id="t1",
                                   type="turn.failed", payload={"turn_id": "b1"}), node_generation="")
            self.assertEqual(tasks.list_tasks(db, node_id="box")[0]["state"], "DONE")
            events.append(db, dict(node_id="box", adapter_id="codex", thread_id="t1",
                                   type="turn.failed", payload={"turn_id": "b1"}), node_generation="genB")
            self.assertEqual(tasks.list_tasks(db, node_id="box")[0]["state"], "ABORTED")
            # 3-hop revocation: after genB is revoked too, genA is still blocked via revoked_generations.
            tasks.revoke_node(db, "box", "genB")
            self.assertIsNone(tasks.start(db, k, {"turn_id": "a3"}, explicit=True, node_generation="genA"))

            # #8: receipt ledger is partitioned by node_instance_id for turn_seq=1 without turn_id.
            kr = ("local", "codex", "restart")
            self.assertIsNotNone(tasks.start(db, kr, {"turn_seq": 1, "node_instance_id": "i1"}, explicit=True))
            self.assertIsNone(tasks.start(db, kr, {"turn_seq": 1, "node_instance_id": "i1"}, explicit=True))
            self.assertIsNotNone(tasks.start(db, kr, {"turn_seq": 1, "node_instance_id": "i2"},
                                             explicit=True, live_instance="i2"))
            self.assertIsNone(tasks.start(db, kr, {"turn_seq": 1, "node_instance_id": "i2"},
                                          explicit=True, live_instance="i2"))

            # Rev-B R1 #2: purge_node leaves in-place _purged tombstones preserving contiguous seqs.
            s1 = events.append(db, dict(node_id="keep", adapter_id="codex", thread_id="t", type="turn.delta", payload={"delta": "a"}))
            s2 = events.append(db, dict(node_id="gone", adapter_id="codex", thread_id="t", type="turn.delta", payload={"delta": "secret"}, seq=7, ts="2026-12-01T00:00:00Z"))
            s3 = events.append(db, dict(node_id="keep", adapter_id="codex", thread_id="t", type="turn.delta", payload={"delta": "b"}))
            events.purge_node(db, "gone")
            rows = events.replay(db, s1 - 1)
            self.assertEqual([(r["seq"], r["type"]) for r in rows], [(s1, "turn.delta"), (s2, events.PURGED_TYPE), (s3, "turn.delta")])
            mid = db.execute("SELECT node_id, node_generation, adapter_id, thread_id, payload_json, origin FROM events WHERE seq=?", (s2,)).fetchone()
            self.assertEqual(tuple(mid), ("", "", "", "", "{}", None))

            # Rev-B R1 #11: turn_id dedup, echo, and observe binding are partitioned by node_instance_id.
            kt = ("local", "codex", "reuse-tid")
            self.assertIsNotNone(tasks.start(db, kt, {"turn_id": "same", "turn_seq": 1, "node_instance_id": "i1"}, explicit=True))
            self.assertIsNone(tasks.start(db, kt, {"turn_id": "same", "turn_seq": 1, "node_instance_id": "i1"}, explicit=True))
            self.assertIsNotNone(tasks.start(db, kt, {"turn_id": "same", "turn_seq": 1, "node_instance_id": "i2"},
                                             explicit=True, live_instance="i2"))
            self.assertEqual(db.execute("SELECT turn_count FROM tasks WHERE thread_id='reuse-tid'").fetchone()[0], 2)
            # Duplicate on i2 is still rejected.
            self.assertIsNone(tasks.start(db, kt, {"turn_id": "same", "turn_seq": 1, "node_instance_id": "i2"},
                                          explicit=True, live_instance="i2"))
            # New i3 unnamed turn: late unattributed i1/i2 turn_id="same" (started or failed) must NOT bind/abort i3;
            # mismatched explicit node_instance_id is ignored; matching explicit node_instance_id="i3" binds cleanly.
            self.assertIsNotNone(tasks.start(db, kt, {"turn_seq": 1, "node_instance_id": "i3"},
                                             explicit=True, since=10, live_instance="i3"))
            tasks.observe(db, dict(node_id="local", adapter_id="codex", thread_id="reuse-tid",
                                   type="turn.failed", payload={"turn_id": "same", "message": "late i1"}), seq=11)
            tasks.observe(db, dict(node_id="local", adapter_id="codex", thread_id="reuse-tid",
                                   type="turn.started", payload={"turn_id": "same"}), seq=12)
            tasks.observe(db, dict(node_id="local", adapter_id="codex", thread_id="reuse-tid",
                                   type="turn.failed", payload={"turn_id": "fresh", "node_instance_id": "i1"}), seq=13)
            tasks.observe(db, dict(node_id="local", adapter_id="codex", thread_id="reuse-tid",
                                   type="turn.failed", payload={"turn_id": "older-seq"}), seq=10)
            row_i3 = db.execute("SELECT state, turn_id FROM tasks JOIN task_runs ON id=task_id WHERE thread_id='reuse-tid'").fetchone()
            self.assertEqual(tuple(row_i3), ("RUNNING", None))
            tasks.observe(db, dict(node_id="local", adapter_id="codex", thread_id="reuse-tid",
                                   type="turn.started", payload={"turn_id": "same", "node_instance_id": "i3"}), seq=14)
            self.assertEqual(db.execute("SELECT turn_id FROM task_runs JOIN tasks ON id=task_id WHERE thread_id='reuse-tid'").fetchone()[0], "same")

            # S1: reopening a v8 DB backfills revoked_generations from revoked tasks with non-empty node_generation.
            db.execute("DELETE FROM revoked_generations")
        self.store.close()
        self.store = StateStore(self.root)
        with self.store.transaction() as db:
            backfilled = {tuple(r) for r in db.execute("SELECT node_id, node_generation FROM revoked_generations")}
            self.assertIn(("box", "genB"), backfilled)
