"""Owner HTTP policy, signed admission, lifecycle and isolated dispatch."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
import hmac
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

import hyperade_git_ops as git_ops
from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_git_diff.policy import is_sensitive_path
from hyperade_hub_gateway import automations
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_node_agent import NodeApp
from hyperade_ops_dx.memory_files import load_workspace_memory
from hyperade_protocol import validate_agent_event
from hyperade_state_store import StateStore, db as store_db, rooms
from test_hub_gateway import TOKEN, directory_link, request, running
from test_second_look_route import _make_adapter

ROOT = "/api/automations"
AUTO = "example-123"
ITEM = ROOT + "/" + AUTO
HOOK = "/api/webhooks/" + AUTO
BODY = b'{"changes":2}\n'
KEY = "fixture-signing-key-only"
NONCE = "fresh_delivery_1"
V2 = "X-HyperADE-Signature-V2"
GITHUB = "X-Hub-Signature-256"
STAMP = "X-HyperADE-Timestamp"
RULE = dict(id=AUTO, name="Review", trigger_kind="webhook", webhook_mode="custom_v2",
            target_kind="room", target={"room_id": "r-1"}, prompt_template="Inspect {{auto_name}}", secret=KEY)


def github(body=BODY, delivery="delivery.1", key=KEY):
    headers = {GITHUB: "sha256=" + hmac.new(key.encode(), body, "sha256").hexdigest()}
    if delivery is not None:
        headers["X-GitHub-Delivery"] = delivery
    return headers


def custom(ts, nonce=NONCE, body=BODY, auto_id=AUTO, key=KEY):
    data = f"v2.{auto_id}.{ts}.{nonce}.".encode() + body
    return {STAMP: str(ts), "X-HyperADE-Nonce": nonce,
            V2: "sha256=" + hmac.new(key.encode(), data, "sha256").hexdigest()}


class MigrationTests(unittest.TestCase):
    def test_upgrade_from_rooms_and_reopen(self):
        with TemporaryDirectory() as folder:
            with patch.object(store_db, "_MIGRATIONS", store_db._MIGRATIONS[:12]), \
                    closing(StateStore(folder)) as store, store.transaction() as db:
                room = rooms.create_room(db, "Before", "divide")
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='automations'").fetchone())
            for _ in range(2):
                with closing(StateStore(folder)) as store, store.transaction() as db:
                    self.assertEqual(rooms.get_room(db, room["id"]), room)
                    self.assertEqual(db.execute("SELECT max(version) FROM schema_version").fetchone()[0],
                                     len(store_db._MIGRATIONS))
                    objects = dict(db.execute("SELECT name, type FROM sqlite_master"))
                    for name in ("automations", "automation_runs", "webhook_nonces"):
                        self.assertEqual(objects[name], "table")
                    for name in ("idx_automation_runs_auto_time", "idx_webhook_nonces_exp"):
                        self.assertEqual(objects[name], "index")
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_filename_policies(self):
        self.assertTrue(sensitive_segment("Automations-Secrets.JSON"))
        self.assertTrue(is_sensitive_path("dir/automations-secrets.json"))


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        self.now = 1800000000
        self.dispatch = Mock(return_value=None)
        self.start()

    def start(self, node=None, *, demo=False):
        if hasattr(self, "session"):
            self.session.close()
        self.session = self.stack.enter_context(ExitStack())
        self.hub = Gateway(data_dir=self.root, clock=lambda: self.now, room_dispatch=self.dispatch,
                           local_node=node or UnavailableNode(), demo=demo)
        self.session.callback(self.hub.close)
        self.primary = self.session.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))

    def api(self, method, path, body=None, *, status=200, headers=None, auth=True, server=None):
        code, _, raw = request((server or self.primary).server_port, method, path, body, headers, auth=auth)
        self.assertEqual(code, status, (method, path, raw[:150]))
        self.assertNotIn(KEY.encode(), raw)
        return json.loads(raw)

    def create(self, **changes):
        return self.api("POST", ROOT, RULE | {"enabled": True, "cooldown_s": 0} | changes, status=201)

    def hook(self, headers=None, *, status=202, path=HOOK, body=BODY, **kwargs):
        return self.api("POST", path, body, status=status, auth=False,
                        headers=custom(self.now) if headers is None else headers, **kwargs)

    def count(self, table="webhook_nonces"):
        with self.hub.store.transaction() as db:
            return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def runs(self, query=""):
        return self.api("GET", ITEM + "/runs" + query)["runs"]

    def wait_for(self, read, timeout=8):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if result := read():
                return result
            sleep(0.02)
        self.fail("Expected automation state not reached")

    def finished(self, status="ok", index=0):
        def read():
            rows = self.runs()
            return rows[index] if len(rows) > index and rows[index]["status"] != "running" else None
        row = self.wait_for(read)
        self.assertEqual(row["status"], status, row)
        self.assertIsNotNone(row["finished_at"])
        return row

    def tick(self):
        self.hub.automations.tick(self.hub.mode_epoch())

    def interval(self, **changes):
        self.hub.automations.stop()
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None, timeout_s=10, **changes)

    def next_run(self):
        self.now += 60
        self.tick()
        return self.runs()[0]["run_id"]

    @contextmanager
    def reject_commit(self):
        # Fail SQLite's COMMIT itself, after the DML and any pending file write.
        def deny(action, arg, *_):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with self.hub.store.transaction() as db:
            db.set_authorizer(deny)
        try:
            yield
        finally:
            with self.hub.store.transaction() as db:
                db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)  # Also works on Python 3.10.

    def test_secret_lifecycle_defaults_and_delete(self):
        path = self.root / ".hyperade-private" / "automations-secrets.json"

        def keys():
            return json.loads(read_private(path, max_bytes=4096))

        created = self.api("POST", ROOT, RULE, status=201)
        self.assertFalse(created["enabled"])
        self.assertFalse(created["allow_tunnel"])
        self.assertEqual([created[k] for k in ("cooldown_s", "max_concurrent", "max_runs_per_hour", "timeout_s")],
                         [60, 1, 10, 1800])
        self.assertEqual(keys(), {AUTO: KEY})
        self.assertEqual(created["secret"], {"configured": True})
        self.assertEqual(self.api("GET", ROOT), {"automations": [created]})
        self.hook(status=403)
        self.api("POST", ROOT, RULE, status=409)
        self.api("POST", ITEM, {"name": "Changed"})
        self.api("POST", ITEM, {"secret": "", "enabled": True})
        self.assertEqual(keys(), {AUTO: KEY})
        self.api("POST", ITEM, {"secret": KEY + "-new"})
        self.hook(status=401)
        self.assertEqual(keys()[AUTO], KEY + "-new")
        self.api("POST", ITEM, {"secret": None})
        self.assertEqual(keys(), {})
        self.assertEqual(self.api("GET", ROOT)["automations"][0]["secret"], {"configured": False})
        self.hook(status=403)
        self.api("POST", ITEM, {"secret": KEY})
        self.hook()
        self.finished()
        second = self.api("POST", ROOT, {k: v for k, v in RULE.items() if k != "id"}, status=201)
        self.assertRegex(second["id"], "^[a-f0-9]{24}$")
        self.api("DELETE", ITEM)
        self.assertEqual(keys(), {second["id"]: KEY})
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count("automation_runs"), 0)
        self.hook(status=403)
        self.api("GET", ITEM + "/runs", status=404)
        self.api("DELETE", ITEM, status=404)

    def test_corrupt_secret_store_isolates_webhooks_from_timer_management(self):
        self.create()
        path = self.hub.automations.path
        damaged = json.dumps({AUTO: KEY}).encode()[:-1]
        write_private(path, damaged)
        timer = ROOT + "/timer"
        self.interval(id="timer")
        rules = {item["id"]: item for item in self.api("GET", ROOT)["automations"]}
        self.assertEqual(rules[AUTO]["secret"], {"configured": False, "degraded": True,
                                                "error": "secret_store_unavailable"})
        self.assertEqual(rules["timer"]["secret"], {"configured": False})
        with patch.object(automations, "_verify") as verify:
            self.hook(status=403)
            verify.assert_not_called()
        self.assertEqual((self.count(), self.runs()), (0, []))
        self.dispatch.assert_not_called()
        disabled = self.api("POST", ITEM, {"enabled": False})
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["secret"], rules[AUTO]["secret"])
        self.api("POST", ITEM, {"enabled": True}, status=503)
        self.api("POST", timer, {"interval_s": 90})
        self.now += 90
        self.tick()
        self.wait_for(lambda: any(r["status"] == "ok" for r in self.api("GET", timer + "/runs")["runs"]))
        self.dispatch.assert_called_once()
        self.api("POST", timer, {"enabled": False})
        self.api("DELETE", timer)
        self.api("DELETE", ITEM)
        self.assertEqual(self.api("GET", ROOT)["automations"], [])
        self.assertEqual(read_private(path, max_bytes=4096), damaged)

    def test_unreadable_secret_store_never_resets_or_caches_credentials(self):
        self.create()
        with patch.object(automations, "read_private", side_effect=PermissionError(KEY)), \
                patch.object(automations, "write_private") as save:
            self.assertTrue(self.api("GET", ROOT)["automations"][0]["secret"]["degraded"])
            self.hook(status=403)
            self.api("POST", ITEM, {"secret": KEY + "-new"}, status=503)
            self.assertFalse(self.api("POST", ITEM, {"enabled": False})["enabled"])
            save.assert_not_called()
        self.assertEqual(self.api("POST", ITEM, {"enabled": True})["secret"], {"configured": True})
        self.hook()
        self.finished()

    def test_explicit_secret_repair_preserves_shared_file_and_rolls_back_failed_commit(self):
        self.create()
        self.create(id="other", secret=KEY + "-other")
        path = self.hub.automations.path
        rotated = KEY + "-rotated"
        for damaged in (b"[]", b"\xff", json.dumps({"keys": {AUTO: KEY}, "pending": []}).encode()):
            with self.subTest(size=len(damaged)):
                write_private(path, damaged)
                self.assertTrue(all(r["secret"]["degraded"] for r in self.api("GET", ROOT)["automations"]))
                self.hook(status=403)
                self.api("POST", ITEM, {"secret": rotated}, status=503)
                self.assertEqual(read_private(path, max_bytes=4096), damaged)
        self.api("DELETE", ROOT + "/other")
        damaged = b'{"broken":'
        write_private(path, damaged)
        with self.reject_commit():
            self.api("POST", ITEM, {"secret": rotated}, status=503)
        self.assertEqual(read_private(path, max_bytes=4096), damaged)
        self.hook(custom(self.now, key=rotated), status=403)
        self.assertEqual(self.api("POST", ITEM, {"secret": rotated})["secret"], {"configured": True})
        self.hook(status=401)
        self.hook(custom(self.now, key=rotated))
        self.finished()

    def test_secret_commit_failure_restores_update_and_delete(self):
        with patch.object(automations, "write_private", wraps=write_private) as save:
            created = self.create()
            self.assertIsNone(json.loads(save.call_args_list[0].args[1])["pending"][AUTO]["previous_updated_at"])
        path = self.hub.automations.path
        for method, body in (("POST", {"secret": KEY + "-new", "enabled": False}), ("DELETE", None)):
            with self.subTest(method=method), self.reject_commit(), \
                    patch.object(automations, "write_private", wraps=write_private) as save:
                self.api(method, ITEM, body, status=503)
                pending = json.loads(save.call_args_list[0].args[1])["pending"][AUTO]
                self.assertEqual(pending["prev"], KEY)
                self.assertEqual(pending["previous_updated_at"], created["updated_at"])
                self.assertEqual(pending["deleted"], method == "DELETE")
                self.assertEqual(json.loads(read_private(path, max_bytes=4096)), {AUTO: KEY})
            self.assertEqual(self.api("GET", ROOT)["automations"], [created])
        self.hook(custom(self.now, key=KEY + "-new"), status=401)
        self.hook()
        self.finished()

    def test_pending_secret_reconciles_after_restart_and_fails_closed(self):
        def interrupt_cleanup(path, raw):
            if "pending" not in json.loads(raw):
                raise OSError("interrupted cleanup")
            write_private(path, raw)

        def saved():
            return json.loads(read_private(self.hub.automations.path, max_bytes=4096))

        created = self.create()
        rotated = KEY + "-rotated"
        with patch.object(automations, "write_private", side_effect=interrupt_cleanup):
            changed = self.api("POST", ITEM, {"secret": rotated})
            self.assertGreater(changed["updated_at"], created["updated_at"])
            self.assertEqual(saved()["pending"][AUTO]["expected_updated_at"], changed["updated_at"])
            self.hook(custom(self.now, key=rotated), status=403)
            self.assertEqual(self.count(), 0)
        self.start()
        self.hook(status=401)
        self.assertEqual(saved(), {AUTO: rotated})

        for method, body in (("POST", {"secret": KEY}), ("DELETE", None)):
            with self.reject_commit(), patch.object(automations, "write_private", side_effect=interrupt_cleanup):
                self.api(method, ITEM, body, status=503)
            self.assertEqual(saved()["pending"][AUTO]["prev"], rotated)
            self.start()
            self.hook(status=401)
            self.assertEqual(saved(), {AUTO: rotated})
        self.hook(custom(self.now, key=rotated))
        self.finished()
        with patch.object(automations, "write_private", side_effect=interrupt_cleanup):
            self.api("DELETE", ITEM)
        self.assertTrue(saved()["pending"][AUTO]["deleted"])
        self.start()
        self.assertEqual(self.api("GET", ROOT)["automations"], [])
        self.assertEqual(saved(), {})

    def test_conflicting_pending_secret_never_restores_or_authenticates_either_key(self):
        self.now = 102
        self.create()
        path = self.hub.automations.path
        candidate = KEY + "-staged"
        entry = dict(prev=KEY, expected_updated_at=101, deleted=False)
        for revision in ({"previous_updated_at": 100}, {}):  # Also fail closed on an ambiguous R1 journal.
            with self.subTest(revision=revision):
                journal = {"keys": {AUTO: candidate}, "pending": {AUTO: entry | revision}}
                write_private(path, json.dumps(journal).encode())
                with patch.object(automations, "_verify", wraps=automations._verify) as verify:
                    self.hook(status=403)
                    self.hook(custom(self.now, key=candidate), status=403)
                    verify.assert_not_called()
                rule = self.api("GET", ROOT)["automations"][0]
                self.assertEqual((rule["updated_at"], rule["secret"]), (102, {"configured": False}))
                self.assertEqual(json.loads(read_private(path, max_bytes=4096)), journal)
        self.assertEqual((self.count(), self.count("automation_runs")), (0, 0))
        self.create(id="other", secret=KEY + "-other")
        self.assertEqual(json.loads(read_private(path, max_bytes=4096))["pending"], journal["pending"])
        self.hook(status=403)
        self.api("POST", ITEM, {"secret": None})
        self.assertEqual(json.loads(read_private(path, max_bytes=4096)), {"other": KEY + "-other"})

    def test_running_map_changes_only_after_commit(self):
        service = self.hub.automations
        service.stop()
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None)
        self.now += 60
        with self.reject_commit(), self.assertRaises(sqlite3.Error):
            service._reserve(AUTO, None, b"", False)
        self.assertEqual(service._running, {})
        self.assertEqual(self.runs(), [])
        run, _, _ = service._reserve(AUTO, None, b"", False)
        with self.reject_commit(), self.assertRaises(sqlite3.Error):
            service._finish(run, "ok")
        self.assertIs(service._running[run.run_id], run)
        self.assertEqual(self.runs()[0]["status"], "running")
        service._finish(run, "ok")
        self.assertEqual(service._running, {})
        self.finished()

    def test_validate_before_enable_or_rotate(self):
        for patch_data in (
                dict(id="UPPER"), dict(id="x" * 49), dict(id="-bad"), dict(trigger_kind="cron"),
                dict(interval_s=60), dict(webhook_mode=None), dict(webhook_mode="custom"),
                dict(trigger_kind="interval", interval_s=60), dict(trigger_kind="interval", webhook_mode=None),
                dict(trigger_kind="interval", interval_s=59, webhook_mode=None), dict(secret="short"),
                dict(secret="x" * 513), dict(secret=KEY + "\n"), dict(secret=123), dict(max_concurrent=17),
                dict(max_concurrent=0), dict(max_runs_per_hour=1001), dict(max_runs_per_hour=0),
                dict(timeout_s=9), dict(timeout_s=86401), dict(cooldown_s=-1), dict(cooldown_s=False),
                dict(allow_tunnel="1"), dict(enabled=2), dict(target_kind="other"), dict(target={}),
                dict(target_kind="thread", target={"adapter_id": "../x", "workspace_id": "w"}),
                dict(target_kind="thread", target={"adapter_id": "codex", "thread_id": "t", "shell": "x"})):
            with self.subTest(fields=list(patch_data)):
                self.api("POST", ROOT, RULE | patch_data, status=400)
        self.assertEqual(self.count("automations"), 0)
        self.create()
        self.api("POST", ITEM, {"secret": "bad", "enabled": False}, status=400)
        self.hook()
        self.finished()

    def test_field_errors_report_constraints_without_echoing_invalid_input(self):
        for fields, field, reason in (
                (dict(timeout_s=9), "timeout_s", "timeout_s >= 10"),
                (dict(timeout_s=86401), "timeout_s", "timeout_s <= 86400"),
                (dict(timeout_s=True), "timeout_s", "integer"),
                (dict(trigger_kind="interval", interval_s=59, webhook_mode=None), "interval_s", "interval_s >= 60"),
                (dict(trigger_kind="cron"), "trigger_kind", "interval or webhook"),
                (dict(cron=KEY), "cron", "not supported"),
                (dict(target_kind="other"), "target_kind", "room or thread"),
                (dict(target={"room_id": KEY + "/invalid"}), "target.room_id", "room_id"),
                (dict(target_kind="thread", target={"adapter_id": "../x"}), "target.adapter_id", "adapter_id"),
                (dict(target_kind="thread", target={"adapter_id": "codex"}), "target", "thread_id or workspace_id"),
                (dict(secret=KEY + "\n"), "secret", "16-512")):
            with self.subTest(field=field, reason=reason):
                result = self.api("POST", ROOT, RULE | fields, status=400)
                self.assertEqual((result["error"], result["field"]), ("bad_request", field))
                self.assertIn(reason, result["message"])
        self.assertEqual(self.count("automations"), 0)

    def test_validation_boundary_preserves_valid_values_and_rejects_invalid_rotation(self):
        created = self.create(timeout_s=10)
        self.assertEqual((created["timeout_s"], created["target"]), (10, RULE["target"]))
        with self.assertRaises(AdapterError) as invalid:
            self.hub.automations.manage("POST", ITEM, "", {"timeout_s": 9, "secret": KEY + "-new"})
        self.assertEqual((invalid.exception.status, invalid.exception.field, invalid.exception.reason),
                         (400, "timeout_s", "timeout_s >= 10"))
        self.assertEqual(self.api("GET", ROOT)["automations"], [created])
        self.hook()
        self.finished()
        changed = self.api("POST", ITEM, {"trigger_kind": "interval", "interval_s": 60, "webhook_mode": None,
                                         "timeout_s": 86400, "secret": None})
        self.assertEqual((changed["interval_s"], changed["timeout_s"], changed["secret"]),
                         (60, 86400, {"configured": False}))

    def tunnel(self):
        host = "hooks.example.test"
        access = Mock(clock=lambda: 0, verify_exp=lambda jwt: 100 if jwt == "allowed" else None)
        server = self.session.enter_context(running(self.primary.tunnel_listener(0, host, access)))
        return server, {"Host": host, "Cf-Access-Jwt-Assertion": "allowed"}

    def test_owner_only_and_methods(self):
        server, remote = self.tunnel()
        routes = [("POST", ROOT, RULE), ("GET", ROOT, None), ("POST", ITEM, {}),
                  ("DELETE", ITEM, None), ("GET", ITEM + "/runs", None)]
        for method, path, body in routes:
            self.api(method, path, body, auth=False, status=401)
            self.api(method, path, body, server=server, auth=False, headers=remote, status=403)
            for auth in (True, False):
                self.api(method, path, body, headers={"Authorization": "Bearer scoped"}, auth=auth, status=403)
            self.api(method, path, body, headers={"X-Forwarded-For": "127.0.0.1"}, status=403)
        self.api("PATCH", ITEM, {}, status=405)
        self.api("DELETE", ITEM, {}, status=400)
        self.api("DELETE", ITEM + "?x=1", status=405)
        self.api("GET", ITEM, status=405)
        self.hub.toggle_demo(True)
        for method, path, body in routes:
            self.api(method, path, body, status=403)
        self.hook(status=403)
        self.assertEqual(self.count("automations"), 0)

    def test_literal_post_no_owner_fallback(self):
        self.create()
        for path in (HOOK + "?", HOOK + "?x=1", HOOK.replace("example", "%65xample")):
            self.hook(path=path, status=403)
        for method, status in (("PUT", 405), ("DELETE", 405), ("GET", 403), ("HEAD", 403)):
            self.assertEqual(request(self.primary.server_port, method, HOOK, auth=False)[0], status)
        self.hook(path=HOOK + "/extra", status=401)
        self.api("POST", HOOK, BODY, status=401)
        ticket = self.primary.browser.issue()
        cookie = self.primary.browser.claim(ticket)
        self.hook({"Cookie": "hyperade_session=" + cookie}, status=401)
        self.hook(custom(self.now) | {"Forwarded": "for=127.0.0.1"}, status=403)
        self.assertEqual(self.count(), 0)
        self.dispatch.assert_not_called()

    def test_tunnel_requires_enabled_opt_in_and_proof(self):
        server, remote = self.tunnel()
        signed = remote | custom(self.now)
        self.hook(signed, server=server, status=403)
        self.create()
        self.hook(signed, server=server, status=403)
        self.api("POST", ITEM, {"enabled": False, "allow_tunnel": True})
        self.hook(signed, server=server, status=403)
        self.api("POST", ITEM, {"enabled": True, "secret": None})
        self.hook(signed, server=server, status=403)
        self.api("POST", ITEM, {"secret": KEY})
        self.hook(signed | {"Cf-Access-Jwt-Assertion": "wrong"}, server=server, status=403)
        self.hook(remote, server=server, status=401)
        self.hook(signed, server=server)
        self.finished()
        self.dispatch.assert_called_once()

    def test_mode_round_trip_while_reading_body_invalidates_admission(self):
        self.create()
        read = Handler._body

        def switch(handler, limit):
            data = read(handler, limit)
            self.hub.toggle_demo(True)
            self.hub.toggle_demo(False)
            return data

        with patch.object(Handler, "_body", switch):
            self.assertEqual(self.hook(status=409)["error"], "demo_mode_changed")
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count("automation_runs"), 0)
        self.dispatch.assert_not_called()

    def test_mode_separation_timestamps_duplicates_and_restart(self):
        self.create()
        good, gh = custom(self.now), github()
        for headers in (gh, good | gh, {"X-HyperADE-Signature": good[V2]}, good | {V2: "sha256=" + "0" * 64},
                        good | {V2: good[V2].upper()}, custom(self.now, auto_id="other"), custom(self.now, body=b""),
                        custom(self.now + 301), custom(self.now - 301), custom("0" + str(self.now)),
                        custom(self.now, nonce="x" * 15), custom(self.now, nonce="a" * 129)):
            self.hook(headers, status=401)
        for name in good:
            self.hook(good | {name.lower(): good[name]}, status=400)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count("automation_runs"), 0)
        self.hook(good)
        self.finished()
        self.api("POST", ITEM, {"webhook_mode": "github"})
        for headers in (good, gh | good, {"X-HyperADE-Signature": gh[GITHUB]}, github(body=b"bad"),
                        github(delivery=""), github(delivery="x" * 129), github(delivery="bad/1")):
            self.hook(headers, status=401)
        for name in gh:
            self.hook(gh | {name.lower(): gh[name]}, status=400)
        self.assertEqual(self.count(), 1)
        self.hook(gh)
        self.finished()
        with self.hub.store.transaction() as db:
            self.assertEqual(dict(db.execute("SELECT nonce, expires_at FROM webhook_nonces")),
                             {NONCE: self.now + 300, "delivery.1": self.now + 86400})
        self.start()
        self.assertEqual(self.hook(gh, status=409)["error"], "replay_detected")
        self.hook(github(delivery=None))
        self.finished()
        self.api("POST", ITEM, {"webhook_mode": "custom_v2"})
        self.hook(good, status=409)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.dispatch.call_count, 3)

    def test_body_limit_and_safe_one_pass_substitution(self):
        self.create(name="{{event}}", prompt_template="{{auto_name}} {{event}} {a.__class__} {{body_preview}}")
        body = ("password=not-for-display " + KEY + " {{auto_name}} ").encode().ljust(262144, b"x")
        self.hook(custom(self.now, body=body + b"!"), body=body + b"!", status=413)
        self.assertEqual(self.count(), 0)
        run = self.hook(custom(self.now, body=body), body=body)
        self.finished()
        room, text, run_id = self.dispatch.call_args.args
        self.assertEqual((room, run_id), ("r-1", run["run_id"]))
        self.assertIn("{{event}} webhook {a.__class__}", text)
        self.assertIn("{{auto_name}}", text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn("not-for-display", text)
        self.assertNotIn(KEY, text)
        self.assertLess(len(text.encode()), 2200)

    def test_webhook_mentions_only_come_from_literal_template_text(self):
        body = b"@atlas @unknown"
        template = "Review {{auto_name}} {{body_preview}} @{{body_preview}}atlas"
        self.create(secret=None, name="@other", prompt_template=template)
        with patch.object(self.hub.automations, "_secrets", return_value=({AUTO: KEY}, None)):
            for i, names in enumerate((frozenset(), frozenset({"lead-2"}))):
                if i:
                    self.api("POST", ITEM, {"prompt_template": "@Lead-2 @lead-2 user@mail " + template})
                self.hook(custom(self.now, nonce=NONCE + str(i), body=body), body=body)
                self.assertIsNone(self.finished()["worktree_task_id"])
                call = self.dispatch.call_args
                self.assertIn(body.decode(), call.args[1])
                self.assertIn("@other", call.args[1])
                self.assertIsInstance(call.kwargs["mentions"], frozenset)
                self.assertEqual(call.kwargs["mentions"], names)

    def test_oversized_webhook_closes_before_verification_and_bounds_drain(self):
        self.create(secret=None)
        deny = Handler._deny
        closed = []

        def observe(handler, status, code):
            closed.append((handler.close_connection, handler._body_read))
            return deny(handler, status, code)

        with patch.object(Handler, "_deny", observe), patch.object(automations, "_verify") as verify, \
                patch.object(self.hub.automations, "submit") as submit:
            for size in (512 << 10, (512 << 10) + 1):
                body = b"x" * size
                result = self.hook(custom(self.now, body=body), body=body, status=413)
                self.assertEqual(result["error"], "payload_too_large")
            self.assertEqual(closed, [(True, True), (True, True)])
            verify.assert_not_called()
            submit.assert_not_called()
        self.assertEqual((self.count(), self.count("automation_runs")), (0, 0))
        handler = Mock(close_connection=False)
        handler.rfile.read1.side_effect = lambda size: b"x" * size
        with patch.object(automations, "monotonic", side_effect=[0, 0.25, 0.75, 1.0]):
            automations._drain_overflow(handler, 512 << 10)
        self.assertTrue(handler.close_connection)
        self.assertEqual([c.args[0] for c in handler.rfile.read1.call_args_list], [16384, 16384])
        self.assertEqual([c.args[0] for c in handler.connection.settimeout.call_args_list], [0.75, 0.25])
        handler.rfile.read1.reset_mock()
        automations._drain_overflow(handler, 2 << 20)
        self.assertEqual([c.args[0] for c in handler.rfile.read1.call_args_list], [16384] * 32)

    def test_concurrent_replay_has_one_winner(self):
        self.create(cooldown_s=60)
        barrier = Barrier(8)

        def send(_):
            barrier.wait(5)
            return request(self.primary.server_port, "POST", HOOK, BODY, custom(self.now), auth=False)[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sorted(pool.map(send, range(8))), [202] + [409] * 7)
        self.finished()
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.count("automation_runs"), 1)
        self.dispatch.assert_called_once()

    def test_timestamp_edges_and_sweep(self):
        self.create()
        lower = custom(self.now - 300)
        self.hook(lower)
        self.finished()
        self.hook(custom(self.now + 300, nonce=NONCE + "upper"))
        self.finished()
        self.hook(lower, status=409)
        self.assertEqual(self.count("automation_runs"), 2)
        self.now += 1
        self.hook(lower, status=401)

    def test_nonce_capacity_expiry_and_invalid_mac(self):
        self.create()
        with self.hub.store.transaction() as db:
            db.executemany("INSERT INTO webhook_nonces VALUES (?, ?, ?)",
                           ((AUTO, str(i), self.now + 10) for i in range(10000)))
        self.hook(custom(self.now, key="wrong"), status=401)
        self.assertEqual(self.hook(status=429)["error"], "nonce_store_full")
        self.assertEqual(self.count("automation_runs"), 0)
        self.now += 11
        self.hook()
        self.finished()
        self.assertEqual(self.count(), 1)

    def test_breakers_rollback_and_run_pages(self):
        self.create(cooldown_s=60, max_runs_per_hour=2)
        entered, release = Event(), Event()

        def hold(*args):
            entered.set()
            release.wait(5)

        self.hub.automations.room_dispatch = hold  # Legacy dispatcher, no keyword arguments.
        first = self.hook()
        self.assertTrue(entered.wait(3))
        second = custom(self.now, nonce=NONCE + "b")
        self.hook(status=409)
        self.assertEqual(self.hook(second, status=429)["error"], "cooldown")
        self.now += 60
        self.assertEqual(self.hook(second, status=429)["error"], "max_concurrent")
        self.assertEqual(self.count(), 1)
        release.set()
        self.finished()
        self.hook(second)
        self.finished()
        self.now += 60
        self.assertEqual(self.hook(custom(self.now, nonce=NONCE + "c"), status=429)["error"], "max_runs_per_hour")
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual(self.runs("?offset=1&limit=1")[0]["run_id"], first["run_id"])
        self.assertGreater(self.runs()[0]["started_at"], self.runs()[1]["started_at"])
        for query in ("?limit=0", "?limit=1&limit=2", "?offset=-1"):
            self.api("GET", ITEM + "/runs" + query, status=400)
        self.now += 3480
        self.hook()
        self.finished()
        self.assertEqual(self.count("automation_runs"), 3)

    def test_interval_clock_demo_stop_resume_and_recovery(self):
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None)
        self.hook(status=403)
        self.now += 59
        self.tick()
        self.dispatch.assert_not_called()
        self.now += 1
        self.finished()  # Real daemon poll, not a synthetic tick.
        self.tick()
        self.dispatch.assert_called_once()
        stop = self.hub.automations.stop_event
        self.hub.toggle_demo(True)
        self.assertTrue(stop.is_set())
        self.now += 60
        self.hub.toggle_demo(False)
        self.tick()
        self.wait_for(lambda: self.dispatch.call_count == 2)
        self.finished()
        self.api("POST", ITEM, {"enabled": False})
        self.now += 60
        self.tick()
        self.assertEqual(self.count("automation_runs"), 2)
        with self.hub.store.transaction() as db:
            db.execute("INSERT INTO automation_runs(run_id,auto_id,started_at) VALUES ('stale',?,?)", (AUTO, self.now))
        stop = self.hub.automations.stop_event
        self.start()
        self.assertTrue(stop.is_set())
        self.assertEqual(self.finished("failed")["summary"], "hub_restarted")

    def test_first_live_recovery_failure_closes_store_and_retries_from_demo(self):
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None)
        with self.hub.store.transaction() as db:
            db.execute("INSERT INTO automation_runs(run_id,auto_id,started_at) VALUES ('stale',?,?)", (AUTO, self.now))
        self.start(demo=True)
        service = self.hub.automations
        recover = service.reconcile_stale_runs
        stores = []

        def flaky_recovery():
            stores.append(self.hub.store)
            if len(stores) == 1:
                raise sqlite3.OperationalError("first recovery failed")
            recover()

        with patch.object(service, "reconcile_stale_runs", side_effect=flaky_recovery):
            with self.assertRaisesRegex(sqlite3.OperationalError, "first recovery failed"):
                self.hub.toggle_demo(False)
            self.assertTrue(self.hub.demo_mode)
            self.assertIsNone(self.hub.store)
            with self.assertRaises(sqlite3.ProgrammingError), stores[0].transaction():
                self.fail("failed boot leaked an open store")
            self.hub.toggle_demo(False)
            self.assertEqual(self.finished("failed")["summary"], "hub_restarted")
            self.hub.toggle_demo(True)
            self.hub.toggle_demo(False)
            self.assertEqual(len(stores), 2)
            self.assertIsNot(stores[0], stores[1])

    def test_remote_thread_rejected_on_create_update_and_legacy_dispatch(self):
        self.hub.automations.stop()
        target = dict(node_id="remote", workspace_id="original", adapter_id="codex")
        expected = "remote_thread_automation_unsupported"
        with patch.object(self.hub, "route_node") as route, patch.object(self.hub, "task_request") as send:
            error = self.api("POST", ROOT, RULE | dict(target_kind="thread", target=target), status=400)
            self.assertEqual(error["error"], expected)
            self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None,
                        target_kind="thread", target=target | {"node_id": self.hub.local_id})
            error = self.api("POST", ITEM, {"target": target | {"inject_memory": True}}, status=400)
            self.assertEqual(error["error"], expected)
            with self.hub.store.transaction() as db:
                db.execute("UPDATE automations SET target_json=? WHERE id=?", (json.dumps(target), AUTO))
            self.now += 60
            with self.assertRaises(AdapterError) as refused:
                self.hub.automations.submit(AUTO, self.hub.mode_epoch())
            self.assertEqual((refused.exception.status, refused.exception.code), (400, expected))
            self.assertIn(expected, self.finished("failed")["summary"])
            route.assert_not_called()
            send.assert_not_called()

    def test_legacy_remote_thread_only_allows_off_switch_and_delete(self):
        target = {"workspace_id": "original", "adapter_id": "codex"}
        self.interval(target_kind="thread", target=target)
        self.assertFalse(self.api("POST", ITEM, {"enabled": False})["enabled"])
        self.assertTrue(self.api("POST", ITEM, {"enabled": True})["enabled"])
        legacy = target | {"node_id": "remote"}
        with self.hub.store.transaction() as db:
            db.execute("UPDATE automations SET target_json=? WHERE id=?", (json.dumps(legacy), AUTO))
        with patch.object(self.hub, "route_node") as route, patch.object(self.hub, "task_request") as send:
            for _ in range(2):
                disabled = self.api("POST", ITEM, {"enabled": False})
                self.assertEqual((disabled["enabled"], disabled["target"]), (False, legacy))
            for edit in ({"enabled": True}, {"enabled": False, "name": "edited"},
                         {"enabled": False, "secret": KEY}, {"enabled": False, "target": legacy}):
                result = self.api("POST", ITEM, edit, status=400)
                self.assertEqual((result["error"], result["field"]),
                                 ("remote_thread_automation_unsupported", "target.node_id"))
            self.now += 60
            self.tick()
            self.assertEqual(self.runs(), [])
            self.assertEqual(self.api("GET", ROOT)["automations"], [disabled])
            self.api("DELETE", ITEM)
            self.assertEqual(self.count("automations"), 0)
            route.assert_not_called()
            send.assert_not_called()

    def test_existing_thread_rejected_before_worktree_even_if_workspace_changes(self):
        self.hub.automations.stop()
        repo = self.root / "workspace"
        repo.mkdir()
        target = dict(workspace_id="original", adapter_id="codex", thread_id="existing")
        expected = "thread_id_incompatible_with_worktree"
        with (patch.object(self.hub.local, "workspace_path", create=True, return_value=repo),
              patch.object(automations, "is_plain_local", side_effect=lambda path: path == repo),
              patch.object(self.hub.local, "app", create=True) as app, patch.object(self.hub, "task_request") as send):
            self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None,
                        target_kind="thread", target=target)
            (repo / ".git").mkdir()
            error = self.api("POST", ROOT, RULE | dict(id="other", target_kind="thread", target=target), status=400)
            self.assertEqual(error["error"], expected)
            self.assertEqual(self.api("POST", ITEM, {"target": target}, status=400)["error"], expected)
            self.now += 60
            self.tick()
            self.assertIn(expected, self.finished("failed")["summary"])
            app.worktrees.assert_not_called()
            send.assert_not_called()

    def test_git_subdirectory_rejected_at_edit_admission_and_dispatch(self):
        repo = self.root / "repo"
        workspace = repo / "nested" / "workspace"
        workspace.mkdir(parents=True)
        target = dict(workspace_id="original", adapter_id="codex")
        expected = "git_subdirectory_unsupported"
        with (patch.object(self.hub.local, "workspace_path", create=True, return_value=workspace) as resolve,
              patch.object(automations, "is_plain_local", side_effect=lambda path: path == workspace),
              patch.object(self.hub.local, "app", create=True) as app, patch.object(self.hub, "task_request") as send):
            self.interval(target_kind="thread", target=target)
            (repo / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
            self.assertEqual(self.api("POST", ITEM, {"target": target}, status=400)["error"], expected)
            self.now += 60
            with self.assertRaises(AdapterError) as refused:
                self.hub.automations.submit(AUTO, self.hub.mode_epoch())
            self.assertEqual(refused.exception.code, expected)
            self.assertIn(expected, self.finished("failed")["summary"])
            resolve.side_effect = [None, workspace]  # Resolvable only in the worker.
            self.next_run()
            self.assertIn(expected, self.finished("failed")["summary"])
            app.worktrees.assert_not_called()
            send.assert_not_called()

    def test_demo_pause_keeps_live_receipt_until_completion(self):
        service = self.hub.automations
        service.stop()
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None,
                    target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        with patch.object(self.hub.local, "request", return_value=reply({"thread_id": "existing", "turn_id": "one"})):
            self.now += 60
            self.tick()
            run_id = self.runs()[0]["run_id"]
            binding = self.wait_for(lambda: service._running[run_id].task)
        with patch.object(service, "reconcile_stale_runs", wraps=service.reconcile_stale_runs) as recover:
            self.hub.toggle_demo(True)
            self.assertTrue(service.stop_event.is_set())
            self.hub.toggle_demo(False)
            recover.assert_not_called()
        self.assertIs(service._running[run_id].task, binding)
        self.assertEqual(self.runs()[0]["status"], "running")
        self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id="existing",
                               type="turn.completed", payload={"turn_id": "one"}), demo=False)
        self.tick()
        self.assertEqual(self.finished()["run_id"], run_id)

    def test_completed_turn_survives_new_turn_before_tick_with_or_without_id(self):
        service = self.hub.automations
        service.stop()
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None,
                    target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        scope = dict(node_id="local", adapter_id="codex", thread_id="existing")
        for i, tag in enumerate(({"turn_id": "one"}, {})):
            with self.subTest(tag=tag), patch.object(self.hub.local, "request", side_effect=[
                    reply(dict(thread_id="existing", **tag)), reply(dict(thread_id="existing", turn_id=f"next-{i}"))]):
                # Neither old events nor another thread's matching turn ID is evidence.
                self.hub._publish(dict(scope, type="turn.failed", payload=tag), demo=False)
                self.now += 60
                self.tick()
                run_id = self.runs()[0]["run_id"]
                self.wait_for(lambda: service._running[run_id].task)
                self.hub._publish(dict(scope, thread_id="other", type="turn.failed", payload=tag), demo=False)
                self.hub._publish(dict(scope, type="turn.completed", payload=tag), demo=False)
                body = json.dumps(dict(thread_id="existing", prompt="next", request_id=f"manual-{i}")).encode()
                self.hub.task_request("local", self.hub.local, "/node/v1/agents/codex/turns", {}, body)
                with self.hub.store.transaction() as db:
                    task = db.execute("SELECT turn_count,state FROM tasks WHERE thread_id='existing'").fetchone()
                    self.assertEqual(tuple(task), (2 * (i + 1), "RUNNING"))
                self.tick()
                self.assertEqual(self.finished()["run_id"], run_id)

    def start_untagged(self):
        service = self.hub.automations
        service.stop()
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None,
                    target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        with patch.object(self.hub.local, "request", return_value=reply({"thread_id": "existing"})):
            self.now += 60
            self.tick()
            run_id = self.runs()[0]["run_id"]
            binding = self.wait_for(lambda: service._running[run_id].task)
            self.assertIsNone(binding.turn_id)
        return run_id

    def manual_turn(self, turn_id):
        data = json.dumps(dict(thread_id="existing", request_id="manual-" + turn_id, prompt="next")).encode()
        with patch.object(self.hub.local, "request", return_value=reply(dict(thread_id="existing", turn_id=turn_id))):
            self.hub.task_request("local", self.hub.local, "/node/v1/agents/codex/turns", {}, data)

    def publish(self, kind, **payload):
        self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id="existing",
                               type=kind, payload=payload), demo=False)

    def check_rollover(self, run_id, status):
        # Exercise ledger fallback independently of the live projection, then tick with it intact.
        service = self.hub.automations
        run = service._running[run_id]
        with patch.object(run, "projection", None), self.hub.store.transaction() as db:
            self.assertEqual(service._turn_status(db, run), status)
        self.tick()
        self.assertEqual(self.finished(status)["run_id"], run_id)

    def test_untagged_turn_ignores_old_failure_before_completion_and_rollover(self):
        self.manual_turn("Z")
        self.publish("turn.completed", turn_id="Z")
        run_id = self.start_untagged()
        self.publish("turn.started", request_id="automation-" + run_id)
        self.publish("turn.failed", turnId="Z")
        self.publish("turn.completed")
        self.manual_turn("next")
        self.check_rollover(run_id, "ok")

    def test_untagged_replay_stops_at_first_new_start_not_latest_cursor(self):
        run_id = self.start_untagged()
        self.manual_turn("next")
        self.publish("turn.started", turn_id="next")
        self.publish("turn.completed")
        self.manual_turn("later")
        self.publish("turn.started", turn_id="later")
        self.check_rollover(run_id, "failed")

    def test_aborted_wait_cannot_be_reinterpreted_as_success_after_rollover(self):
        run_id = self.start_untagged()
        self.publish("turn.approval_required", request_id="pending")
        self.publish("turn.completed")
        with self.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT state FROM tasks").fetchone()[0], "ABORTED")
            self.assertEqual(db.execute("SELECT reason FROM decision_items").fetchone()[0], "turn.completed")
        self.manual_turn("next")
        self.check_rollover(run_id, "failed")

    def test_projected_abort_without_inbox_item_beats_late_completion(self):
        run_id = self.start_untagged()
        self.publish("thread.updated", turn_id="current", status="failed")
        self.publish("turn.completed", turn_id="current")
        self.assertEqual(self.count("decision_items"), 0)
        self.assertEqual(self.hub.automations._running[run_id].projection[2], "ABORTED")
        self.manual_turn("next")
        self.tick()
        self.assertEqual(self.finished("failed")["run_id"], run_id)

    def test_unnamed_approval_is_not_consent_even_without_a_decision_row(self):
        run_id = self.start_untagged()
        self.publish("turn.approval_required")
        self.publish("turn.completed")
        self.assertEqual(self.count("decision_items"), 0)
        self.manual_turn("next")
        self.check_rollover(run_id, "failed")

    def test_resolved_approval_allows_untagged_completion_after_rollover(self):
        run_id = self.start_untagged()
        self.publish("turn.approval_required", request_id="resolved")
        self.publish("thread.updated", resolved_approval_id="resolved")
        self.publish("turn.completed")
        self.manual_turn("next")
        self.check_rollover(run_id, "ok")

    def test_interval_existing_thread_tracks_exact_turn_and_timeout(self):
        self.create(trigger_kind="interval", interval_s=60, webhook_mode=None, secret=None, timeout_s=10,
                    target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        with patch.object(self.hub.local, "request", side_effect=[
                reply({"thread_id": "existing", "turn_id": "one", "status": "running"}),
                reply({"thread_id": "existing", "turn_id": "two", "status": "running"})]) as send:
            self.now += 60
            self.tick()
            self.wait_for(lambda: self.count("task_receipts") == 1)
            method, path, _, raw = send.call_args.args
            self.assertEqual((method, path), ("POST", "/node/v1/agents/codex/turns"))
            self.assertEqual(json.loads(raw)["thread_id"], "existing")
            self.assertEqual(self.runs()[0]["status"], "running")
            event = dict(node_id="local", adapter_id="codex", thread_id="existing", type="turn.completed")
            self.hub._publish(dict(event, payload={"turn_id": "wrong"}), demo=False)
            self.tick()
            self.assertEqual(self.runs()[0]["status"], "running")
            self.hub._publish(dict(event, payload={"turn_id": "one"}), demo=False)
            self.tick()
            self.finished()
            self.now += 60
            self.tick()
            self.wait_for(lambda: self.count("task_receipts") == 2)
            self.now += 10
            self.tick()
            self.finished("timeout")
            self.hub._publish(dict(event, payload={"turn_id": "two"}), demo=False)
            self.tick()
            self.finished("timeout")
            self.assertEqual(send.call_count, 2)

    def test_delayed_tick_preserves_predeadline_completion_failure_and_stop(self):
        service = self.hub.automations
        self.interval(target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        for event, status in (("turn.completed", "ok"), ("turn.failed", "failed"), ("turn.stopped", "failed")):
            tag = event.split(".")[1]
            receipt = reply({"thread_id": "existing", "turn_id": tag})
            with self.subTest(event=event), patch.object(self.hub.local, "request", return_value=receipt) as send:
                run_id = self.next_run()
                self.wait_for(lambda: service._running[run_id].task)
                self.now += 9.75
                self.publish(event, turn_id=tag)
                self.now += 0.5
                with patch.object(service, "_cancel") as cancel:
                    self.tick()
                    cancel.assert_not_called()
                self.assertEqual(self.finished(status)["run_id"], run_id)
                self.assertNotIn(run_id, service._draining)
                send.assert_called_once()

    def test_rollover_after_deadline_does_not_redate_original_completion(self):
        run_id = self.start_untagged()
        self.api("POST", ITEM, {"interval_s": 3600})
        deadline = self.hub.automations._running[run_id].deadline
        self.now = deadline - 0.25
        self.publish("turn.completed")
        self.now = deadline + 1
        self.manual_turn("next")
        self.check_rollover(run_id, "ok")

    def test_terminal_first_projected_at_deadline_still_times_out(self):
        service = self.hub.automations
        self.interval(target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        receipt = reply({"thread_id": "existing", "turn_id": "bound"})
        with patch.object(self.hub.local, "request", return_value=receipt) as send:
            run_id = self.next_run()
            self.wait_for(lambda: service._running[run_id].task)
            self.now += 9
            self.publish("turn.completed", turn_id="unrelated")
            self.now += 1
            self.publish("turn.completed", turn_id="bound")
            self.now += 1
            self.tick()
            self.assertEqual(self.finished("timeout")["run_id"], run_id)
            self.assertNotIn(run_id, service._draining)
            send.assert_called_once()  # A terminal turn does not need a stop request.

    def test_timeout_stops_exact_turn_and_holds_slot_until_terminal_projection(self):
        service = self.hub.automations
        self.interval(target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        with patch.object(self.hub.local, "request", side_effect=[
                reply({"thread_id": "existing", "turn_id": "one", "turn_seq": 7, "node_instance_id": "unit"}),
                reply({"ok": True}),
                reply({"thread_id": "existing", "turn_id": "two", "turn_seq": 9, "node_instance_id": "unit"}),
                reply({"error": "stale_turn_seq"}, 409)]) as send:
            run_id = self.next_run()
            self.wait_for(lambda: service._running[run_id].task)
            self.now += 10
            self.tick()
            self.assertEqual(self.finished("timeout")["run_id"], run_id)
            method, path, headers, raw = send.call_args.args
            self.assertEqual((method, path), ("POST", "/node/v1/agents/codex/threads/existing/stop"))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(json.loads(raw), {"expected_turn_seq": 7})
            self.tick()
            self.assertEqual(send.call_count, 2)
            self.now += 50
            with self.assertRaises(AdapterError) as refused:
                service.submit(AUTO, self.hub.mode_epoch())
            self.assertEqual((refused.exception.status, refused.exception.code), (429, "max_concurrent"))
            self.publish("turn.stopped", turn_id="one", node_instance_id="unit")
            self.assertEqual(service._draining[run_id].projection[2], "ABORTED")
            self.tick()  # Release the old slot and admit the due run.
            second = self.runs()[0]["run_id"]
            self.assertNotEqual(second, run_id)
            self.wait_for(lambda: service._running[second].task)
            self.now += 10
            self.tick()
            self.assertEqual(send.call_count, 4)
            self.assertIn(second, service._draining)  # 409 stale_turn_seq (e.g. native steer) never proves termination.
            self.assertEqual([row["status"] for row in self.runs()], ["timeout", "timeout"])
            self.now += 60
            with self.assertRaises(AdapterError) as refused:
                service.submit(AUTO, self.hub.mode_epoch())
            self.assertEqual((refused.exception.status, refused.exception.code), (429, "max_concurrent"))
        # Backed-off active probe uses real read_agent ((status, headers, body), detail) contract.
        for delta, detail in (
            (0, {"running": True, "node_instance_id": "unit", "turn_seq": 10}),
            (10, {"running": False, "node_instance_id": "unit", "turn_seq": 8}),
            (10, {"running": False, "node_instance_id": "unit"}),
            (20, {"running": False, "node_instance_id": "other", "turn_seq": 10}),
        ):
            self.now += delta
            with patch.object(self.hub, "read_agent", return_value=(reply(detail), detail)):
                self.tick()
                self.assertIn(second, service._draining)
        self.now += 40
        idle = {"running": False, "node_instance_id": "unit", "turn_seq": 10}
        with patch.object(self.hub, "read_agent", return_value=(reply(idle), idle)):
            self.tick()
            self.assertNotIn(second, service._draining)

    def async_room(self):
        self.interval()
        with self.hub.store.transaction() as db:
            room = rooms.create_room(db, "Review", "independent", room_id="r-1")
            db.execute("UPDATE rooms SET phase='running' WHERE id='r-1'")
        self.dispatch.return_value = {"async": True, "room_id": "r-1", "room_epoch": room["epoch"],
                                      "worktree_task_ids": ["seat-tree"]}

    def test_room_receipt_waits_for_callback_or_invalidation(self):
        self.async_room()
        service = self.hub.automations
        with patch.object(self.hub.notify_store, "dispatch_event") as notify:
            run_id = self.next_run()
            binding = self.wait_for(lambda: service._running[run_id].room)
            self.assertEqual(binding.root_id, "run-" + run_id)
            with self.hub.store.transaction() as db:
                db.execute("UPDATE rooms SET phase='idle' WHERE id='r-1'")
            self.tick()
            row = self.runs()[0]
            self.assertEqual(row["status"], "running")
            self.assertIsNone(row["worktree_task_id"])
            notify.assert_not_called()
            service.finish_room_run(run_id, "ok", KEY)
            service.finish_room_run(run_id, "failed")
            self.assertNotIn(KEY, self.finished()["summary"])
            notify.assert_called_once()
            self.assertNotIn(KEY, str(notify.call_args))
            self.assertEqual(notify.call_args.args[0]["type"], "turn.completed")
        run_id = self.next_run()
        self.wait_for(lambda: service._running[run_id].room)
        with self.hub.store.transaction() as db:
            db.execute("UPDATE rooms SET status='paused' WHERE id='r-1'")
        self.tick()
        self.assertEqual(self.finished("failed")["run_id"], run_id)

    def test_bound_room_result_uses_callback_time_not_delayed_commit(self):
        self.async_room()
        service = self.hub.automations
        for elapsed, expected in ((9, "ok"), (10, "timeout")):
            run_id = self.next_run()
            self.wait_for(lambda: service._running[run_id].room)
            self.now += elapsed
            with patch.object(service, "_finish"):  # Poll wins the race to commit the bound callback.
                service.finish_room_run(run_id, "ok")
            self.now += 2
            self.tick()
            self.assertEqual(self.finished(expected)["run_id"], run_id)
            self.assertNotIn(run_id, service._draining)

    def test_signed_webhook_real_room_runner_waits_for_chain_and_cancels_exact_turn(self):
        self.dispatch = None  # Use Gateway's production dispatch, completion and timeout wiring.
        self.start()
        service = self.hub.automations
        service.stop()
        seat = dict(node_id="local", adapter_id="codex", permission_tier="read_only")
        with self.hub.store.transaction() as db:
            rooms.create_room(db, "Review", "divide", room_id="r-1")
            for name in ("atlas", "beacon"):
                rooms.add_seat(db, "r-1", **seat, nickname=name, workspace_id=name)
            rooms.create_task(db, "r-1", title="Check changes")
        self.create(secret=None, prompt_template="Inspect {{body_preview}}", timeout_s=10)
        calls, stops = [], []

        def node(method, target, headers, raw):
            self.assertFalse(self.hub.lock._is_owned())
            if target.endswith("/workspaces"):
                return reply([{"id": n, "path": str(self.root / n)} for n in ("atlas", "beacon")])
            if target.endswith("/stop"):
                stops.append((target, json.loads(raw)))
                return reply({"ok": True})
            self.assertTrue(target.endswith("/turns"))
            calls.append(json.loads(raw))
            return reply(dict(thread_id=calls[-1]["workspace_id"], turn_id=str(len(calls)), turn_seq=len(calls)))

        def trigger(nonce):
            body = b"@beacon"
            rid = self.hook(custom(self.now, nonce=nonce, body=body), body=body)["run_id"]
            receipt = self.wait_for(lambda: service._running[rid].room)
            self.assertEqual(receipt.root_id, "run-" + rid)
            self.assertIn("@beacon", calls[-1]["prompt"])
            self.assertEqual(calls[-1]["workspace_id"], "atlas")
            self.assertIsNone(self.runs()[0]["worktree_task_id"])
            return rid

        with (patch.object(service, "_secrets", return_value=({AUTO: KEY}, None)),
              patch.object(self.hub.local, "request", side_effect=node)):
            first = trigger(NONCE)
            for i in range(1, 4):  # starter, work, independent review
                self.assertEqual(self.runs()[0]["status"], "running")
                self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id=calls[-1]["workspace_id"],
                                       type="turn.completed", payload={"turn_id": str(i), "text": "private output"}),
                                  demo=False)
                self.hub.room_runner._callbacks.submit(lambda: None).result(timeout=5)
            self.assertEqual(self.finished()["run_id"], first)
            self.assertNotIn("private output", self.runs()[0]["summary"])
            second = trigger(NONCE + "2")
            self.now += 10
            self.tick()
            self.assertEqual(self.finished("timeout")["run_id"], second)
            self.assertEqual(stops, [("/node/v1/agents/codex/threads/atlas/stop", {"expected_turn_seq": 4})])
            self.assertFalse(service._running or service._draining)
            with self.hub.store.transaction() as db:
                self.assertEqual(rooms.get_room(db, "r-1")["status"], "paused")

    def test_early_room_result_waits_for_valid_receipt_and_never_retries_dispatch(self):
        self.async_room()
        service = self.hub.automations
        seen = []

        def dispatch(room_id, prompt, run_id, *, mentions):
            service.finish_room_run(run_id, "failed", KEY)
            service.finish_room_run(run_id, "ok")
            with self.hub.store.transaction() as db:
                seen.append(db.execute("SELECT status FROM automation_runs WHERE run_id=?", (run_id,)).fetchone()[0])
            return self.dispatch.return_value

        service.room_dispatch = dispatch
        self.next_run()
        self.assertNotIn(KEY, self.finished("failed")["summary"])
        self.assertEqual(seen, ["running"])
        self.assertFalse(service._running)
        service.room_dispatch = self.dispatch
        receipt = self.dispatch.return_value
        self.dispatch.side_effect = [dict(receipt, ok=False), dict(receipt, status="failed"), TypeError("dispatch")]
        for _ in range(3):
            self.next_run()
            self.finished("failed")
        self.assertEqual(self.dispatch.call_count, 3)

    def test_late_room_receipt_is_stopped_without_reopening_timeout(self):
        self.async_room()
        service = self.hub.automations

        def late(room_id, prompt, run_id):
            self.now += 10
            self.tick()  # The deadline passes while the legacy dispatcher is still running.
            return self.dispatch.return_value

        service.room_dispatch = late
        service.room_cancel = Mock()
        run_id = self.next_run()
        self.wait_for(lambda: service.room_cancel.called)
        service.room_cancel.assert_called_once_with("r-1", run_id, 1)
        self.finished("timeout")
        self.assertFalse(service._running)
        self.assertIn(run_id, service._draining)
        self.now += 60
        with self.assertRaises(AdapterError) as refused:
            service.submit(AUTO, self.hub.mode_epoch())
        self.assertEqual((refused.exception.status, refused.exception.code), (429, "max_concurrent"))
        service.finish_room_run(run_id, "failed")
        self.assertFalse(service._draining)
        self.assertEqual(self.runs()[0]["status"], "timeout")

    def test_late_thread_receipt_and_busy_or_missing_stop_keep_slot(self):
        service = self.hub.automations
        self.interval(target_kind="thread", target={"thread_id": "existing", "adapter_id": "codex"})
        calls = 0

        def request(method, path, headers, raw):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.now += 60
                self.tick()  # Times out while /turns is still in flight; even a due interval must wait.
                self.assertEqual(calls, 1)
                with self.assertRaises(AdapterError) as busy:
                    service.submit(AUTO, self.hub.mode_epoch())
                self.assertEqual((busy.exception.status, busy.exception.code), (429, "max_concurrent"))
                return reply({"thread_id": "existing", "turn_id": "late-1", "turn_seq": 3, "node_instance_id": "unit"})
            return reply({"error": "thread_busy"}, 409)

        with patch.object(self.hub.local, "request", side_effect=request):
            run_id = self.next_run()
            self.wait_for(lambda: calls == 2)
            self.wait_for(lambda: run_id in service._draining)
            self.finished("timeout")
            self.now += 60
            with self.assertRaises(AdapterError) as refused:
                service.submit(AUTO, self.hub.mode_epoch())
            self.assertEqual((refused.exception.status, refused.exception.code), (429, "max_concurrent"))
            self.publish("turn.stopped", turn_id="late-1", node_instance_id="unit")
            self.tick()
            self.assertNotIn(run_id, service._draining)

    def test_early_room_callback_plus_inflight_timeout_releases_slot_on_receipt(self):
        self.async_room()
        service = self.hub.automations
        service.room_cancel = Mock()

        def dispatch(room_id, prompt, run_id, *, mentions):
            service.finish_room_run(run_id, "ok")
            self.now += 10
            self.tick()
            return self.dispatch.return_value

        service.room_dispatch = dispatch
        with patch.object(self.hub.notify_store, "dispatch_event") as notify:
            run_id = self.next_run()
            self.finished("timeout")
            self.wait_for(lambda: run_id not in service._draining)
            self.assertFalse(service._running or service._draining)
            service.room_cancel.assert_not_called()
            self.assertEqual(notify.call_count, 1)

    def test_room_timeout_cancels_once_and_drains_until_callback_or_idle(self):
        self.async_room()
        service = self.hub.automations
        service.room_cancel = Mock(side_effect=RuntimeError("unconfirmed"))
        run_id = self.next_run()
        binding = self.wait_for(lambda: service._running[run_id].room)
        self.now += 10
        self.tick()
        self.tick()
        service.room_cancel.assert_called_once_with("r-1", run_id, binding.room_epoch)
        self.finished("timeout")
        self.now += 50
        with self.assertRaises(AdapterError) as refused:
            service.submit(AUTO, self.hub.mode_epoch())
        self.assertEqual((refused.exception.status, refused.exception.code), (429, "max_concurrent"))
        service.finish_room_run(run_id, "ok")
        self.assertNotIn(run_id, service._draining)
        self.finished("timeout")
        self.tick()
        second = self.runs()[0]["run_id"]
        self.wait_for(lambda: service._running[second].room)
        self.now += 10
        self.tick()
        self.assertIn(second, service._draining)
        with self.hub.store.transaction() as db:
            db.execute("UPDATE rooms SET phase='idle' WHERE id='r-1'")
        self.tick()
        self.assertFalse(service._draining)

    def test_room_unbound_exception_deadline_and_redacted_notifications(self):
        self.create(timeout_s=10)
        self.hub.automations.room_dispatch = None
        self.assertEqual(self.hook(status=501)["error"], "room_runner_unavailable")
        self.assertEqual(self.finished("failed")["summary"].split(": ")[1], "room_runner_unavailable")
        self.hub.automations.room_dispatch = self.dispatch
        with patch.object(self.hub.notify_store, "dispatch_event") as notify:
            for index, (error, status) in enumerate(((RuntimeError(KEY), "failed"), (TimeoutError(KEY), "timeout"))):
                self.dispatch.side_effect = error
                self.hook(custom(self.now, nonce=NONCE + str(index)))
                self.finished(status)
            self.wait_for(lambda: notify.call_count == 2)
            self.assertNotIn(KEY, str(notify.call_args_list))
            self.assertEqual(notify.call_args.args[0]["type"], "turn.failed")

        entered, release, done = Event(), Event(), Event()

        def hold(*args):
            entered.set()
            release.wait(5)
            done.set()

        self.hub.automations.room_dispatch = hold
        run = self.hook(custom(self.now, nonce=NONCE + "late"))
        self.assertTrue(entered.wait(3))
        self.now += 10
        self.tick()
        self.finished("timeout")
        # Hold the concurrency slot while room_dispatch is still in flight; release once it exits unbound.
        self.assertIn(run["run_id"], self.hub.automations._draining)
        release.set()
        self.assertTrue(done.wait(3))
        self.wait_for(lambda: run["run_id"] not in self.hub.automations._draining)
        self.finished("timeout")

    def test_thread_dispatch_worktree_receipt_and_terminal_events(self):
        # Disposable clone; test real worktree registration, not the Node's checkpoint index.
        repo = self.root / "repo"
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")
        source = Path(__file__).resolve().parents[3]
        subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "clone", "--quiet", "--template=",
                        "--shared", "--no-checkout", "--single-branch", str(source), str(repo)],
                       check=True, env=env, capture_output=True, timeout=20)
        (repo / "SOUL.md").write_text("project convention", encoding="utf-8")
        adapter = _make_adapter("local", "codex", repo)
        app = NodeApp("local", data_dir=self.root / "node", private_seed=os.urandom(32), embedded=True,
                      drop_enabled=False, adapters={"codex": adapter}, auto_probe=False)
        self.start(EmbeddedNode(app))
        self.create(target_kind="thread", target=dict(node_id="local", adapter_id="codex", workspace_id=str(repo),
                                                      inject_memory=True), timeout_s=60)
        branches = set()
        with (patch.object(git_ops, "push") as push, patch.object(git_ops, "merge") as merge,
              patch.object(git_ops, "snapshot_tree", return_value=None),
              patch.object(git_ops, "create_worktree", wraps=git_ops.create_worktree) as create):
            adapter.get_thread.return_value["workspace_id"] = str(repo)
            error = self.api("POST", ITEM, {"target": {"thread_id": "rev", "adapter_id": "codex"}}, status=400)
            self.assertEqual(error["error"], "thread_id_incompatible_with_worktree")
            create.assert_not_called()
            for i, event in enumerate(("turn.completed", "turn.failed"), 1):
                result = self.hook(custom(self.now, nonce=NONCE + str(i)))
                self.wait_for(lambda: len(adapter._captured) == i or self.runs()[0]["status"] == "failed", timeout=25)
                self.assertEqual(len(adapter._captured), i, self.runs())
                turn = adapter._captured[-1]
                self.assertIn("project convention", turn.prompt)
                self.assertEqual(turn.request_id, "automation-" + result["run_id"])
                task = self.runs()[0]["worktree_task_id"]
                self.assertEqual(task, "auto-example--" + result["run_id"])
                self.assertRegex(task, r"^auto-[a-z0-9_-]{8}-[a-f0-9]{12}$")
                self.assertEqual(create.call_args.kwargs["task_id"], task)
                self.assertNotEqual(turn.workspace_id, str(repo))
                self.assertEqual(Path(turn.workspace_id).name, task)
                self.assertTrue((Path(turn.workspace_id) / ".git").is_file())
                branches.add("hyperade/" + task)
                self.assertEqual(self.runs()[0]["status"], "running")
                self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id=f"local-codex-rev-{i}",
                                       type=event, payload={"turn_id": f"turn-{i}"}), demo=False)
                self.finished("ok" if i == 1 else "failed")
            self.assertEqual(len(branches), 2)
            self.assertEqual({r["branch"] for r in git_ops.list_worktrees(repo, app.data_dir) if r["is_hyperade"]},
                             branches)
            create.side_effect = TimeoutError(KEY)
            self.hook(custom(self.now, nonce=NONCE + "timeout"))
            self.finished("timeout")
            create.side_effect = RuntimeError(KEY)
            self.hook(custom(self.now, nonce=NONCE + "fail"))
            self.finished("failed")
            self.assertEqual(len(adapter._captured), 2)
            push.assert_not_called()
            merge.assert_not_called()

    def test_schedule_validation_modes_and_legacy_fidelity(self):
        self.hub.automations.stop()
        self.now = datetime(2026, 6, 10, 8, 0).timestamp()
        # Legacy rule without schedule must not expose schedule or schedule_json.
        legacy = self.create(id="legacy-int", trigger_kind="interval", interval_s=120, webhook_mode=None, secret=None)
        self.assertNotIn("schedule", legacy)
        self.assertNotIn("schedule_json", legacy)

        # Daily defaults time to 09:00 and auto-fills interval_s=86400; strips None irrelevant fields.
        daily = self.create(id="daily-rule", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
                            schedule={"mode": "daily", "every_days": None, "days": None, "anchor_date": None})
        self.assertNotIn("schedule_json", daily)
        self.assertEqual(daily["interval_s"], 86400)
        self.assertEqual(daily["schedule"], {"mode": "daily", "time": "09:00",
                                             "notify_desktop": True, "notify_mobile": False})

        # every_days auto-fills anchor_date from local clock date and preserves explicit interval_s >= 60.
        every = self.create(id="every-rule", trigger_kind="interval", interval_s=3600, webhook_mode=None, secret=None,
                            schedule={"mode": "every_days", "time": "07:30", "every_days": 3, "notify_mobile": True})
        self.assertEqual(every["interval_s"], 3600)
        self.assertEqual(every["schedule"], {"mode": "every_days", "time": "07:30", "every_days": 3,
                                             "anchor_date": "2026-06-10", "notify_desktop": True, "notify_mobile": True})

        # weekdays deduplicates and sorts days ascending.
        wk = self.create(id="wk-rule", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
                         schedule={"mode": "weekdays", "time": "18:45", "days": [5, 1, 3, 1], "notify_desktop": False})
        self.assertEqual(wk["interval_s"], 86400)
        self.assertEqual(wk["schedule"], {"mode": "weekdays", "time": "18:45", "days": [1, 3, 5],
                                          "notify_desktop": False, "notify_mobile": False})

        # interval_only keeps interval_s requirement and stores only mode + notify flags.
        io = self.create(id="io-rule", trigger_kind="interval", interval_s=300, webhook_mode=None, secret=None,
                         schedule={"mode": "interval_only", "notify_desktop": True, "notify_mobile": True})
        self.assertEqual(io["schedule"], {"mode": "interval_only", "notify_desktop": True, "notify_mobile": True})

        # webhook allows notify-only schedule (mode omitted -> auto "webhook").
        wh = self.create(id="wh-rule", schedule={"notify_desktop": False, "notify_mobile": True})
        self.assertEqual(wh["schedule"], {"mode": "webhook", "notify_desktop": False, "notify_mobile": True})

        # Adversarial / invalid schedule inputs rejected with 400.
        base_int = dict(id="bad-rule", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None)
        for bad in (
            base_int | {"schedule": "daily"},
            base_int | {"schedule": ["daily"]},
            base_int | {"schedule": {"mode": "daily", "extra": 1}},
            base_int | {"schedule": {"mode": "daily", "notify_desktop": 1}},
            base_int | {"schedule": {"mode": "daily", "notify_mobile": "false"}},
            base_int | {"schedule": {"mode": "cron"}},
            base_int | {"schedule": {"mode": "daily", "time": "24:00"}},
            base_int | {"schedule": {"mode": "daily", "time": "9:00"}},
            base_int | {"schedule": {"mode": "daily", "time": "12:60"}},
            base_int | {"schedule": {"mode": "daily", "every_days": 2}},
            base_int | {"schedule": {"mode": "daily", "days": [1]}},
            base_int | {"schedule": {"mode": "daily", "anchor_date": "2026-06-10"}},
            base_int | {"schedule": {"mode": "every_days", "every_days": 0}},
            base_int | {"schedule": {"mode": "every_days", "every_days": 366}},
            base_int | {"schedule": {"mode": "every_days", "every_days": True}},
            base_int | {"schedule": {"mode": "every_days", "every_days": 2, "anchor_date": "2026-02-30"}},
            base_int | {"schedule": {"mode": "every_days", "every_days": 2, "anchor_date": "2026-6-10"}},
            base_int | {"schedule": {"mode": "every_days", "every_days": 2, "days": [1]}},
            base_int | {"schedule": {"mode": "weekdays", "days": []}},
            base_int | {"schedule": {"mode": "weekdays", "days": [0]}},
            base_int | {"schedule": {"mode": "weekdays", "days": [8]}},
            base_int | {"schedule": {"mode": "weekdays", "days": [True]}},
            base_int | {"schedule": {"mode": "weekdays", "days": [1], "every_days": 2}},
            base_int | {"schedule": {"mode": "weekdays", "days": [1], "anchor_date": "2026-06-10"}},
            base_int | {"schedule": {"mode": "interval_only"}},
            base_int | {"interval_s": 60, "schedule": {"mode": "interval_only", "time": "09:00"}},
            {"id": "bad-wh", "schedule": {"mode": "daily", "time": "09:00"}},
            {"id": "bad-wh", "schedule": {"time": "09:00"}},
            {"id": "bad-wh", "schedule": {"time": None}},
            {"id": "bad-wh", "schedule": {"days": [1]}},
            {"id": "bad-wh", "schedule": {"every_days": 2}},
            {"id": "bad-wh", "schedule": {"anchor_date": "2026-06-10"}},
        ):
            with self.subTest(bad=bad.get("schedule")):
                self.api("POST", ROOT, RULE | bad, status=400)

    def test_fixed_time_due_catchup_no_misfire_every_days_and_weekdays(self):
        self.hub.automations.stop()

        def ts(y, m, d, hh, mm):
            return datetime(y, m, d, hh, mm).timestamp()

        # 1. Night creation at 23:00 for daily 09:00 must NOT misfire; catches up on late boot at 09:35 next day.
        self.now = ts(2026, 6, 1, 23, 0)
        self.create(id="daily-a", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
                    schedule={"mode": "daily", "time": "09:00"})
        self.tick()
        self.now = ts(2026, 6, 1, 23, 30)
        self.tick()
        self.now = ts(2026, 6, 2, 8, 59)
        self.tick()
        self.assertEqual(self.api("GET", ROOT + "/daily-a/runs")["runs"], [])
        self.dispatch.assert_not_called()

        # Late boot at 09:35 catches up today's 09:00 run once.
        self.now = ts(2026, 6, 2, 9, 35)
        self.tick()
        self.wait_for(lambda: len(self.api("GET", ROOT + "/daily-a/runs")["runs"]) == 1
                      and self.api("GET", ROOT + "/daily-a/runs")["runs"][0]["status"] == "ok")
        self.now = ts(2026, 6, 2, 10, 0)
        self.tick()
        self.assertEqual(len(self.api("GET", ROOT + "/daily-a/runs")["runs"]), 1)

        # Next day 09:00 runs again.
        self.now = ts(2026, 6, 3, 9, 0)
        self.tick()
        self.wait_for(lambda: len(self.api("GET", ROOT + "/daily-a/runs")["runs"]) == 2
                      and self.api("GET", ROOT + "/daily-a/runs")["runs"][0]["status"] == "ok")
        self.api("DELETE", ROOT + "/daily-a")

        # 2. every_days=3 anchored at 2026-06-10 09:00.
        self.now = ts(2026, 6, 9, 8, 0)
        self.create(id="every-a", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
                    schedule={"mode": "every_days", "time": "09:00", "every_days": 3, "anchor_date": "2026-06-10"})
        for day, expected_count in ((9, 0), (10, 1), (11, 1), (12, 1), (13, 2)):
            self.now = ts(2026, 6, day, 9, 0)
            self.tick()
            self.wait_for(lambda n=expected_count: len(self.api("GET", ROOT + "/every-a/runs")["runs"]) == n
                          and (n == 0 or self.api("GET", ROOT + "/every-a/runs")["runs"][0]["status"] == "ok"))
        self.api("DELETE", ROOT + "/every-a")

        # 3. weekdays=[1, 3, 5] (Mon/Wed/Fri) at 10:30 (2026-06-01 is Monday).
        self.now = ts(2026, 6, 1, 8, 0)
        self.create(id="wk-a", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
                    schedule={"mode": "weekdays", "time": "10:30", "days": [1, 3, 5]})
        for day, expected_count in ((1, 1), (2, 1), (3, 2), (4, 2), (5, 3), (6, 3), (7, 3)):
            self.now = ts(2026, 6, day, 10, 30)
            self.tick()
            self.wait_for(lambda n=expected_count: len(self.api("GET", ROOT + "/wk-a/runs")["runs"]) == n
                          and self.api("GET", ROOT + "/wk-a/runs")["runs"][0]["status"] == "ok")

    def test_manual_run_disabled_fixed_webhook_guards_and_no_last_triggered_advance(self):
        self.hub.automations.stop()
        self.now = datetime(2026, 6, 1, 8, 30).timestamp()
        # 404 on unknown rule, 405 on GET, 400 on extra fields, 401/403 on unauthorized callers.
        self.api("POST", ITEM + "/run", {}, status=404)
        self.api("GET", ITEM + "/run", status=405)
        self.api("POST", ITEM + "/run", {"unexpected": 1}, status=400)
        self.api("POST", ITEM + "/run", {}, auth=False, status=401)
        server, remote = self.tunnel()
        self.api("POST", ITEM + "/run", {}, server=server, auth=False, headers=remote, status=403)
        self.api("POST", ITEM + "/run", {}, headers={"Authorization": "Bearer scoped"}, status=403)

        # Disabled fixed-time rule: manual run works with empty body (no Content-Type) and does not advance last_triggered_at.
        self.create(id="daily-m", enabled=False, trigger_kind="interval", interval_s=None,
                    webhook_mode=None, secret=None, cooldown_s=3600, max_runs_per_hour=3,
                    schedule={"mode": "daily", "time": "09:00"})
        code, _, raw = request(self.primary.server_port, "POST", ROOT + "/daily-m/run", None, None, auth=True)
        self.assertEqual(code, 202, raw)
        run1 = json.loads(raw)
        self.wait_for(lambda: self.api("GET", ROOT + "/daily-m/runs")["runs"][0]["status"] == "ok")
        rows = self.api("GET", ROOT + "/daily-m/runs")["runs"]
        self.assertEqual((rows[0]["run_id"], rows[0]["dedupe_key"]), (run1["run_id"], "manual"))
        rule = {r["id"]: r for r in self.api("GET", ROOT)["automations"]}["daily-m"]
        self.assertIsNone(rule["last_triggered_at"])

        # Enabling the rule before 09:00 still lets the 09:00 scheduled run fire (not swallowed by manual test).
        self.api("POST", ROOT + "/daily-m", {"enabled": True})
        self.now = datetime(2026, 6, 1, 9, 0).timestamp()
        self.tick()
        self.wait_for(lambda: len(self.api("GET", ROOT + "/daily-m/runs")["runs"]) == 2
                      and self.api("GET", ROOT + "/daily-m/runs")["runs"][0]["status"] == "ok")

        # Manual run ignores cooldown_s=3600, still enforces max_concurrent and max_runs_per_hour.
        entered, release = Event(), Event()

        def hold(*args, **kwargs):
            entered.set()
            release.wait(5)

        self.hub.automations.room_dispatch = hold
        self.api("POST", ROOT + "/daily-m/run", {}, status=202)
        self.assertTrue(entered.wait(3))
        self.assertEqual(self.api("POST", ROOT + "/daily-m/run", {}, status=429)["error"], "max_concurrent")
        release.set()
        self.wait_for(lambda: self.api("GET", ROOT + "/daily-m/runs")["runs"][0]["status"] == "ok")
        # 3 runs already within the hour -> 4th hits max_runs_per_hour.
        self.assertEqual(self.api("POST", ROOT + "/daily-m/run", {}, status=429)["error"], "max_runs_per_hour")

        # Manual run also works on a disabled webhook rule without secret.
        self.hub.automations.room_dispatch = self.dispatch
        self.create(id="wh-m", enabled=False, secret=None)
        self.api("POST", ROOT + "/wh-m/run", {}, status=202)
        self.wait_for(lambda: len(self.api("GET", ROOT + "/wh-m/runs")["runs"]) == 1
                      and self.api("GET", ROOT + "/wh-m/runs")["runs"][0]["status"] == "ok")

    def test_finish_notification_tiering_and_sanitized_sse_event(self):
        self.hub.automations.stop()
        mobile = Mock()

        def auto_events():
            with self.hub.store.transaction() as db:
                rows = db.execute(
                    "SELECT seq, payload_json FROM events WHERE type='automation.run_finished' ORDER BY seq"
                ).fetchall()
            out = []
            for row in rows:
                ev = json.loads(row["payload_json"])
                ev["seq"] = row["seq"]
                validate_agent_event(ev)
                out.append(ev)
            return out

        with patch.object(self.hub.notify_store, "dispatch_event", mobile):
            # 1. Legacy rule (no schedule_json) -> mobile dispatched + SSE emitted with notify_desktop=True.
            self.create(id="legacy-n", name="Legacy Job", prompt_template="SECRET_PROMPT_LEAK_CHECK")
            self.api("POST", ROOT + "/legacy-n/run", {}, status=202)
            self.wait_for(lambda: len(auto_events()) == 1)
            self.assertEqual(mobile.call_count, 1)
            ev1 = auto_events()[0]
            self.assertEqual((ev1["node_id"], ev1["adapter_id"]), ("hub", "system"))
            self.assertEqual(ev1["payload"]["auto_id"], "legacy-n")
            self.assertEqual(ev1["payload"]["auto_name"], "Legacy Job")
            self.assertEqual(ev1["payload"]["status"], "ok")
            self.assertEqual(ev1["payload"]["target_kind"], "room")
            self.assertEqual(ev1["payload"]["room_id"], "r-1")
            self.assertIs(ev1["payload"]["notify_desktop"], True)
            raw1 = json.dumps(ev1)
            self.assertNotIn("SECRET_PROMPT_LEAK_CHECK", raw1)
            self.assertNotIn(KEY, raw1)

            # 2. Scheduled rule with notify_mobile=False, notify_desktop=True -> no mobile push, SSE notify_desktop=True.
            self.create(id="desk-only", name="Desktop Only", trigger_kind="interval", interval_s=None,
                        webhook_mode=None, secret=None,
                        schedule={"mode": "daily", "time": "09:00", "notify_desktop": True, "notify_mobile": False})
            self.api("POST", ROOT + "/desk-only/run", {}, status=202)
            self.wait_for(lambda: len(auto_events()) == 2)
            self.assertEqual(mobile.call_count, 1)
            ev2 = auto_events()[1]
            self.assertEqual(ev2["payload"]["auto_id"], "desk-only")
            self.assertIs(ev2["payload"]["notify_desktop"], True)

            # 3. Scheduled rule with notify_mobile=True, notify_desktop=False -> mobile pushed, SSE notify_desktop=False.
            self.create(id="mob-only", name="Mobile Only", trigger_kind="interval", interval_s=None,
                        webhook_mode=None, secret=None,
                        schedule={"mode": "daily", "time": "09:00", "notify_desktop": False, "notify_mobile": True})
            self.api("POST", ROOT + "/mob-only/run", {}, status=202)
            self.wait_for(lambda: len(auto_events()) == 3)
            self.assertEqual(mobile.call_count, 2)
            ev3 = auto_events()[2]
            self.assertEqual(ev3["payload"]["auto_id"], "mob-only")
            self.assertIs(ev3["payload"]["notify_desktop"], False)

            # 4. Thread target includes node_id / adapter_id / bound thread_id in automation.run_finished.
            self.create(id="thr-n", name="Thread Job", trigger_kind="interval", interval_s=None,
                        webhook_mode=None, secret=None, target_kind="thread",
                        target={"node_id": self.hub.local_id, "adapter_id": "codex", "workspace_id": "ws-1"},
                        schedule={"mode": "daily", "time": "09:00", "notify_desktop": True, "notify_mobile": False})
            run, _, _ = self.hub.automations._reserve("thr-n", None, b"", False, manual=True)
            run.task = automations._Turn(1, 1, "thread-bound-42", "turn-1", 0)
            self.hub.automations._finish(run, "ok")
            ev4 = auto_events()[-1]
            self.assertEqual(ev4["payload"]["target_kind"], "thread")
            self.assertEqual(ev4["payload"]["node_id"], self.hub.local_id)
            self.assertEqual(ev4["payload"]["adapter_id"], "codex")
            self.assertEqual(ev4["payload"]["target_adapter"], "codex")
            self.assertEqual(ev4["payload"]["thread_id"], "thread-bound-42")
            self.assertIs(ev4["payload"]["notify_desktop"], True)
            self.assertEqual(mobile.call_count, 2)

    def test_schedule_fallback_validation_and_legacy_compatibility(self):
        self.hub.automations.stop()
        # Legacy rule without schedule_json stays unchanged.
        legacy = self.create(id="fb-legacy", trigger_kind="interval", interval_s=120, webhook_mode=None, secret=None)
        self.assertNotIn("schedule", legacy)

        # Valid fallback_on_429 + fallback_adapter_id (explicit & null) across interval and webhook schedules.
        ok1 = self.create(
            id="fb-daily", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
            schedule={"mode": "daily", "time": "09:00", "fallback_on_429": True, "fallback_adapter_id": "claude-code"},
        )
        self.assertEqual(ok1["schedule"]["fallback_on_429"], True)
        self.assertEqual(ok1["schedule"]["fallback_adapter_id"], "claude-code")

        ok2 = self.create(
            id="fb-wh",
            schedule={"mode": "webhook", "notify_desktop": True, "notify_mobile": False,
                      "fallback_on_429": True, "fallback_adapter_id": None},
        )
        self.assertEqual(ok2["schedule"]["fallback_on_429"], True)
        self.assertIsNone(ok2["schedule"]["fallback_adapter_id"])

        # Invalid values rejected with 400 and proper field names.
        base = dict(id="fb-bad", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None)
        for bad_sched, expected_field in (
            ({"mode": "daily", "fallback_on_429": "yes"}, "schedule.fallback_on_429"),
            ({"mode": "daily", "fallback_on_429": 1}, "schedule.fallback_on_429"),
            ({"mode": "daily", "fallback_adapter_id": ""}, "schedule.fallback_adapter_id"),
            ({"mode": "daily", "fallback_adapter_id": "../bad"}, "schedule.fallback_adapter_id"),
            ({"mode": "daily", "fallback_adapter_id": 123}, "schedule.fallback_adapter_id"),
        ):
            with self.subTest(bad_sched=bad_sched):
                res = self.api("POST", ROOT, RULE | base | {"schedule": bad_sched}, status=400)
                self.assertEqual(res["field"], expected_field)

        # Reserved id "brief" cannot shadow GET /api/automations/brief.
        self.api("POST", ROOT, RULE | {"id": "brief"}, status=400)

    def test_dispatch_429_auto_fallback_succeeds_and_caps_at_one_retry(self):
        ws = self.root / "ws-fb-dispatch"
        ws.mkdir()
        primary = _make_adapter("local", "codex", ws)
        backup = _make_adapter("local", "claude-code", ws)

        def fail_429(req):
            raise AdapterError(429, "rate_limited", "Quota exhausted")

        primary.start_turn.side_effect = fail_429
        backup.get_thread.return_value["messages"] = [
            {"role": "user", "text": "check"},
            {"role": "assistant", "text": "Backup finished cleanly."},
        ]
        app = NodeApp("local", data_dir=self.root / "node-fb1", private_seed=os.urandom(32), embedded=True,
                      drop_enabled=False, adapters={"codex": primary, "claude-code": backup}, auto_probe=False)
        self.start(EmbeddedNode(app))
        self.hub.automations.stop()

        self.create(
            id="fb-disp", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
            target_kind="thread",
            target={"node_id": "local", "adapter_id": "codex", "workspace_id": str(ws), "model": "o3", "effort": "high"},
            schedule={"mode": "daily", "time": "09:00", "notify_desktop": True, "notify_mobile": False,
                      "fallback_on_429": True},
            timeout_s=60,
        )
        res = self.api("POST", ROOT + "/fb-disp/run", {}, status=202)
        self.wait_for(lambda: len(backup._captured) == 1)
        turn = backup._captured[0]
        self.assertEqual(turn.request_id, f"automation-{res['run_id']}-fb")
        self.assertIsNone(turn.model)
        self.assertIsNone(turn.effort)
        self.assertIsNone(turn.thread_id)
        self.wait_for(lambda: self.hub.automations._running.get(res["run_id"])
                      and self.hub.automations._running[res["run_id"]].task is not None)

        self.hub._publish(dict(node_id="local", adapter_id="claude-code", thread_id="local-claude-code-rev-1",
                               type="turn.completed", payload={"turn_id": "turn-1", "status": "completed"}), demo=False)
        self.tick()
        run_row = self.api("GET", ROOT + "/fb-disp/runs")["runs"][0]
        self.assertEqual(run_row["status"], "ok")
        self.assertEqual(run_row["digest"]["target_adapter"], "claude-code")
        self.assertEqual(run_row["digest"]["fallback_from"], "codex")
        self.assertEqual(run_row["digest"]["excerpt"], "Backup finished cleanly.")

        with self.hub.store.transaction() as db:
            ev_row = db.execute(
                "SELECT seq, payload_json FROM events WHERE type='automation.run_finished' ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        ev = json.loads(ev_row["payload_json"])
        ev["seq"] = ev_row["seq"]
        validate_agent_event(ev)
        self.assertEqual(ev["payload"]["target_adapter"], "claude-code")
        self.assertEqual(ev["payload"]["fallback_from"], "codex")

        # When backup ALSO returns 429, fail immediately after at most 1 fallback (no infinite retry).
        calls = {"primary": 0, "backup": 0}

        def count_primary(req):
            calls["primary"] += 1
            raise AdapterError(429, "rate_limited", "Primary exhausted")

        def count_backup(req):
            calls["backup"] += 1
            raise AdapterError(429, "rate_limited", "Backup exhausted")

        primary.start_turn.side_effect = count_primary
        backup.start_turn.side_effect = count_backup
        self.api("POST", ROOT + "/fb-disp/run", {}, status=202)
        self.wait_for(lambda: len(self.api("GET", ROOT + "/fb-disp/runs")["runs"]) == 2
                      and self.api("GET", ROOT + "/fb-disp/runs")["runs"][0]["status"] != "running")
        failed_row = self.api("GET", ROOT + "/fb-disp/runs")["runs"][0]
        self.assertEqual(failed_row["status"], "failed")
        self.assertEqual(failed_row["digest"]["error_code"], "rate_limited")
        self.assertEqual(calls, {"primary": 1, "backup": 1})

    def test_turn_execution_429_auto_fallback_reruns_and_succeeds(self):
        ws = self.root / "ws-fb-turn"
        ws.mkdir()
        primary = _make_adapter("local", "codex", ws)
        backup = _make_adapter("local", "agy-acp", ws)
        backup.get_thread.return_value["messages"] = [
            {"role": "assistant", "text": "Antigravity recovered the run."},
        ]
        app = NodeApp("local", data_dir=self.root / "node-fb2", private_seed=os.urandom(32), embedded=True,
                      drop_enabled=False, adapters={"codex": primary, "agy-acp": backup}, auto_probe=False)
        self.start(EmbeddedNode(app))
        self.hub.automations.stop()

        self.create(
            id="fb-turn", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
            target_kind="thread",
            target={"node_id": "local", "adapter_id": "codex", "workspace_id": str(ws)},
            schedule={"mode": "daily", "time": "09:00", "fallback_on_429": True, "fallback_adapter_id": "agy-acp"},
            timeout_s=60,
        )
        res = self.api("POST", ROOT + "/fb-turn/run", {}, status=202)
        self.wait_for(lambda: len(primary._captured) == 1)
        # Wait until run is bound to primary turn.
        self.wait_for(lambda: self.hub.automations._running.get(res["run_id"])
                      and self.hub.automations._running[res["run_id"]].task is not None)

        # Primary turn fails mid-execution with 429 rate_limited.
        self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id="local-codex-rev-1",
                               type="turn.failed", payload={"turn_id": "turn-1", "code": "rate_limited", "message": "HTTP 429"}),
                          demo=False)
        self.tick()

        # Backup adapter should receive the fallback turn.
        self.wait_for(lambda: len(backup._captured) == 1)
        self.assertEqual(backup._captured[0].request_id, f"automation-{res['run_id']}-fb")
        self.wait_for(lambda: self.hub.automations._running.get(res["run_id"])
                      and self.hub.automations._running[res["run_id"]].task is not None)

        # Backup completes cleanly -> overall automation run succeeds with fallback digest!
        self.hub._publish(dict(node_id="local", adapter_id="agy-acp", thread_id="local-agy-acp-rev-1",
                               type="turn.completed", payload={"turn_id": "turn-1", "status": "completed"}), demo=False)
        self.tick()
        run_row = self.api("GET", ROOT + "/fb-turn/runs")["runs"][0]
        self.assertEqual(run_row["status"], "ok")
        self.assertEqual(run_row["digest"]["target_adapter"], "agy-acp")
        self.assertEqual(run_row["digest"]["fallback_from"], "codex")
        self.assertEqual(run_row["digest"]["excerpt"], "Antigravity recovered the run.")

    def test_digest_excerpt_redacts_secrets_and_truncates_to_240(self):
        ws = self.root / "ws-redact"
        ws.mkdir()
        adapter = _make_adapter("local", "codex", ws)
        long_body = ("Result ok.   api_key=sk-supersecret1234567890   "
                     "Authorization: Bearer topsecret-token-xyz\n\n" + ("Summary detail " * 30))
        adapter.get_thread.return_value["messages"] = [
            {"role": "user", "text": "PRIVATE_USER_PROMPT_DO_NOT_EXPOSE"},
            {"role": "assistant", "text": long_body},
        ]
        app = NodeApp("local", data_dir=self.root / "node-red", private_seed=os.urandom(32), embedded=True,
                      drop_enabled=False, adapters={"codex": adapter}, auto_probe=False)
        self.start(EmbeddedNode(app))
        self.hub.automations.stop()

        self.create(
            id="redact-job", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
            target_kind="thread", prompt_template="PRIVATE_USER_PROMPT_DO_NOT_EXPOSE",
            target={"node_id": "local", "adapter_id": "codex", "workspace_id": str(ws)},
            schedule={"mode": "daily", "time": "09:00"}, timeout_s=60,
        )
        res = self.api("POST", ROOT + "/redact-job/run", {}, status=202)
        self.wait_for(lambda: self.hub.automations._running.get(res["run_id"])
                      and self.hub.automations._running[res["run_id"]].task is not None)
        self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id="local-codex-rev-1",
                               type="turn.completed", payload={"turn_id": "turn-1", "status": "completed"}), demo=False)
        self.tick()
        run_row = self.api("GET", ROOT + "/redact-job/runs")["runs"][0]
        excerpt = run_row["digest"]["excerpt"]
        self.assertLessEqual(len(excerpt), 240)
        self.assertIn("[REDACTED]", excerpt)
        self.assertNotIn("sk-supersecret1234567890", excerpt)
        self.assertNotIn("topsecret-token-xyz", excerpt)
        self.assertNotIn("PRIVATE_USER_PROMPT_DO_NOT_EXPOSE", excerpt)
        self.assertNotIn("\n", excerpt)

    def test_automations_brief_endpoint_aggregation_and_validation(self):
        self.hub.automations.stop()
        self.now = 1800000000
        self.create(id="b-1", name="Morning Audit", trigger_kind="interval", interval_s=86400,
                    webhook_mode=None, secret=None, target_kind="thread",
                    target={"node_id": self.hub.local_id, "adapter_id": "codex", "workspace_id": "ws-1"})
        self.create(id="b-2", name="Swarm Check", trigger_kind="interval", interval_s=86400,
                    webhook_mode=None, secret=None, target_kind="room", target={"room_id": "r-1"})

        with self.hub.store.transaction() as db:
            # 30 hours ago (excluded from default 24h, included in 48h).
            db.execute(
                """INSERT INTO automation_runs(run_id, auto_id, status, started_at, finished_at, summary, digest_json)
                   VALUES ('old-1', 'b-1', 'ok', ?, ?, 'old ok', ?)""",
                (self.now - 30 * 3600, self.now - 30 * 3600 + 10, json.dumps({"excerpt": "Old brief", "target_adapter": "codex"})),
            )
            # 2 hours ago.
            db.execute(
                """INSERT INTO automation_runs(run_id, auto_id, status, started_at, finished_at, summary, digest_json)
                   VALUES ('new-1', 'b-2', 'ok', ?, ?, 'room ok', NULL)""",
                (self.now - 7200, self.now - 7190),
            )
            # 1 hour ago with fallback digest.
            db.execute(
                """INSERT INTO automation_runs(run_id, auto_id, status, started_at, finished_at, summary, digest_json)
                   VALUES ('new-2', 'b-1', 'ok', ?, ?, 'audit ok', ?)""",
                (self.now - 3600, self.now - 3500, json.dumps({
                    "excerpt": "All green", "target_adapter": "agy-acp", "fallback_from": "codex",
                    "node_id": self.hub.local_id, "thread_id": "th-7",
                })),
            )

        brief24 = self.api("GET", ROOT + "/brief")
        self.assertEqual(brief24["rules_count"], 2)
        self.assertEqual(brief24["hours"], 24)
        self.assertEqual([r["run_id"] for r in brief24["runs"]], ["new-2", "new-1"])
        self.assertEqual(brief24["runs"][0]["auto_name"], "Morning Audit")
        self.assertEqual(brief24["runs"][0]["digest"]["fallback_from"], "codex")
        self.assertEqual(brief24["runs"][0]["digest"]["excerpt"], "All green")

        brief48 = self.api("GET", ROOT + "/brief?hours=48")
        self.assertEqual(brief48["hours"], 48)
        self.assertEqual([r["run_id"] for r in brief48["runs"]], ["new-2", "new-1", "old-1"])

        # Parameter, method, and auth checks.
        for bad_q in ("?hours=0", "?hours=169", "?hours=abc", "?hours=24&extra=1"):
            self.api("GET", ROOT + "/brief" + bad_q, status=400)
        self.api("POST", ROOT + "/brief", {}, status=405)
        self.api("DELETE", ROOT + "/brief", status=405)
        self.api("GET", ROOT + "/brief", auth=False, status=401)
        # Bearer/scoped token must stay blocked even on loopback owner requests.
        for auth in (True, False):
            self.api("GET", ROOT + "/brief", headers={"Authorization": "Bearer scoped"}, auth=auth, status=403)
        # Tunnel access: unauthenticated -> 401; authenticated owner GET -> 200; Bearer & writes -> 403.
        server, remote = self.tunnel()
        self.api("GET", ROOT + "/brief", server=server, auth=False, headers={"Host": remote["Host"]}, status=401)
        self.api("GET", ROOT + "/brief", server=server, auth=False,
                 headers=remote | {"Cf-Access-Jwt-Assertion": "wrong"}, status=401)
        tunnel_brief = self.api("GET", ROOT + "/brief?hours=24", server=server, auth=False, headers=remote, status=200)
        self.assertEqual(tunnel_brief["rules_count"], 2)
        self.assertEqual([r["run_id"] for r in tunnel_brief["runs"]], ["new-2", "new-1"])
        self.api("GET", ROOT + "/brief", server=server, auth=False,
                 headers=remote | {"Authorization": "Bearer scoped"}, status=403)
        self.api("POST", ROOT + "/brief", {}, server=server, auth=False, headers=remote, status=403)
        self.api("DELETE", ROOT + "/brief", server=server, auth=False, headers=remote, status=403)
        # Demo mode blocks brief on both loopback and authenticated tunnel.
        self.hub.toggle_demo(True)
        self.api("GET", ROOT + "/brief", status=403)
        self.api("GET", ROOT + "/brief", server=server, auth=False, headers=remote, status=403)

    def test_thread_id_only_rule_429_fallback_without_workspace_preserves_rate_limited(self):
        ws = self.root / "ws-no-ws"
        ws.mkdir()
        primary = _make_adapter("local", "codex", ws)
        backup = _make_adapter("local", "claude-code", ws)
        orig_primary_ws, orig_backup_ws = primary.list_workspaces, backup.list_workspaces
        primary.list_workspaces = Mock(return_value=[])
        backup.list_workspaces = Mock(return_value=[])
        primary.get_thread.return_value = {
            "id": "th-only-1", "title": "Thread Only", "workspace_id": None, "running": False, "messages": [],
        }

        def fail_429(req):
            raise AdapterError(429, "rate_limited", "Primary quota exhausted")

        primary.start_turn.side_effect = fail_429
        app = NodeApp("local", data_dir=self.root / "node-fb-nows", private_seed=os.urandom(32), embedded=True,
                      drop_enabled=False, adapters={"codex": primary, "claude-code": backup}, auto_probe=False)
        self.start(EmbeddedNode(app))
        self.hub.automations.stop()

        # Direct _thread_target defensive guard: missing both workspace_id and thread_id -> 400 (not KeyError).
        with self.assertRaises(AdapterError) as missing:
            self.hub.automations._thread_target({"node_id": "local", "adapter_id": "codex"})
        self.assertEqual((missing.exception.status, missing.exception.code), (400, "workspace_required"))

        self.create(
            id="fb-tid-only", trigger_kind="interval", interval_s=None, webhook_mode=None, secret=None,
            target_kind="thread",
            target={"node_id": "local", "adapter_id": "codex", "thread_id": "th-only-1"},
            schedule={"mode": "daily", "time": "09:00", "fallback_on_429": True},
            timeout_s=60,
        )
        # Dispatch-time 429 on thread_id-only rule without workspace_id skips fallback and preserves rate_limited.
        self.api("POST", ROOT + "/fb-tid-only/run", {}, status=202)
        self.wait_for(lambda: self.api("GET", ROOT + "/fb-tid-only/runs")["runs"][0]["status"] != "running")
        row1 = self.api("GET", ROOT + "/fb-tid-only/runs")["runs"][0]
        self.assertEqual(row1["status"], "failed")
        self.assertEqual(row1["digest"]["error_code"], "rate_limited")
        self.assertNotIn("fallback_from", row1["digest"])
        self.assertEqual(len(backup._captured), 0)

        # Execution-time 429 on thread_id-only rule without workspace_id skips fallback in tick() too.
        primary.start_turn.side_effect = _make_adapter("local", "codex", ws).start_turn.side_effect
        res2 = self.api("POST", ROOT + "/fb-tid-only/run", {}, status=202)
        self.wait_for(lambda: self.hub.automations._running.get(res2["run_id"])
                      and self.hub.automations._running[res2["run_id"]].task is not None)
        bound_tid = self.hub.automations._running[res2["run_id"]].task.thread_id
        self.hub._publish(dict(node_id="local", adapter_id="codex", thread_id=bound_tid,
                               type="turn.failed", payload={"turn_id": "turn-1", "code": "rate_limited", "message": "HTTP 429"}),
                          demo=False)
        lock_states = []
        orig_pick = self.hub.automations._pick_fallback_adapter

        def spy_pick(primary_adapter, sched):
            lock_states.append(self.hub.automations._lock.locked())
            return orig_pick(primary_adapter, sched)

        with patch.object(self.hub.automations, "_pick_fallback_adapter", side_effect=spy_pick):
            self.tick()
        self.assertEqual(lock_states, [False])
        row2 = self.api("GET", ROOT + "/fb-tid-only/runs")["runs"][0]
        self.assertEqual(row2["run_id"], res2["run_id"])
        self.assertEqual(row2["status"], "failed")
        self.assertEqual(row2["digest"]["error_code"], "rate_limited")
        self.assertNotIn("fallback_from", row2["digest"])
        self.assertEqual(len(backup._captured), 0)

        # When the thread DOES resolve a non-git workspace_id, dispatch-time 429 resolves it and succeeds on backup.
        primary.list_workspaces, backup.list_workspaces = orig_primary_ws, orig_backup_ws
        primary.get_thread.return_value = {
            "id": "th-only-1", "title": "Thread Only", "workspace_id": str(ws), "running": False, "messages": [],
        }
        primary.start_turn.side_effect = fail_429
        backup.get_thread.return_value["messages"] = [{"role": "assistant", "text": "Resolved ws fallback ok"}]
        res3 = self.api("POST", ROOT + "/fb-tid-only/run", {}, status=202)
        self.wait_for(lambda: len(backup._captured) == 1)
        self.assertEqual(backup._captured[0].workspace_id, str(ws))
        self.assertIsNone(backup._captured[0].thread_id)
        self.wait_for(lambda: self.hub.automations._running.get(res3["run_id"])
                      and self.hub.automations._running[res3["run_id"]].task is not None)
        self.hub._publish(dict(node_id="local", adapter_id="claude-code", thread_id="local-claude-code-rev-1",
                               type="turn.completed", payload={"turn_id": "turn-1", "status": "completed"}), demo=False)
        self.tick()
        row3 = self.api("GET", ROOT + "/fb-tid-only/runs")["runs"][0]
        self.assertEqual(row3["status"], "ok")
        self.assertEqual(row3["digest"]["fallback_from"], "codex")
        self.assertEqual(row3["digest"]["target_adapter"], "claude-code")

    def test_excerpt_from_db_respects_turn_start_seq_for_messages_index(self):
        with self.hub.store.transaction() as db:
            db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id, title) VALUES ('local', 'codex', 'th-seq', 'T')")
            st_id = db.execute("SELECT id FROM search_threads WHERE thread_id='th-seq'").fetchone()[0]
            db.execute("INSERT INTO messages_index(thread, slot, body, seq) VALUES (?, 'reply:1', 'Previous turn reply', 10)", (st_id,))
            turn = automations._Turn(task_id=1, turn_count=2, thread_id="th-seq", turn_id=None, start_seq=10)
            self.assertIsNone(automations._excerpt_from_db(db, "local", "codex", "th-seq", turn))
            db.execute("INSERT INTO messages_index(thread, slot, body, seq) VALUES (?, 'reply:2', 'Current turn reply', 15)", (st_id,))
            self.assertEqual(automations._excerpt_from_db(db, "local", "codex", "th-seq", turn), "Current turn reply")


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.soul, self.memory = self.root / "SOUL.md", self.root / "MEMORY.md"

    def load(self):
        return load_workspace_memory(self.root, inject_memory=True)

    def test_opt_in_order_redaction_and_utf8_budget(self):
        self.assertEqual(self.load(), "")
        self.soul.write_text("Style\napi_key=private-value", encoding="utf-8")
        self.memory.write_text("Notes\nAuthorization: Bearer local-only", encoding="utf-8")
        with patch("hyperade_ops_dx.memory_files.is_plain_local", side_effect=AssertionError("unexpected read")):
            self.assertEqual(load_workspace_memory(self.root), "")
            self.assertEqual(load_workspace_memory(self.root, inject_memory=1), "")
        result = self.load()
        self.assertLess(result.index("SOUL.md"), result.index("MEMORY.md"))
        self.assertIn("Style", result)
        self.assertIn("Notes", result)
        self.assertIn("[REDACTED]", result)
        self.assertNotIn("private-value", result)
        self.assertNotIn("local-only", result)
        self.memory.write_bytes(("中" * 30000).encode())
        result = self.load()
        self.assertIn("Style", result)
        self.assertIn("中" * 100, result)
        self.assertNotIn("\ufffd", result)
        self.assertLessEqual(len(result.encode()), 16384)
        self.assertGreater(len(result.encode()), 16380)
        self.soul.write_bytes(("字" * 30000).encode())
        self.assertNotIn("MEMORY.md", self.load())
        self.assertEqual(load_workspace_memory(self.root / ".." / self.root.name, inject_memory=True), "")

    def test_reject_file_links_hardlinks_junction_and_directory(self):
        other = self.root / "elsewhere"
        other.mkdir()
        external = other / "MEMORY.md"
        external.write_text("do-not-read", encoding="utf-8")
        self.memory.hardlink_to(external)
        self.assertEqual(self.load(), "")
        self.memory.unlink()
        try:
            self.memory.symlink_to(external)
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
                raise
            with directory_link(self.memory, other):
                self.assertEqual(self.load(), "")
        else:
            self.assertEqual(self.load(), "")
            self.memory.unlink()
        with directory_link(self.root / "alias", other):
            self.assertEqual(load_workspace_memory(self.root / "alias", inject_memory=True), "")
        self.memory.mkdir()
        self.assertEqual(self.load(), "")
