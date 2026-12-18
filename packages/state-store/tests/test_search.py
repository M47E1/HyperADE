import sqlite3
from pathlib import Path
import sys
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import events, search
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
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            _migrate(db)
        return db

    def legacy_store(self, current):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        with db:
            db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
            for version, statements in enumerate(_MIGRATIONS[:current], 1):
                for sql in statements:
                    db.execute(sql)
                db.execute("INSERT INTO schema_version VALUES (?)", (version,))
        return db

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
