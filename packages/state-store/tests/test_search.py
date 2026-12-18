import sqlite3
from pathlib import Path
import sys
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import search
from hyperade_state_store.db import _MIGRATIONS, _migrate


class WithoutFts(sqlite3.Connection):
    def execute(self, sql, *args):
        if sql == "PRAGMA module_list":
            return []
        return super().execute(sql, *args)


class SearchTests(unittest.TestCase):
    def database(self, factory=sqlite3.Connection):
        db = sqlite3.connect(":memory:", factory=factory)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        with db:
            _migrate(db)
        return db

    def test_existing_v3_store_migrates_in_place(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        with db:
            db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
            for version, statements in enumerate(_MIGRATIONS[:3], 1):
                for sql in statements:
                    db.execute(sql)
                db.execute("INSERT INTO schema_version VALUES (?)", (version,))
            db.execute("INSERT INTO clips(id, created_at, expires_at, text) VALUES ('x', 1, 2, 'keep')")
        with db:
            _migrate(db)
            self.assertEqual(db.execute("SELECT text FROM clips").fetchone()[0], "keep")
            search.index_thread(db, "desk", "codex", dict(id="t", title="Migrated"))
        with db:
            _migrate(db)
            self.assertEqual(search.query(db, "migrated")[0]["thread_id"], "t")

    def test_index_fields_refresh_and_filters(self):
        db = self.database()
        detail = {"id": "t", "title": "Roadmap", "workspace_id": "ws", "messages": [
            {"role": "user", "text": "Find the lighthouse"},
            {"role": "assistant", "text": "Found it", "blocks": [
                {"kind": "tool_call", "summary": "Surveyed coastline", "output": "hiddenoutput"},
                {"kind": "thinking", "text": "hiddenplan"}]},
            {"role": "system", "text": "hiddenprompt"},
        ]}
        search.index_thread(db, "desk", "codex", detail)
        search.index_workspaces(db, "desk", "codex", [{"id": "ws", "name": "Northwind"}])
        search.index_list(db, "desk", "codex", [{"id": "t", "title": "Milestones"}])
        for word in ("Milestones", "lighthouse", "Found", "coastline", "Northwind"):
            hit, = search.query(db, word)
            self.assertIn(word, hit["snippet"])
            self.assertEqual(hit["title"], "Milestones")
        for word in ("Roadmap", "hiddenoutput", "hiddenprompt", "hiddenplan"):
            self.assertFalse(search.query(db, word))
        for node, adapter in (("desk", "other"), ("laptop", "codex")):
            search.index_thread(db, node, adapter, detail)
        self.assertEqual(len(search.query(db, "coastline", node_id="desk")), 2)
        self.assertEqual(len(search.query(db, "coastline", adapter_id="codex")), 2)
        search.index_thread(db, "desk", "codex", dict(detail, messages=[]))
        self.assertFalse(search.query(db, "coastline", node_id="desk", adapter_id="codex"))
        self.assertEqual(len(search.query(db, "coastline")), 2)

    def test_deltas_blocks_upserts_and_snapshot_watermark(self):
        db = self.database()

        def emit(seq, kind, **payload):
            search.index_event(db, dict(node_id="desk", adapter_id="codex", thread_id="t",
                                        type="turn." + kind, payload=dict(turn_id="r", **payload)), seq)

        emit(1, "started", prompt="Inspect the harbor")
        emit(2, "delta", delta="light")
        emit(3, "delta", text="house")
        self.assertEqual(len(search.query(db, "lighthouse")), 1)
        emit(4, "block", block={"kind": "text", "text": "lighthouse"})
        emit(5, "delta", text="lighthouse")
        emit(6, "block", block={"kind": "tool_call", "call_id": "a", "summary": "starting"})
        emit(7, "block", block={"kind": "tool_call", "call_id": "a", "summary": "finished"})
        self.assertEqual(len(search.query(db, "lighthouse")), 1)
        self.assertFalse(search.query(db, "starting"))
        self.assertTrue(search.query(db, "harbor"))
        emit(8, "completed", text="beacon")
        detail = dict(id="t", messages=[dict(role="assistant", text="beacon")])
        search.index_thread(db, "desk", "codex", dict(detail, messages=[]), 5)
        self.assertFalse(search.query(db, "lighthouse"))
        self.assertTrue(search.query(db, "finished"))
        self.assertTrue(search.query(db, "beacon"))
        search.index_thread(db, "desk", "codex", detail, 8)
        self.assertFalse(search.query(db, "finished"))
        self.assertEqual(len(search.query(db, "beacon")), 1)

    def test_minimal_turns_without_native_ids_keep_separate_streams(self):
        db = self.database()
        for seq, prompt, reply in ((1, "first", "alpha"), (4, "second", "beta")):
            for offset, (kind, fields) in enumerate((("started", {"prompt": prompt}),
                                                    ("delta", {"delta": reply}), ("completed", {"text": reply}))):
                search.index_event(db, dict(node_id="local", adapter_id="codex", thread_id="t",
                                            type="turn." + kind, payload=fields), seq + offset)
                self.assertTrue(search.query(db, prompt if offset == 0 else reply))
        for term in ("first", "second", "alpha", "beta"):
            self.assertEqual(len(search.query(db, term)), 1)

    def test_literal_search_and_10000_messages_under_50ms(self):
        for factory in (sqlite3.Connection, WithoutFts):
            with self.subTest(factory=factory):
                db = self.database(factory)
                if factory is sqlite3.Connection and not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
                    self.skipTest("SQLite build has no FTS5")
                messages = [dict(role="assistant", text=f"Message {i} and some context") for i in range(10_000)]
                messages[0]["text"] = "Rareword NOT 100%_! 与远程工作区同步"
                with db:
                    search.index_thread(db, "desk", "codex", dict(id="t", messages=messages))
                sql = []
                db.set_trace_callback(sql.append)
                start = perf_counter()
                hit, = search.query(db, "rareword")
                elapsed = perf_counter() - start
                self.assertLess(elapsed, 0.050, f"10k messages: {elapsed * 1000:.2f} ms")
                self.assertIn("Rareword", hit["snippet"])
                self.assertIn(" MATCH " if factory is sqlite3.Connection else " LIKE ", "\n".join(sql))
                self.assertEqual(len(search.query(db, "message")), 30)
                self.assertEqual(len(search.query(db, "工作区")), 1)
                self.assertEqual(len(search.query(db, "NOT")), 1)
                if factory is WithoutFts:
                    self.assertEqual(len(search.query(db, "%_!")), 1)
                    self.assertFalse(search.query(db, "100_!"))
                for q in ('"foo OR * (', "NEAR/", '"""', "(foo)", "col:val", "*", "a\0b", "   "):
                    self.assertIsInstance(search.query(db, q), list)
