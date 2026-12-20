import json
import sqlite3
from contextlib import closing
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import StateStore, artifacts, events, search, tasks
from hyperade_state_store.db import _MIGRATIONS, _configure_search, _migrate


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
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            _migrate(db)
        return db

    def legacy_store(self, current, factory=sqlite3.Connection):
        db = sqlite3.connect(":memory:", factory=factory)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.create_function("strip_artifacts", 1, search.strip_artifacts)
        db.create_function("strip_event", 1, artifacts.strip_event)
        with db:
            db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
            for version, statements in enumerate(_MIGRATIONS[:current], 1):
                for sql in statements:
                    db.execute(sql)
                db.execute("INSERT INTO schema_version VALUES (?)", (version,))
        return db

    def upgrade_on_disk(self, legacy):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with closing(sqlite3.connect(Path(tmp.name) / "state.db")) as disk:
            legacy.backup(disk)
        store = StateStore(tmp.name)
        self.addCleanup(store.close)
        return store

    def test_v6_live_fts_triggers_rebuilt_after_attachment_upgrade(self):
        legacy = self.legacy_store(6)
        if not any(row[0] == "fts5" for row in legacy.execute("PRAGMA module_list")):
            self.skipTest("SQLite build has no FTS5")
        triggers = {"messages_ai", "messages_ad", "messages_au"}
        grant = "a" * 32
        with legacy:
            legacy.create_function("fts_text", 1, search.fts_text)
            _configure_search(legacy)
            self.assertEqual({r[0] for r in legacy.execute("SELECT name FROM sqlite_master WHERE type='trigger'")},
                             triggers)
            legacy.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id) VALUES ('desk','codex','t')")
            legacy.execute("INSERT INTO messages_index(thread, slot, body) VALUES (1, '0', ?)",
                           ("report [attachment]" + grant,))
            self.assertTrue(legacy.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", (grant,)).fetchone())
        with self.upgrade_on_disk(legacy).transaction() as db:
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 16)
            self.assertEqual({r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE tbl_name='messages_index' "
                                                     "AND type='trigger'")}, triggers)
            self.assertEqual(search.query(db, "report")[0]["snippet"], "report [attachment]")
            self.assertFalse(search.query(db, grant))
            db.execute("UPDATE messages_index SET body='changed'")
            self.assertFalse(search.query(db, "report"))
            self.assertEqual(search.query(db, "changed")[0]["thread_id"], "t")

    def test_v6_missing_fts_module_does_not_run_legacy_update_trigger(self):
        db = self.legacy_store(6, WithoutFts)
        with db:
            db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id) VALUES ('desk','codex','t')")
            db.execute("INSERT INTO messages_index(thread, slot, body) VALUES (1, '0', 'report [attachment]')")
            # An inaccessible FTS table must not be referenced by a migration or later writes.
            db.execute("""CREATE TRIGGER messages_au AFTER UPDATE OF body ON messages_index BEGIN
                          INSERT INTO messages_fts(rowid, body) VALUES (new.id, fts_text(new.body)); END""")
        with db:
            _migrate(db)
            self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE tbl_name='messages_index' "
                                        "AND type='trigger'").fetchall())
            db.execute("UPDATE messages_index SET body='fallback'")
            self.assertEqual(search.query(db, "fallback")[0]["thread_id"], "t")

    def test_partial_fts_objects_rebuild_on_reopen_without_rebinding_ssh(self):
        for kind, name in (("view", "search_content"), ("table", "messages_fts"),
                           ("trigger", "messages_ai"), ("trigger", "messages_ad"), ("trigger", "messages_au"),
                           ("table", "messages_fts_data"), ("table", "messages_fts_idx"),
                           ("table", "messages_fts_docsize"), ("table", "messages_fts_config")):
            with self.subTest(name=name):
                old = self.database()
                if not any(row[0] == "fts5" for row in old.execute("PRAGMA module_list")):
                    self.skipTest("SQLite build has no FTS5")
                with old:
                    self.assertTrue(search.claim_ssh(old, "box", "original", "stamp"))
                    search.index_thread(old, "box", "codex", dict(id="t", title="Harbor café"))
                    search.quarantine_nodes(old, ("box", "retired"))
                    old.execute("INSERT INTO ssh_search_retirements VALUES ('retired')")
                    old.execute(f"DROP {kind} {name}")
                with self.upgrade_on_disk(old).transaction() as db:
                    self.assertEqual(search.ssh_owner(db, "box"), ("original", "stamp"))
                    self.assertFalse(db.execute("SELECT 1 FROM ssh_search_upgrade").fetchone())
                    self.assertEqual({r[0] for r in db.execute("SELECT node_id FROM search_quarantine")},
                                     {"box", "retired"})
                    self.assertEqual(db.execute("SELECT node_id FROM ssh_search_retirements").fetchone()[0], "retired")
                    self.assertEqual(search.query(db, "cafe")[0]["snippet"], "Harbor café")
                    self.assertFalse(search.query(db, "cafe", nodes={"other": None}))
                    db.execute("UPDATE messages_index SET body='updated'")
                    self.assertFalse(search.query(db, "Harbor"))
                    self.assertTrue(search.query(db, "updated"))
                    db.execute("DELETE FROM messages_index")
                    matches = db.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'updated'")
                    self.assertIsNone(matches.fetchone())

    def test_orphaned_fts_triggers_do_not_break_a_pending_flush(self):
        db = self.database()
        if not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
            self.skipTest("SQLite build has no FTS5")
        with db:
            search.index_event(db, dict(type="turn.delta", node_id="desk", adapter_id="codex",
                                        thread_id="t", payload={"delta": "Harbor café"}), 1)
            db.execute("DROP TABLE messages_fts")
            self.assertEqual(search.query(db, "Harbor")[0]["snippet"], "Harbor café")
        with db:
            _migrate(db)
            self.assertEqual(search.query(db, "cafe")[0]["thread_id"], "t")

    def test_fts_rechecks_trigger_body_and_postings_but_keeps_healthy_index(self):
        db = self.database()
        if not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
            self.skipTest("SQLite build has no FTS5")
        with db:
            search.index_thread(db, "desk", "codex", dict(id="t", title="café"))
            db.execute("DROP TRIGGER messages_au")
            db.execute("CREATE TRIGGER messages_au AFTER UPDATE ON messages_index BEGIN SELECT 1; END")
        with db:
            _migrate(db)
            db.execute("UPDATE messages_index SET body='façade'")
            self.assertTrue(search.query(db, "facade"))
            db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('delete-all')")
        with db:
            _migrate(db)
            self.assertEqual(search.query(db, "facade")[0]["snippet"], "façade")
        sql = []
        db.set_trace_callback(sql.append)
        with db:
            _migrate(db)
        self.assertFalse(any("DROP " in stmt or "'rebuild'" in stmt for stmt in sql))

    def test_fts_failed_rebuild_detaches_triggers_then_recovers_from_authoritative_rows(self):
        class FailingRebuild(sqlite3.Connection):
            broken = False

            def execute(self, sql, *args):
                if self.broken and "'rebuild'" in sql:
                    raise sqlite3.OperationalError("unavailable")
                return super().execute(sql, *args)

        db = self.database(FailingRebuild)
        if not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
            self.skipTest("SQLite build has no FTS5")
        with db:
            search.index_thread(db, "desk", "codex", dict(id="t", title="Original"))
            db.execute("DROP TRIGGER messages_ad")
        db.broken = True
        with db, self.assertLogs(search.__name__, "WARNING"):
            _migrate(db)
            triggers = db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='messages_index'")
            self.assertIsNone(triggers.fetchone())
            db.execute("UPDATE messages_index SET body='New café'")
            self.assertEqual(search.query(db, "New")[0]["snippet"], "New café")
        db.broken = False
        with db:
            _migrate(db)
            self.assertTrue(search.query(db, "cafe"))
            self.assertFalse(search.query(db, "Original"))

    def test_early_v8_repaired_before_activity_index(self):
        legacy = self.legacy_store(7)
        with legacy:
            # 0be0341 marked v8 after only the five tasks columns.
            for sql in _MIGRATIONS[7][:5]:
                legacy.execute(sql)
            legacy.execute("INSERT INTO schema_version VALUES (8)")
            legacy.execute("INSERT INTO events(ts, type, payload_json) VALUES (1, 'heartbeat', '{}')")
            legacy.execute("""INSERT INTO tasks(node_id,adapter_id,thread_id,state,created_at,updated_at,
                              node_generation,revoked) VALUES ('desk','codex','t','DONE',1,2,'old',1)""")
        with self.upgrade_on_disk(legacy).transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT version FROM schema_version")], list(range(1, 17)))
            self.assertEqual(db.execute("SELECT node_generation FROM events").fetchone()[0], "")
            self.assertIn("node_generation", [r[2] for r in db.execute("PRAGMA index_info(events_activity)")])
            self.assertIn("node_instance_id", [r[1] for r in db.execute("PRAGMA table_info(task_receipts)")])
            self.assertEqual(dict(db.execute("SELECT * FROM revoked_generations")), {"desk": "old"})
            self.assertFalse(db.execute("SELECT * FROM node_generations").fetchall())

    def test_quarantine_is_additive_on_v15_even_without_fts(self):
        db = self.legacy_store(15, WithoutFts)
        with db:
            _migrate(db)
            search.index_workspaces(db, "old", "codex", [dict(id="w", name="Library")])
            search.index_workspaces(db, "owned", "codex", [dict(id="w", name="Other")])
            db.execute("INSERT INTO search_quarantine VALUES ('old')")
        with db:
            _migrate(db)
            search.purge_nodes(db, {"old", "owned"})
            self.assertEqual(dict(db.execute("SELECT node_id, name FROM search_workspaces")), {"old": "Library"})
            self.assertFalse(db.execute("SELECT 1 FROM node_generations").fetchone())
            self.assertEqual([r[0] for r in db.execute("SELECT version FROM schema_version")], list(range(1, 17)))

    def test_ssh_index_binding_is_not_a_node_id_or_a_registry_stamp(self):
        db = self.database(WithoutFts)
        with db:
            self.assertTrue(search.claim_ssh(db, "box", "a", "stamp-a"))
            search.index_thread(db, "box", "codex", dict(id="t", title="Original"))
            self.assertFalse(search.claim_ssh(db, "box", "b", "stamp-b"))
            search.purge_nodes(db, {"box"})
            search.purge_nodes(db, {"box"}, "b")
            self.assertTrue(search.query(db, "Original"))
            search.quarantine_nodes(db, {"box"})
        with db:
            _migrate(db)
            self.assertTrue(search.owns_ssh(db, "box", "a", "stamp-a"))
            self.assertFalse(search.owns_ssh(db, "box", "a", "different-host"))
            self.assertFalse(search.owns_ssh(db, "box", "b", "stamp-b"))
            self.assertEqual(search.recover_ssh(db, {"box": "b"}, {"box"}), set())
            tasks.revoke_node(db, "box", "a")
            self.assertFalse(search.owns_ssh(db, "box", "a", "stamp-a"))
            self.assertEqual(search.recover_ssh(db, {"box": "a"}, {"box"}), set())
            self.assertTrue(db.execute("SELECT 1 FROM search_quarantine WHERE node_id='box'").fetchone())
            search.purge_nodes(db, {"box"}, "a")
            self.assertTrue(search.query(db, "Original"))
            tasks.revoke_node(db, "empty", "a")
            self.assertFalse(search.claim_ssh(db, "empty", "a", "stamp-a"))
            self.assertTrue(search.claim_ssh(db, "empty", "b", "stamp-b"))
            self.assertFalse(search.claim_ssh(db, "empty", "c", "stamp-c"))
            self.assertFalse(search.claim_ssh(db, "empty", "b", "different-host"))
            self.assertEqual(search.ssh_owner(db, "empty"), ("b", "stamp-b"))

    def test_ssh_upgrade_only_consumes_original_eligible_indexes_once(self):
        db = self.legacy_store(15, WithoutFts)
        nodes = ("threads", "workspaces", "revoked", "isolated", "retired", "mesh", "owned", "unsigned")
        with db:
            search.index_thread(db, "threads", "codex", dict(id="t", title="Original"))
            for node in nodes[1:]:
                search.index_workspaces(db, node, "codex", [dict(id="w", name="Library")])
        with db:
            _migrate(db)
            # No complete registry on this boot. Later writes must not expand the upgrade set.
            search.index_workspaces(db, "later", "codex", [dict(id="w", name="Later")])
            tasks.revoke_node(db, "revoked", "a")
            search.quarantine_nodes(db, ("isolated", "retired"))
            db.execute("INSERT INTO ssh_search_retirements VALUES ('retired')")
            db.execute("INSERT INTO node_generations VALUES ('mesh','peer')")
            db.execute("INSERT INTO ssh_search_owners VALUES ('owned','b','original')")
        with db:
            _migrate(db)
            search.migrate_ssh_owners(db, [(node, "a", "stamp") for node in (*nodes[:-1], "later")])
            self.assertEqual(dict(db.execute("SELECT node_id,registration_id FROM ssh_search_owners")),
                             {"threads": "a", "workspaces": "a", "owned": "b"})
        with db:
            _migrate(db)
            search.migrate_ssh_owners(db, [("unsigned", "a", "stamp")])
            self.assertIsNone(search.ssh_owner(db, "unsigned"))
            self.assertFalse(db.execute("SELECT 1 FROM ssh_search_upgrade").fetchone())

    def test_new_or_empty_store_never_imports_a_file_stamp_over_data(self):
        for db in (self.database(), self.legacy_store(15, WithoutFts)):
            with db:
                _migrate(db)
                search.index_thread(db, "later", "codex", dict(id="t", title="Original"))
            with db:
                _migrate(db)
                search.migrate_ssh_owners(db, [("later", "a", "stamp")])
                self.assertIsNone(search.ssh_owner(db, "later"))

    def test_existing_v3_store_migrates_in_place(self):
        db = self.legacy_store(3)
        with db:
            db.execute("INSERT INTO clips(id, created_at, expires_at, text) VALUES ('x', 1, 2, 'keep')")
        with db:
            _migrate(db)
            self.assertEqual(db.execute("SELECT text FROM clips").fetchone()[0], "keep")
            search.index_thread(db, "desk", "codex", dict(id="t", title="Migrated"))
        with db:
            _migrate(db)
            self.assertEqual(search.query(db, "migrated")[0]["thread_id"], "t")

    def test_existing_v4_stream_continues_after_migration(self):
        db = self.legacy_store(4)
        with db:
            db.execute("""INSERT INTO search_threads(node_id, adapter_id, thread_id, active_turn)
                          VALUES ('desk','codex','t','a')""")
            db.execute("INSERT INTO messages_index(thread, slot, body, seq) VALUES (1, 'block:a', 'light', 1)")
        with db:
            _migrate(db)
            search.index_event(db, dict(node_id="desk", adapter_id="codex", thread_id="t",
                                        type="turn.delta", payload=dict(text="house")), 2)
            self.assertEqual(len(search.query(db, "lighthouse")), 1)

    def test_v5_index_rebuilt_without_capabilities_and_with_script_boundaries(self):
        db = self.legacy_store(5)
        with db:
            db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id) VALUES ('desk','codex','t')")
            db.execute("INSERT INTO messages_index(thread, slot, body) VALUES (1, '0', ?)",
                       ("使用Codex查看 /api/nodes/desk/artifacts/file/oldgrant",))
        with db:
            _migrate(db)
            self.assertFalse(search.query(db, "oldgrant"))
            self.assertEqual(search.query(db, "Codex")[0]["snippet"], "使用Codex查看 [attachment]")

    def test_partial_refresh_recognizes_v5_combined_message_without_losing_history(self):
        db = self.legacy_store(5)
        with db:
            db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id) VALUES ('desk','codex','t')")
            db.executemany("INSERT INTO messages_index(thread, slot, body) VALUES (1, ?, ?)",
                           [("0", "earlier"), ("1", "answer\nsurvey\ninspect")])
        with db:
            _migrate(db)
            message = dict(role="assistant", text="answer", blocks=[
                dict(kind="tool_call", summary=name) for name in ("survey", "inspect")])
            search.index_thread(db, "desk", "codex", dict(id="t", messages=[message], running=True, truncated=True))
            self.assertEqual(len(search.query(db, "survey")), 1)
            for count in (1, 1, 2, 2):
                search.index_thread(db, "desk", "codex", dict(id="t", messages=[message] * count, truncated=True))
                self.assertEqual(len(search.query(db, "earlier")), 1)
                for term in ("answer", "survey", "inspect"):
                    self.assertEqual(len(search.query(db, term)), count)

    def test_v7_scrubs_legacy_task_and_workspace_fields_including_v6_stores(self):
        url = "/api/nodes/desk/artifacts/file/desk_" + "b" * 32
        for version in (5, 6):
            db = self.legacy_store(version)
            with db:
                db.execute("""INSERT INTO tasks(node_id, adapter_id, thread_id, state, created_at, updated_at)
                              VALUES ('desk','codex','t','IDLE',0,0)""")
                db.execute("UPDATE tasks SET title=?, workspace_id=?, worktree_branch=?, last_error=?",
                           (url, url, url, "lost " + url))
                db.execute("""INSERT INTO search_threads(node_id, adapter_id, thread_id, workspace_id)
                              VALUES ('desk','codex','t',?)""", (url,))
                db.execute("""INSERT INTO search_workspaces(node_id, adapter_id, workspace_id, name)
                              VALUES ('desk','codex',?,'area')""", (url,))
                event = dict(type="turn.failed", payload=dict(error=url, turn_id="original"))
                db.execute("INSERT INTO events(ts, type, payload_json) VALUES (0, 'turn.failed', ?)", (json.dumps(event),))
            for _ in range(2):
                with db:
                    _migrate(db)
                    row, = tasks.list_tasks(db)
                    self.assertEqual(row["title"], "[attachment]")
                    self.assertEqual(row["last_error"], "lost [attachment]")
                    self.assertEqual((row["workspace_id"], row["worktree_branch"]), ("[attachment]",) * 2)
                    self.assertEqual(json.loads(events.replay(db, 0)[0]["payload_json"])["payload"],
                                     dict(error="[attachment]", turn_id="original"))
                    self.assertNotIn("b" * 32, "\n".join(db.iterdump()))

    def test_v7_scrubs_split_grants_and_keeps_only_open_boundaries(self):
        key = dict(node_id="desk", adapter_id="codex", thread_id="open")
        for version in (5, 6):
            db = self.legacy_store(version)
            with db:
                db.execute("""INSERT INTO search_threads(node_id, adapter_id, thread_id, active_turn)
                              VALUES ('desk','codex','open','r')""")
                # No frame contains /artifacts/. Store a rich block and its echo out of order.
                second = "facts/file/desk_" + "a" * 16
                for seq, text in ((2, second), (3, second), (1, "report /api/nodes/desk/arti")):
                    kind = "turn.block" if seq == 2 else "turn.delta"
                    data = dict(block=dict(kind="text", text=text)) if seq == 2 else dict(delta=text)
                    event = dict(key, type=kind, payload=dict(turn_id="r", **data))
                    db.execute("INSERT INTO events(seq, ts, type, payload_json) VALUES (?,0,?,?)",
                               (seq, kind, json.dumps(event)))
                    db.execute("INSERT INTO search_fragments VALUES (1,'r',?,?,?)", (kind, text, seq))
                for kind, payload in (("turn.delta", dict(turn_id="r", delta="/api/nodes/desk/artifacts/file/")),
                                      ("turn.failed", {})):
                    event = dict(key, thread_id="finished", type=kind, payload=payload)
                    db.execute("INSERT INTO events(ts, type, payload_json) VALUES (0,?,?)", (kind, json.dumps(event)))
            with db:
                _migrate(db)
                self.assertNotIn("a" * 16, "\n".join(db.iterdump()))
                boundary, = db.execute("SELECT thread_id, remaining FROM artifact_streams")
                self.assertEqual(tuple(boundary), ("open", 16))
                event = dict(key, type="turn.delta", payload=dict(turn_id="r", delta="b" * 16 + " done"))
                search.index_event(db, event, events.append(db, event))
                self.assertNotIn("b" * 16, "\n".join(db.iterdump()))
                self.assertEqual(search.query(db, "report")[0]["snippet"], "report [attachment] done")

    def test_v7_scrubs_v6_partially_masked_attachment_grant(self):
        db = self.legacy_store(6)
        key = dict(node_id="desk", adapter_id="codex", thread_id="part")
        grant = "c" * 32
        with db:
            db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id, active_turn) VALUES ('desk','codex','part','r')")
            db.execute("INSERT INTO messages_index(thread, slot, body) VALUES (1, '0', ?)", ("old [attachment]" + grant,))
            rows = [
                (1, "turn.delta", "report [attachment]"),
                (2, "turn.block", grant + " done"),
                (3, "turn.delta", grant + " done"),
                (4, "turn.delta", " keep [attachment]"),
                (5, "turn.delta", "hello"),
                (6, "turn.delta", "late [attachment]"),
                (7, "turn.block", grant + " ok"),
                (8, "turn.delta", grant + " ok"),
            ]
            for seq, kind, text in rows:
                data = dict(block=dict(kind="text", text=text)) if kind == "turn.block" else dict(delta=text)
                tid = "r" if seq <= 5 else ("" if seq in (6, 7) else "r2")
                payload = dict(turn_id=tid, **data) if tid else data
                event = dict(key, type=kind, payload=payload)
                db.execute("INSERT INTO events(seq, ts, type, payload_json) VALUES (?,0,?,?)", (seq, kind, json.dumps(event)))
                db.execute("INSERT INTO search_fragments VALUES (1,'r',?,?,?)", (kind, text, seq))
        with db:
            _migrate(db)
            self.assertNotIn(grant, "\n".join(db.iterdump()))
            self.assertIn("hello", search.query(db, "report")[0]["snippet"])
            replayed = [json.loads(r["payload_json"])["payload"] for r in events.replay(db, 0)]
            self.assertEqual(replayed[1]["block"]["text"], " done")
            self.assertEqual(replayed[2]["delta"], " done")
            self.assertEqual(replayed[4]["delta"], "hello")

    def test_tool_name_and_approval_display_fields_do_not_change_protocol_ids(self):
        db = self.database()
        url = "/api/nodes/desk/artifacts/file/desk_" + "a" * 32
        key = dict(node_id="desk", adapter_id="acp", thread_id="t")
        block = dict(kind="tool_call", call_id=url, name=url)
        approval = dict(request_id=url, turn_id=url, command="open " + url, reason=url)
        events.append(db, dict(key, type="turn.block", payload=dict(block=block)))
        events.append(db, dict(key, type="turn.approval_required", payload=approval))
        tool, prompt = [json.loads(row["payload_json"])["payload"] for row in events.replay(db, 0)]
        self.assertEqual(tool["block"], dict(block, name="[attachment]"))
        self.assertEqual(prompt, dict(approval, command="open [attachment]", reason="[attachment]"))

    def test_non_string_turn_ids_are_not_bound_to_sqlite(self):
        db = self.database()
        for field, value in (("turn_id", ["bad"]), ("turnId", {"bad": True})):
            event = dict(node_id="desk", adapter_id="codex", thread_id=field, type="turn.delta",
                         payload={field: value, "delta": "/api/"})
            events.append(db, event)
        self.assertEqual([row[0] for row in db.execute("SELECT turn_id FROM artifact_streams")], ["", ""])

    def test_terminal_without_turn_id_clears_only_its_thread(self):
        for kind in ("turn.completed", "turn.failed", "turn.stopped"):
            db = self.database()
            key = dict(node_id="desk", adapter_id="codex", thread_id="t")
            partial = dict(turn_id="prior", delta="/api/nodes/desk/artifacts/file/desk_")
            for thread in ("t", "other"):
                events.append(db, dict(key, thread_id=thread, type="turn.delta", payload=partial))
            events.append(db, dict(key, type=kind, payload=dict(turn_id="")))
            self.assertEqual([row[0] for row in db.execute("SELECT thread_id FROM artifact_streams")], ["other"])
            seq = events.append(db, dict(key, type="turn.delta", payload=dict(delta="lighthouse")))
            self.assertEqual(json.loads(events.replay(db, seq - 1)[0]["payload_json"])["payload"]["delta"], "lighthouse")

    def test_capabilities_stripped_before_snapshot_stream_and_tool_dedup(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="codex", thread_id="t")
        url = "https://unit.test/api/nodes/desk/artifacts/html/desk_"
        first, second = url + "a" * 32, url + "b" * 32
        for kind, payload in [
            ("started", dict(prompt="inspect " + first)),
            ("delta", dict(delta="reply " + first)),
            ("block", dict(block=dict(kind="tool_call", call_id="tool", summary="preview " + first))),
        ]:
            event = dict(key, type="turn." + kind, payload=dict(turn_id="run", **payload))
            search.index_event(db, event, events.append(db, event))
        self.assertNotIn("desk_" + "a" * 32, "\n".join(db.iterdump()))
        detail = dict(id="t", title="title " + second, workspace_name="area " + second, truncated=True,
                      messages=[dict(role="user", text="inspect " + second),
                                dict(role="assistant", text="reply " + second,
                                     blocks=[dict(kind="tool_call", summary="preview " + second)])])
        search.index_thread(db, "desk", "codex", detail)
        for term in ("inspect", "reply", "preview", "title", "area"):
            hit, = search.query(db, term)
            self.assertIn("[attachment]", hit["snippet"])
            self.assertNotIn("desk_", str(hit))
        self.assertFalse(search.query(db, "artifacts"))
        self.assertNotIn("desk_" + "b" * 32, "\n".join(db.iterdump()))

    def test_attachment_grant_split_across_frames(self):
        path = "/api/nodes/desk/artifacts/file/"
        for offset in (0, len("desk_")):
            db = self.database()
            grant = "desk_" + "a" * 32
            for chunk in ("report " + path + grant[:offset], grant[offset:]):
                event = dict(node_id="desk", adapter_id="codex", thread_id="t",
                             type="turn.delta", payload=dict(delta=chunk))
                search.index_event(db, event, events.append(db, event))
                search.flush(db)
            self.assertEqual(search.query(db, "report")[0]["snippet"], "report [attachment]")
            self.assertNotIn(grant, "\n".join(db.iterdump()))

    def test_every_artifact_boundary_is_safe_in_replay_mirrors_and_search(self):
        url = "/api/nodes/desk/artifacts/file/desk_" + "0a1b2c3d" * 4
        for kind in ("delta", "block"):
            db = self.database()
            for cut in range(1, len(url)):
                key = dict(node_id="desk", adapter_id="codex", thread_id=str(cut))
                replay = []
                fragments = []
                for chunk in ("report " + url[:cut], url[cut:] + " done"):
                    block = dict(kind="text", text=chunk)
                    data = dict(block=block) if kind == "block" else dict(delta=chunk, content=block)
                    event = dict(key, type="turn." + kind, payload=dict(turn_id="r", **data))
                    seq = events.append(db, event)
                    search.index_event(db, event, seq)
                    payload = json.loads(events.replay(db, seq - 1)[0]["payload_json"])["payload"]
                    text = payload.get("block", payload.get("content"))["text"]
                    if kind == "delta":
                        self.assertEqual(payload["delta"], text)
                    self.assertEqual(block["text"], chunk)  # live SSE stays untouched
                    replay.append(text)
                    fragments.extend(row[0] for row in db.execute("SELECT body FROM search_fragments"))
                    search.flush(db)
                for parts in (replay, fragments):
                    self.assertIn("".join(parts), ("report [attachment] done",
                                                  "report /api/nodes/desk/artifacts/file/[attachment] done"),
                                  (kind, cut))
                hit = search.query(db, "report")[0]
                self.assertEqual(hit["thread_id"], str(cut), (kind, cut))
                self.assertEqual(hit["snippet"], "report [attachment] done", (kind, cut))
            self.assertNotIn("0a1b", "\n".join(db.iterdump()))

    def test_artifact_state_is_scoped_to_turn_and_thread_even_one_character_at_a_time(self):
        db = self.database()
        url = "/api/nodes/desk/artifacts/img/desk_" + "f" * 32
        for i, char in enumerate(url):
            for thread, turn, text in (("a", "first", char), ("a", "second", "x"), ("b", "first", "y")):
                event = dict(node_id="desk", adapter_id="codex", thread_id=thread, type="turn.delta",
                             payload=dict(turn_id=turn, delta=text))
                search.index_event(db, event, events.append(db, event))
            if i % 3 == 0:
                search.flush(db)
        search.flush(db)
        bodies = [row[0] for row in db.execute("SELECT body FROM messages_index")]
        self.assertCountEqual(bodies, ["[attachment]", "x" * len(url), "y" * len(url)])
        self.assertFalse(db.execute("SELECT * FROM artifact_streams").fetchall())

    def test_grant_crosses_rich_echo_thread_redirect_and_optional_turn_id(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="claude-code", thread_id="temp")

        def emit(kind, **payload):
            event = dict(key, type=kind, payload=payload)
            search.index_event(db, event, events.append(db, event))
            search.flush(db)

        for chunk in ("report /api/nodes/desk/artifacts/fi", "le/desk"):
            emit("turn.block", turn_id="r", block=dict(kind="text", text=chunk))
            emit("turn.delta", turn_id="r", text=chunk)
        key["thread_id"] = "real"
        emit("thread.updated", initial_thread_id="temp")
        emit("turn.block", turn_id="r", block=dict(kind="text", text="_" + "a" * 10))
        emit("turn.delta", delta="b" * 22 + " done")
        hit, = search.query(db, "report")
        self.assertEqual((hit["thread_id"], hit["snippet"]), ("real", "report [attachment] done"))
        for token in ("a" * 10, "b" * 22):
            self.assertNotIn(token, "\n".join(db.iterdump()))

    def test_snapshot_masks_after_joining_fragments(self):
        db = self.database()
        parts = ("report /api/nodes/desk/artifacts/img/desk", "_" + "c" * 32)
        blocks = [dict(kind="text", text=p) for p in parts]
        split = [dict(role="assistant", text=p) for p in parts]
        for running, messages in ((False, [dict(role="assistant", blocks=blocks)]), (True, split)):
            search.index_thread(db, "desk", "codex", dict(id="t", running=running, messages=messages))
            hit, = search.query(db, "report")
            self.assertEqual(hit["snippet"], "report [attachment]")
            self.assertNotIn("c" * 32, "\n".join(db.iterdump()))
        search.index_thread(db, "desk", "codex", dict(id="t", messages=split))
        self.assertNotIn("c" * 32, "\n".join(db.iterdump()))

    def test_body_matching_a_protocol_id_does_not_break_task_completion(self):
        db = self.database()
        run = "run_" + "f" * 32
        key = dict(node_id="desk", adapter_id="codex", thread_id=run)
        events.append(db, dict(key, type="turn.started", payload=dict(turn_id=run)))
        body = run + " /api/nodes/desk/artifacts/file/desk_" + "b" * 32
        payload = dict(turn_id=run, request_id=run, text=body)
        seq = events.append(db, dict(key, type="turn.completed", payload=payload))
        saved = json.loads(events.replay(db, seq - 1)[0]["payload_json"])
        self.assertEqual(saved["thread_id"], run)
        self.assertEqual(saved["payload"], dict(payload, text=run + " [attachment]"))
        self.assertEqual(tasks.list_tasks(db)[0]["state"], "DONE")

    def test_newer_metadata_does_not_prevent_older_detail_from_filling_the_body(self):
        db = self.database()
        key = db, "desk", "codex"
        search.index_list(*key, [dict(id="t", title="newtitle", workspace_id="ws", workspace_name="latest")], version=4)
        search.index_workspaces(*key, [dict(id="ws", name="oldname")], version=2)
        search.index_list(*key, [dict(id="t", title="newtitle")], version=4)
        self.assertTrue(search.query(db, "latest"))
        search.index_workspaces(*key, [dict(id="ws", name="newname")], version=5)
        search.index_workspaces(*key, [dict(id="ws", name="stale")], version=2)
        search.index_list(*key, [dict(id="t", title="stale", workspace_name="stale")], version=3)
        search.index_thread(*key, dict(id="t", title="stale", messages=[dict(role="user", text="body")]), version=1)
        hit, = search.query(db, "body")
        self.assertEqual((hit["title"], hit["workspace_name"]), ("newtitle", "newname"))
        self.assertFalse(search.query(db, "stale"))

    def test_id_only_thread_list_does_not_advance_the_workspace_name_version(self):
        db = self.database()
        key = db, "desk", "codex"
        thread = dict(id="t", workspace_id="w", title="roadmap")
        for version in (1, 3):
            search.index_list(*key, [thread], version=version + 1)
            search.index_workspaces(*key, [dict(id="w", name=f"area{version}")], version=version)
            hit, = search.query(db, "roadmap")
            self.assertEqual(hit["workspace_name"], f"area{version}")
        search.index_workspaces(*key, [dict(id="w", name="area3")], version=7)
        search.index_list(*key, [dict(thread, workspace_name="stale")], version=6)
        self.assertFalse(search.query(db, "stale"))
        search.index_list(*key, [dict(thread, workspace_id="other")], version=9)
        search.index_workspaces(*key, [dict(id="other", name="otherarea")], version=5)
        self.assertTrue(search.query(db, "otherarea"))
        search.index_list(*key, [dict(thread, title="stale", workspace_id="other", workspace_name="updated")], version=8)
        self.assertEqual(search.query(db, "updated")[0]["title"], "roadmap")

    def test_midstream_snapshot_does_not_swallow_unanchored_real_deltas(self):
        for first in (" ", "a", "ph", "alpha"):
            db = self.database()
            detail = dict(id="t", running=True, messages=[dict(role="assistant", text="alpha beta")])
            search.index_thread(db, "desk", "codex", detail)
            for seq, chunk in enumerate((first, "gamma"), 1):
                search.index_event(db, dict(node_id="desk", adapter_id="codex", thread_id="t",
                                            type="turn.delta", payload=dict(delta=chunk)), seq)
                search.flush(db)
            hit, = search.query(db, "gamma" if first == " " else "alpha")
            self.assertEqual(hit["snippet"], "alpha beta" + first + "gamma")

    def test_buffered_deltas_cross_the_snapshot_boundary(self):
        for body, chunks, expected in (("lighthouse", ("ho", "useful"), "lighthouseful"),
                                       ("banana", ("nanative",), "bananative")):
            db = self.database()
            detail = dict(id="t", running=True, messages=[dict(role="assistant", text=body)])
            search.index_thread(db, "desk", "codex", detail)
            for seq, chunk in enumerate(chunks, 1):
                search.index_event(db, dict(node_id="desk", adapter_id="codex", thread_id="t",
                                            type="turn.delta", payload=dict(delta=chunk)), seq)
                search.flush(db)
            hit, = search.query(db, expected)
            self.assertEqual(hit["snippet"], expected)

    def test_running_snapshot_ahead_of_stream_consumes_only_the_delayed_chunks(self):
        for rich, prior in ((False, False), (False, True), (True, True)):
            db = self.database()
            key = dict(node_id="desk", adapter_id="codex", thread_id="t")

            def emit(seq, text):
                if rich:
                    block = dict(kind="text", text=text)
                    search.index_event(db, dict(key, type="turn.block", payload=dict(block=block)), seq)
                    search.flush(db)
                search.index_event(db, dict(key, type="turn.delta", payload=dict(text=text)), seq + 1)
                search.flush(db)
            if prior:
                emit(1, "light")
            detail = dict(id="t", running=True, messages=[dict(role="assistant", text="lighthouse")])
            search.index_thread(db, "desk", "codex", detail, since=2)
            emit(3, "ho")
            emit(5, "use")
            self.assertEqual(search.query(db, "lighthouse")[0]["snippet"], "lighthouse")
            emit(7, "house")
            self.assertEqual(search.query(db, "lighthousehouse")[0]["snippet"], "lighthousehouse")

    def test_mixed_script_matches_and_long_snippets_center_on_the_hit(self):
        for factory in (sqlite3.Connection, WithoutFts):
            db = self.database(factory)
            body = "start " + "长" * 500 + "使用Codex查看" + "文" * 500
            search.index_thread(db, "desk", "codex", dict(id="t", messages=[dict(role="user", text=body)]))
            sql = []
            db.set_trace_callback(sql.append)
            hit, = search.query(db, "codex")
            if any(r[0] == "fts5" for r in db.execute("PRAGMA module_list")):
                self.assertIn(" MATCH ", "\n".join(sql))
            self.assertEqual(len(hit["snippet"]), 240)
            self.assertEqual(hit["snippet"].index("Codex"), 117)
            self.assertIn("使用Codex查看", search.query(db, "使用Codex")[0]["snippet"])

    def test_fts_snippet_uses_token_match_not_just_literal_substring(self):
        db = self.database()
        if not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
            self.skipTest("SQLite build has no FTS5")
        body = "x " * 400 + "Codex-UI café" + " y" * 400
        search.index_thread(db, "desk", "codex", dict(id="t", messages=[dict(role="user", text=body)]))
        for q in ("Codex UI", "cafe"):
            self.assertIn("Codex-UI café", search.query(db, q)[0]["snippet"])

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

    def test_snapshot_version_and_truncated_suffix_preserve_older_messages(self):
        db = self.database()

        def snapshot(version, *texts, truncated=False):
            detail = dict(id="t", title=f"version{version}", truncated=truncated,
                          messages=[dict(role="user", text=text) for text in texts])
            search.index_thread(db, "desk", "codex", detail, since=9, version=version)

        snapshot(2, "earlier", "middle")
        snapshot(1, "obsolete")
        self.assertEqual(search.query(db, "middle")[0]["title"], "version2")
        self.assertFalse(search.query(db, "obsolete"))
        for version in (3, 4):
            snapshot(version, "middle", "recent", truncated=True)
        for word in ("earlier", "middle", "recent"):
            self.assertEqual(len(search.query(db, word)), 1)
        snapshot(5, "recent")
        self.assertFalse(search.query(db, "earlier"))
        self.assertEqual(len(search.query(db, "recent")), 1)

    def test_running_snapshot_uses_the_live_reply_slot_across_refreshes(self):
        for kind in ("delta", "block"):
            with self.subTest(kind=kind):
                db = self.database()
                def emit(seq, text):
                    data = dict(block=dict(kind="text", text=text)) if kind == "block" else dict(delta=text)
                    search.index_event(db, dict(type="turn." + kind, node_id="desk", adapter_id="codex",
                                                thread_id="t", payload=dict(turn_id="one", **data)), seq)

                prompt = dict(role="user", text="question")
                detail = dict(id="t", running=True, messages=[prompt, dict(role="assistant", text="light")])
                emit(1, "light")
                search.index_thread(db, "desk", "codex", detail, since=1)
                self.assertEqual(len(search.query(db, "light")), 1)
                emit(2, "house")
                search.index_thread(db, "desk", "codex", dict(detail, messages=[prompt]), since=2)
                self.assertEqual(len(search.query(db, "lighthouse")), 1)
                search.index_thread(db, "desk", "codex", dict(detail, truncated=True), since=2)
                self.assertEqual(len(search.query(db, "lighthouse")), 1)
                self.assertEqual(len(search.query(db, "question")), 1)

    def test_running_read_before_start_tool_placeholder_and_truncated_reply_tail(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="codex", thread_id="t")
        detail = dict(id="t", running=True, messages=[
            dict(role="user", text="question"), dict(role="assistant", text="earlier light"),
            dict(role="assistant", text="tool call × 1",
                 blocks=[dict(kind="tool_call", call_id="a", summary="survey")])])
        search.index_thread(db, "desk", "codex", detail, since=0)
        search.index_event(db, dict(key, type="turn.started", payload=dict(turn_id="a", prompt="question")), 1)
        tail = dict(detail, truncated=True, messages=[dict(role="assistant", text="light")])
        search.index_thread(db, "desk", "codex", tail, since=1)
        search.index_event(db, dict(key, type="turn.delta", payload=dict(turn_id="a", delta="house")), 2)
        for term in ("question", "earlier lighthouse", "survey"):
            self.assertEqual(len(search.query(db, term)), 1)

    def test_completed_frame_already_in_concurrent_snapshot_is_not_duplicated(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="codex", thread_id="t")
        search.index_event(db, dict(key, type="turn.started", payload=dict(turn_id="a")), 1)
        search.index_event(db, dict(key, type="turn.completed", payload=dict(turn_id="a", text="answer")), 2)
        detail = dict(id="t", running=False, messages=[dict(role="assistant", text="answer")])
        search.index_thread(db, "desk", "codex", detail, since=1)
        self.assertEqual(len(search.query(db, "answer")), 1)

    def test_clipped_block_echo_and_later_deltas_are_coalesced_before_fts(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="codex", thread_id="t")
        block = "word " * 52420 + "light"
        search.index_event(db, dict(key, type="turn.block", payload=dict(block=dict(kind="text", text=block))), 1)
        search.flush(db)
        db.execute("CREATE TEMP TABLE writes(body_length)")
        db.execute("""CREATE TEMP TRIGGER count_updates AFTER UPDATE OF body ON messages_index
                      BEGIN INSERT INTO writes VALUES (length(new.body)); END""")
        parts = [block + "house ", *("a " for _ in range(300)), "aftercap"]
        for seq, text in enumerate(parts, 2):
            search.index_event(db, dict(key, type="turn.delta", payload=dict(delta=text)), seq)
        self.assertEqual(db.execute("SELECT count(*) FROM writes").fetchone()[0], 0)
        self.assertEqual(len(search.query(db, "aftercap")), 1)
        self.assertEqual(len(search.query(db, "lighthouse")), 1)
        self.assertEqual([r[0] for r in db.execute("SELECT body_length FROM writes")], [len("".join(parts))])

    def test_alias_merges_both_threads_and_resolves_late_receipts(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="claude-code")
        for tid, text in (("temp", "before"), ("canonical", "after")):
            search.index_thread(db, "desk", "claude-code",
                                dict(id=tid, messages=[dict(role="assistant", text=text)]))
        search.index_event(db, dict(key, type="turn.delta", thread_id="temp",
                                    payload=dict(turn_id="one", delta="pending")), 1)
        search.index_event(db, dict(key, type="thread.updated", thread_id="canonical",
                                    payload=dict(initial_thread_id="temp")), 2)
        search.index_event(db, dict(key, type="turn.started", thread_id="temp",
                                    payload=dict(turn_id="one", prompt="receipt")), 3)
        for word in ("before", "after", "pending", "receipt"):
            hit, = search.query(db, word)
            self.assertEqual(hit["thread_id"], "canonical")
        self.assertEqual(db.execute("SELECT count(*) FROM search_threads").fetchone()[0], 1)

    def test_alias_joins_live_frames_to_a_canonical_snapshot_taken_before_the_redirect(self):
        db = self.database()
        key = dict(node_id="desk", adapter_id="claude-code")
        detail = dict(id="canonical", running=True, messages=[dict(role="user", text="question"),
                                                             dict(role="assistant", text="light")])
        search.index_thread(db, "desk", "claude-code", detail)
        for seq, (tid, kind, payload) in enumerate([
            ("temp", "turn.started", dict(prompt="question")), ("temp", "turn.delta", dict(text="light")),
            ("canonical", "thread.updated", dict(initial_thread_id="temp")),
            ("canonical", "turn.delta", dict(text="house")),
        ], 1):
            search.index_event(db, dict(key, type=kind, thread_id=tid, payload=dict(turn_id="a", **payload)), seq)
        for term in ("question", "lighthouse"):
            hit, = search.query(db, term)
            self.assertEqual(hit["thread_id"], "canonical")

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
