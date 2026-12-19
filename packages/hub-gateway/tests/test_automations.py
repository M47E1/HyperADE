"""Owner HTTP policy, signed admission, lifecycle and isolated dispatch."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hmac
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

import hyperade_git_ops as git_ops
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_git_diff.policy import is_sensitive_path
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth.fs import read_private
from hyperade_node_agent import NodeApp
from hyperade_ops_dx.memory_files import load_workspace_memory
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

    def start(self, node=None):
        if hasattr(self, "session"):
            self.session.close()
        self.session = self.stack.enter_context(ExitStack())
        self.hub = Gateway(data_dir=self.root, clock=lambda: self.now, room_dispatch=self.dispatch,
                           local_node=node or UnavailableNode())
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

        self.dispatch.side_effect = hold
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

        self.dispatch.side_effect = hold
        self.hook(custom(self.now, nonce=NONCE + "late"))
        self.assertTrue(entered.wait(3))
        self.now += 10
        self.tick()
        self.finished("timeout")
        release.set()
        self.assertTrue(done.wait(3))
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
