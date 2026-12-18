"""Tests for migration v9, decision_items persistence, atomic claiming, and sensitive filtering."""

from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_state_store import StateStore, db as store_db, inbox


class InboxStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:9])
    def test_empty_db_v9_and_repeated_reopen(self):
        store = StateStore(self.root)
        try:
            with store.transaction() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT version FROM schema_version")], list(range(1, 10)))
                self.assertEqual(inbox.list_items(db), [])
                self.assertEqual(inbox.pending_count(db), 0)
        finally:
            store.close()
        for _ in range(2):
            store = StateStore(self.root)
            try:
                with store.transaction() as db:
                    self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 9)
                    self.assertEqual(inbox.pending_count(db), 0)
            finally:
                store.close()

    @patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:9])
    def test_v8_to_v9_upgrade_and_rollback_on_failure(self):
        # Create a v8 database first by rolling back only the v9 migration marker and table.
        base = StateStore(self.root)
        with base.transaction() as db:
            db.execute("DROP TABLE decision_items")
            db.execute("DELETE FROM schema_version WHERE version=9")
            self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 8)
        base.close()

        broken = (*store_db._MIGRATIONS[:8], (*store_db._MIGRATIONS[8][:1], "INVALID SQL SYNTAX HERE"))
        with patch.object(store_db, "_MIGRATIONS", broken), self.assertRaises(sqlite3.OperationalError):
            StateStore(self.root)

        conn = sqlite3.connect(self.root / "state.db")
        try:
            self.assertEqual(conn.execute("SELECT max(version) FROM schema_version").fetchone()[0], 8)
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_items'"
            ).fetchone()
            self.assertIsNone(exists)
        finally:
            conn.close()

        upgraded = StateStore(self.root)
        try:
            with upgraded.transaction() as db:
                self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0], 9)
                cols = {r[1] for r in db.execute("PRAGMA table_info(decision_items)")}
                self.assertTrue({"id", "source", "kind", "node_id", "adapter_id", "thread_id", "epoch",
                                 "request_id", "title", "summary", "options_json", "risk_level", "filtered",
                                 "status", "reason", "created_at", "settled_at"} <= cols)
        finally:
            upgraded.close()

    def test_upsert_idempotency_projection_and_cancel_helpers(self):
        store = StateStore(self.root)
        self.addCleanup(store.close)
        with store.transaction() as db:
            item, created = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="r1", title="", summary="   ", created_at=100.0,
            )
            self.assertTrue(created)
            self.assertEqual((item["title"], item["summary"], item["settled_at"]), ("N/A", "N/A", "N/A"))
            self.assertFalse(item["filtered"])
            self.assertEqual(inbox.pending_count(db), 1)

            dup, created2 = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="r1", title="New", summary="Later", created_at=101.0,
            )
            self.assertFalse(created2)
            self.assertEqual(dup["id"], item["id"])

            claimed, row = inbox.claim_resolving(db, item["id"])
            self.assertTrue(claimed)
            self.assertEqual(row["status"], "resolving")
            # cancel_by_request excludes in-flight resolving by default.
            self.assertEqual(inbox.cancel_by_request(db, "adapter", "local", "codex", "t1", "r1"), 0)

            ok, settled = inbox.finalize(db, item["id"], "accepted", reason="looks good", settled_at=105.0)
            self.assertTrue(ok)
            self.assertEqual((settled["status"], settled["reason"], settled["settled_at"]),
                             ("accepted", "looks good", 105.0))

            # Duplicate upsert must never revert an already-settled item back to pending.
            after, created3 = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="r1", title="Replay", created_at=106.0,
            )
            self.assertFalse(created3)
            self.assertEqual(after["status"], "accepted")

            # New epoch is distinct.
            e2, created4 = inbox.upsert_pending(
                db, source="adapter", kind="question", node_id="peer", adapter_id="codex",
                thread_id="t1", epoch=2, request_id="r1", title="Confirm", summary="Proceed?", created_at=110.0,
            )
            self.assertTrue(created4)
            self.assertEqual(inbox.list_items(db, limit=999)[0]["id"], e2["id"])
            self.assertEqual(inbox.cancel_node(db, "peer"), 1)
            self.assertEqual(inbox.get_item(db, e2["id"])["status"], "cancelled")
            self.assertEqual(inbox.get_item(db, e2["id"])["reason"], "node_removed")

            # Limit and status validation.
            with self.assertRaises(ValueError):
                inbox.list_items(db, status="invalid")
            with self.assertRaises(ValueError):
                inbox.list_items(db, limit=True)

    def test_concurrent_claim_only_one_wins(self):
        store = StateStore(self.root)
        self.addCleanup(store.close)
        with store.transaction() as db:
            item, _ = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="race", title="Run test", summary="pytest",
            )
        workers = 12
        gate = Barrier(workers)
        results = [None] * workers

        def worker(idx):
            gate.wait()
            with store.transaction() as db:
                results[idx] = inbox.claim_resolving(db, item["id"])[0]

        threads = [Thread(target=worker, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), workers - 1)

    def test_release_only_while_claimed_and_recover_interrupted_dispatch(self):
        store = StateStore(self.root)
        self.addCleanup(store.close)
        with store.transaction() as db:
            for source in ("adapter", "room", "mcp"):
                item, _ = inbox.upsert_pending(db, source=source, kind="approval", node_id="local",
                                               adapter_id="codex", thread_id="t", request_id="p")
                self.assertFalse(inbox.release_claim(db, item["id"]))
                inbox.claim_resolving(db, item["id"])
                self.assertTrue(inbox.release_claim(db, item["id"]))
                inbox.claim_resolving(db, item["id"])
            self.assertEqual(inbox.mark_stale_resolving(db), 2)
            self.assertEqual(inbox.mark_stale_resolving(db), 0)
            self.assertEqual(inbox.cancel_stale_mcp(db), 1)
            for row in inbox.list_items(db, "all"):
                self.assertFalse(inbox.release_claim(db, row["id"]))
                self.assertEqual(row["status"], "cancelled" if row["source"] == "mcp" else "needs_reconcile")
                self.assertEqual(row["reason"], "hub_restarted")
                self.assertIsInstance(row["settled_at"], float)

    def test_identity_fields_do_not_exempt_secrets_or_nested_values(self):
        clean = {"request_id": "r1", "turn_id": "t1", "seq": 7, "isSecret": False}
        self.assertEqual(inbox.sanitize_value(clean), (clean, False))
        secret = "sk-nested-credential12345"
        for field in ("id", "optionId", "status", "kind", "type", "source", "node_id", "method"):
            for value in (secret, [{"id": secret}], {"request_id": {"token": "hidden"}}):
                with self.subTest(field=field, value=value):
                    result, filtered = inbox.sanitize_value({field: value})
                    self.assertTrue(filtered)
                    self.assertNotIn(secret, str(result))
                    self.assertNotIn("hidden", str(result))

    def test_artifact_grants_stripped_from_all_persisted_display_fields(self):
        store = StateStore(self.root)
        self.addCleanup(store.close)
        url = "https://host.test/api/nodes/n1/artifacts/html/n1_" + "a" * 32
        with store.transaction() as db:
            item, _ = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="p", title=url, summary=url, reason=url,
                options=[{"optionId": "once", "name": url, "nested": [url]}],
            )
            self.assertEqual([item[k] for k in ("title", "summary", "reason")], ["[attachment]"] * 3)
            self.assertEqual(item["options"][0]["nested"], ["[attachment]"])
            self.assertNotIn("/artifacts/", item["options_json"])
            inbox.claim_resolving(db, item["id"])
            _, final = inbox.finalize(db, item["id"], "declined", reason="see " + url)
            self.assertEqual(final["reason"], "see [attachment]")

    def test_mcp_cancelled_on_reopen_and_adapter_preserved(self):
        store = StateStore(self.root)
        with store.transaction() as db:
            m1, _ = inbox.upsert_pending(
                db, source="mcp", kind="approval", node_id="local", adapter_id="mcp",
                thread_id="s1", request_id="m1", title="MCP pending",
            )
            m2, _ = inbox.upsert_pending(
                db, source="mcp", kind="approval", node_id="local", adapter_id="mcp",
                thread_id="s1", request_id="m2", title="MCP resolving",
            )
            inbox.claim_resolving(db, m2["id"])
            a1, _ = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="a1", title="Adapter pending",
            )
        store.close()

        reopened = StateStore(self.root)
        self.addCleanup(reopened.close)
        with reopened.transaction() as db:
            for mid in (m1["id"], m2["id"]):
                row = inbox.get_item(db, mid)
                self.assertEqual((row["status"], row["reason"]), ("cancelled", "hub_restarted"))
            self.assertEqual(inbox.get_item(db, a1["id"])["status"], "pending")
            self.assertEqual(inbox.pending_count(db), 1)

    def test_sensitive_filter_redacts_secrets_and_login_prompts(self):
        store = StateStore(self.root)
        self.addCleanup(store.close)
        samples = [
            "Use sk-live-secret987654321",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAK\n-----END RSA PRIVATE KEY-----",
            "Open https://idp.example/oauth/authorize?client_id=abc",
            "Visit https://idp.example/login?next=/admin",
            "Please paste your API key to continue",
            "Enter your token now",
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
        ]
        with store.transaction() as db:
            for idx, sample in enumerate(samples):
                with self.subTest(sample=sample[:24]):
                    item, _ = inbox.upsert_pending(
                        db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                        thread_id="t1", request_id=f"s{idx}", title=sample, summary=sample,
                        options=[{"id": "q1", "question": sample}],
                    )
                    self.assertTrue(item["filtered"])
                    self.assertEqual(item["title"], inbox.FILTERED_PLACEHOLDER)
                    self.assertEqual(item["summary"], inbox.FILTERED_PLACEHOLDER)
                    self.assertEqual(item["options"][0]["question"], inbox.FILTERED_PLACEHOLDER)
                    self.assertNotIn("secret987654321", item["options_json"])
                    self.assertNotIn("oauth/authorize", item["options_json"])

            benign, _ = inbox.upsert_pending(
                db, source="adapter", kind="approval", node_id="local", adapter_id="codex",
                thread_id="t1", request_id="ok", title="Run unit tests", summary="Execute pytest -q",
            )
            self.assertFalse(benign["filtered"])
            self.assertEqual(benign["title"], "Run unit tests")


if __name__ == "__main__":
    unittest.main()
