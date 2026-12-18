"""Fixed-time digest projections and scoped, transaction-bound artifact quotas."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import StateStore, db as store_db, events, inbox, made, summary, tasks

NOW = 1_700_000_000.0
FILE = (1, "a" * 64)


class SummaryAndMadeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.binding = made.Binding("1", "local", "codex", str(self.root))

    def store(self):
        store = StateStore(self.root)
        self.addCleanup(store.close)
        return store

    @patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:10])
    def test_empty_v10_scopes_no_task_foreign_key_and_restart(self):
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            self.assertEqual(summary.digest(db, now=NOW),
                             dict(progress=[], stuck=[], waiting=[], generated_at=NOW))
            self.assertEqual(db.execute("PRAGMA foreign_key_list(task_artifacts)").fetchall(), [])
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 10)
            room = made.Binding("1", "local", "codex", str(self.root), scope="room_task")
            item, = made.register(db, room, {"report.txt": FILE})
            self.assertEqual(made.list_items(db, self.binding), [])
            self.assertNotIn("workspace_root_real", item)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE task_artifacts SET scope='invalid'")
        for _ in range(2):
            with closing(StateStore(self.root)) as store, store.transaction() as db:
                self.assertEqual(made.list_items(db, room), [item])
                self.assertEqual(db.execute("SELECT count(*) FROM schema_version").fetchone()[0], 10)

    @patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:10])
    def test_v9_upgrade_preserves_inbox_and_tasks(self):
        with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:9]):
            with closing(StateStore(self.root)) as store, store.transaction() as db:
                task_id = tasks.create(db, "local", "codex", "thread")
                inbox.upsert_pending(db, source="adapter", kind="question", node_id="local",
                                     adapter_id="codex", thread_id="thread", request_id="q")
                self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 9)
        with self.store().transaction() as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 10)
            self.assertEqual(summary.digest(db)["waiting"][0]["id"], task_id)
            self.assertEqual(made.list_items(db, self.binding), [])

    def test_digest_thresholds_generation_and_decision_priority(self):
        with self.store().transaction() as db:
            db.executemany("""INSERT INTO tasks(node_id, adapter_id, thread_id, state, created_at,
                                               updated_at, revoked, node_generation)
                              VALUES ('local','codex',?,?,?, ?,?, 'live')""", [
                (thread, state, NOW - 5000, NOW - age, thread == "revoked")
                for thread, state, age in (
                    ("boundary", "RUNNING", 120), ("quiet", "RUNNING", 121),
                    ("delta", "RUNNING", 300), ("abort", "ABORTED", 3600),
                    ("old-abort", "ABORTED", 3601), ("done", "DONE", 20),
                    ("old-done", "DONE", 3601), ("approval", "WAITING_APPROVAL", 600),
                    ("question", "RUNNING", 301), ("idle", "IDLE", 1), ("revoked", "RUNNING", 0),
                )
            ])
            for thread, generation in (("delta", "live"), ("quiet", "previous")):
                events.append(db, dict(type="turn.delta", thread_id=thread, node_id="local",
                                       adapter_id="codex", payload={"delta": "not projected"}),
                              now=NOW - 1, node_generation=generation)
            for node, thread, req in (("local", "question", "a"), ("local", "question", "b"),
                                      ("peer", "quiet", "c")):
                inbox.upsert_pending(db, source="adapter", kind="question", node_id=node,
                                     adapter_id="codex", thread_id=thread, request_id=req)
            result = summary.digest(db, now=NOW)
            self.assertEqual([r["thread_id"] for r in result["progress"]], ["done", "boundary", "delta"])
            self.assertEqual([r["thread_id"] for r in result["stuck"]], ["quiet", "abort"])
            self.assertEqual([r["thread_id"] for r in result["waiting"]], ["question", "approval"])
            self.assertEqual(result["progress"][0]["title"], "N/A")
            self.assertNotIn("not projected", str(result))

    def test_digest_1000_tasks_no_io_or_mutation(self):
        with self.store().transaction() as db:
            db.executemany("""INSERT INTO tasks(node_id, adapter_id, thread_id, state, created_at, updated_at)
                              VALUES ('local', 'codex', ?, 'RUNNING', ?, ?)""",
                           ((str(i), NOW - 5000, NOW - 1000 - i) for i in range(1000)))
            db.executemany("""INSERT INTO events(ts,node_id,adapter_id,thread_id,type,payload_json)
                              VALUES (?, 'local', 'codex', ?, 'turn.delta', '{}')""",
                           ((NOW - 1, str(i)) for i in range(0, 1000, 2)))
            # Fill the final section at the end so the projection visits all 1,000 rows.
            db.executemany("""INSERT INTO decision_items(id,source,kind,node_id,adapter_id,thread_id,
                                                         request_id,created_at)
                              VALUES (?, 'adapter','question','local','codex',?,'q',?)""",
                           ((str(i), str(i), NOW) for i in range(990, 1000)))
            before = db.total_changes
            with (patch("socket.socket", side_effect=AssertionError) as socket,
                  patch("subprocess.Popen", side_effect=AssertionError) as process):
                start = perf_counter()
                result = summary.digest(db, now=NOW)
                elapsed = perf_counter() - start
            print(f"Digest: 1000 tasks in {elapsed * 1000:.2f} ms; no network or subprocess calls")
            socket.assert_not_called()
            process.assert_not_called()
            self.assertEqual(db.total_changes, before)
            for section, expected in (("progress", range(0, 20, 2)), ("stuck", range(1, 20, 2)),
                                      ("waiting", range(990, 1000))):
                self.assertEqual([row["thread_id"] for row in result[section]], list(map(str, expected)))

    def test_concurrent_thirteenth_file_and_idempotent_update(self):
        first, second = self.store(), self.store()
        with first.transaction() as db:
            initial = made.register(db, self.binding, {str(i): FILE for i in range(11)})
        gate = Barrier(2)

        def add(store, path):
            gate.wait(timeout=5)
            try:
                with store.transaction() as db:
                    made.register(db, self.binding, {path: FILE})
                return "added"
            except made.ArtifactLimitReached:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(add, (first, second), ("a", "b")))
        self.assertCountEqual(results, ["added", "rejected"])
        with first.transaction() as db:
            self.assertEqual(len(made.list_items(db, self.binding)), 12)
            with self.assertRaises(made.ArtifactLimitReached):
                made.register(db, self.binding, {"0": (2, "b" * 64), "extra": FILE})
            self.assertIn(initial[0], made.list_items(db, self.binding))
            updated, = made.register(db, self.binding, {"0": (2, "b" * 64)})
            self.assertEqual(updated, dict(initial[0], size_bytes=2, sha256="b" * 64))
            self.assertEqual(len(made.list_items(db, self.binding)), 12)

    def test_reused_task_id_does_not_inherit_files(self):
        with self.store().transaction() as db:
            task_id = tasks.create(db, "local", "codex", "thread")
            made.register(db, self.binding, {"old": FILE})
            room = made.Binding(str(task_id), "local", "codex", str(self.root), scope="room_task")
            made.register(db, room, {"old": FILE})
            tasks.revoke_node(db, "local")
            self.assertIsNone(made.task(db, str(task_id)))
            tasks.create(db, "local", "codex", "thread", node_generation="new")
            self.assertEqual(made.list_items(db, self.binding), [])
            self.assertEqual(len(made.list_items(db, room)), 1)
