"""Checkpoint integration through both real HTTP hops and the embedded NodeApp."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, AgentEvent, utc_now
import hyperade_git_ops as ops
from hyperade_node_agent import NodeServer
from hyperade_protocol import LEGACY_EVENT_TYPES, validate_agent_event
from test_hub_gateway import request, running
import test_worktree_routes as worktrees

TID = "thread/one"
BASE = worktrees.LOCAL + "/threads/thread%2Fone/checkpoints"
RESTORE = BASE + "/1/restore"


@unittest.skipUnless(shutil.which("git"), "Git required")
class CheckpointRoutes(unittest.TestCase):
    def setUp(self):
        # Share B1-09's disposable Git repo, isolated node identities and HTTP helpers.
        self.fx = worktrees.WorktreeRoutes()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.repo, self.call = self.fx.repo, self.fx.call
        self.file = self.repo / "file [1] 中文"
        self.file.write_bytes(b"before\n")

    def configure(self, app):
        adapter = app._adapter("codex")
        adapter.thread_key = lambda tid: tid
        adapter.get_thread.side_effect = lambda tid: dict(id=tid, workspace_id=str(self.repo), running=False)
        self.publish = adapter.stream_events.__self__.publish
        return adapter

    @contextmanager
    def finishing(self, turn, kind="turn.completed"):
        entered, release = Event(), Event()
        create = ops.create_checkpoint

        def slow(*args, **kwargs):
            entered.set()
            release.wait(6)
            return create(*args, **kwargs)

        with patch.object(ops, "create_checkpoint", slow), ThreadPoolExecutor(1) as pool:
            self.publish(kind, dict(turn_id=turn), thread_id=TID)
            try:
                self.assertTrue(entered.wait(3))
                yield pool
            finally:
                release.set()

    def checkpoint(self, app, turn=None):
        deadline = monotonic() + 8
        for event in app.stream_events(heartbeat_seconds=0.05):
            if event and event.type == "turn.checkpoint" and (turn is None or event.payload["turn_id"] == turn):
                return validate_agent_event(event.to_dict())
            if monotonic() > deadline:
                self.fail("Missing checkpoint event")

    def test_early_terminal_and_persisted_diff_redaction_restore_and_undo(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)

        def start(req):
            self.file.write_bytes(b"after\ntwo\n")
            (self.repo / ".env").write_bytes(b"hidden fixture\n")
            self.publish("turn.completed", {"turn_id": "one"}, thread_id=TID)
            return dict(thread_id=TID, turn_id="one")

        adapter.start_turn.side_effect = start
        payload = dict(self.fx.payload, prompt="fixture", request_id="req")
        turn = self.call("POST", worktrees.LOCAL + "/turns", 200, payload)
        self.assertEqual(self.call("POST", worktrees.LOCAL + "/turns", 200, payload), turn)
        adapter.start_turn.assert_called_once()
        event = self.checkpoint(app)
        self.assertEqual(event["thread_id"], TID)
        self.assertEqual(event["payload"]["files_changed"], 1)  # .env never enters either tree.
        self.assertEqual(event["payload"]["turn_id"], "one")
        with self.assertRaises(ValueError):
            validate_agent_event(dict(event, payload=dict(event["payload"], additions=-1)))
        after, before = self.call("GET", BASE, 200)
        self.assertEqual((after["kind"], before["kind"], after["base_tree"]), ("after", "before", before["tree"]))
        self.file.write_bytes(b"post-turn edit\n")
        result = self.call("GET", BASE + "/2/diff", 200)
        self.assertEqual([item["path"] for item in result["files"]], [self.file.name])
        self.assertNotIn("hidden fixture", json.dumps(result))
        self.assertNotIn("post-turn", result["diff"])
        self.assertIn("-before", result["diff"])
        self.assertIn("+after", result["diff"])
        self.assertEqual((result["additions"], result["deletions"]), (2, 1))
        saved = self.call("POST", RESTORE, 200, {})["pre_restore"]
        self.assertEqual((saved["seq"], saved["kind"]), (3, "pre_restore"))
        self.assertEqual(self.file.read_bytes(), b"before\n")
        self.assertEqual((self.repo / ".env").read_bytes(), b"hidden fixture\n")
        self.call("POST", BASE + "/3/restore", 200)
        self.assertEqual(self.file.read_bytes(), b"post-turn edit\n")

    def test_historical_diff_ignores_live_directory_and_attributes_and_redacts_legacy_secret(self):
        self.configure(self.fx.start().local.app)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args, data=None):
            return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=self.repo,
                                  env=env, capture_output=True, check=True, timeout=10, input=data).stdout.strip()

        key = "codex\0" + TID
        with patch("hyperade_git_ops.checkpoint._KEEP", 2):
            ops.create_checkpoint(self.repo, key)
            self.file.write_bytes(b"new\nline\n")
            after = ops.create_checkpoint(self.repo, key, "after")
            # Model a tree from before the credential exclusion, with a synthetic blob.
            blob = git("hash-object", "-w", "--stdin", data=b"private fixture")
            tree = git("mktree", data=git("ls-tree", after["tree"]) + b"\n100644 blob " + blob + b"\told.pem\n")
            ops.create_checkpoint(self.repo, key, "after", tree=tree.decode())
        git("gc", "--prune=now")
        self.file.unlink()
        self.file.mkdir()
        (self.repo / ".gitattributes").write_bytes(b"* -diff\n")
        diff = self.call("GET", BASE + "/2/diff", 200)
        self.assertEqual((diff["additions"], diff["deletions"]), (2, 1))
        self.assertIn("-before", diff["diff"])
        self.assertIn("+new", diff["diff"])
        legacy = self.call("GET", BASE + "/3/diff", 200)
        self.assertTrue(legacy["redacted"])
        self.assertNotIn("private fixture", json.dumps(legacy))

    def test_restart_terminal_cannot_race_steer_and_after_never_blocks_relay(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        adapter.start_turn.return_value = dict(thread_id=TID, turn_id="old")
        app.start_turn("codex", dict(thread_id=TID, prompt="start"))
        adapter.get_thread.side_effect = lambda tid: dict(id=tid, workspace_id=str(self.repo), running=True)
        self.assertEqual(self.call("POST", RESTORE, 409)["error"], "thread_busy")
        self.call("POST", worktrees.LOCAL + "/turns", 409, dict(self.fx.payload, prompt="conflict"))

        def restart(*args):
            self.publish("turn.completed", dict(turn_id="old", status="cancelled"), thread_id=TID)
            self.file.write_bytes(b"restarted\n")
            return dict(mode="restart", turn_id="new", thread_id=TID)

        adapter.steer_or_stop.side_effect = restart
        app.steer_or_stop("codex", TID, "steer", "restart")
        self.assertEqual(self.call("POST", RESTORE, 409)["error"], "thread_busy")
        adapter.get_thread.side_effect = lambda tid: dict(id=tid, workspace_id=str(self.repo), running=False)
        with self.finishing("new", "turn.failed") as pool:
            self.publish("thread.updated", {}, thread_id=TID)
            stream = app.stream_events(heartbeat_seconds=0.5)
            self.assertEqual([next(stream).type for _ in range(3)],
                             ["turn.completed", "turn.failed", "thread.updated"])
            restore = pool.submit(self.call, "POST", RESTORE, 200)
            with self.assertRaises(FutureTimeoutError):
                restore.result(timeout=0.2)
        self.assertEqual(restore.result()["pre_restore"]["seq"], 3)
        self.assertEqual(self.checkpoint(app)["payload"]["turn_id"], "new")
        self.assertEqual([r["kind"] for r in self.call("GET", BASE, 200)], ["pre_restore", "after", "before"])

    def test_lost_terminal_and_stream_disconnect_release_finished_turns(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        adapter.start_turn.side_effect = [dict(thread_id=TID, turn_id=t) for t in ("lost", "disconnect")]
        app.start_turn("codex", dict(self.fx.payload, prompt="first"))
        self.file.write_bytes(b"first\n")
        # The adapter is idle but its terminal was dropped from the event ring.
        app.start_turn("codex", dict(self.fx.payload, prompt="next"))
        self.assertEqual(self.checkpoint(app)["payload"]["turn_id"], "lost")
        self.file.write_bytes(b"second\n")
        adapter.close()
        self.checkpoint(app, "disconnect")
        self.assertEqual(self.call("POST", RESTORE, 200)["pre_restore"]["seq"], 4)

    def test_unexpected_thread_probe_error_releases_workspace(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        adapter.start_turn.return_value = dict(thread_id=TID, turn_id="run")
        app.start_turn("codex", dict(self.fx.payload, prompt="start"))
        run, = app._checkpoint_turns
        adapter.get_thread.side_effect = AdapterError(503, "unavailable", "retry")
        app._finish_checkpoint(run)
        self.assertIn(run, app._checkpoint_turns)
        adapter.get_thread.side_effect = RuntimeError("probe failed")
        with self.assertRaisesRegex(RuntimeError, "probe failed"):
            app._finish_checkpoint(run)
        self.assertNotIn(run, app._checkpoint_turns)

    def test_next_start_waits_for_the_previous_after_and_reuses_its_tree(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        adapter.start_turn.side_effect = [dict(thread_id=TID, turn_id=t) for t in ("first", "next")]
        app.start_turn("codex", dict(self.fx.payload, prompt="one"))
        self.file.write_bytes(b"first\n")
        with self.finishing("first") as pool:
            pending = pool.submit(app.start_turn, "codex", dict(thread_id=TID, prompt="two"))
            with self.assertRaises(FutureTimeoutError):
                pending.result(timeout=0.2)
            adapter.start_turn.assert_called_once()
        self.assertEqual(pending.result()["turn_id"], "next")
        self.assertEqual([r["kind"] for r in app.checkpoints("codex", TID, "list")], ["after", "before"])

    def test_active_subdirectory_protects_parent_restore_and_managed_delete(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        ops.create_checkpoint(self.repo, "codex\0" + TID)
        managed = Path(app.worktrees("codex", str(self.repo), "create", task_id="child")["path"])
        roots = {TID: self.repo}
        for root, tid in ((self.repo, "in-repo"), (managed, "in-worktree")):
            child = root / "src"
            child.mkdir()
            roots[tid] = child
            adapter.register_workspace(child, Path.is_dir)
            adapter.start_turn.return_value = dict(thread_id=tid, turn_id=tid)
            if root == self.repo:  # cwd was only confirmed by Codex after dispatch.
                adapter.get_thread.side_effect = lambda tid: dict(workspace_id=str(roots[tid]), running=True)
                app.start_turn("codex", dict(prompt="implicit"))
            else:
                app.start_turn("codex", dict(workspace_id=str(child), prompt="writing"))
        adapter.get_thread.side_effect = lambda tid: dict(workspace_id=str(roots[tid]), running=tid != TID)
        with self.assertRaises(AdapterError) as error:
            app.checkpoints("codex", TID, "restore", 1)
        self.assertEqual(error.exception.code, "thread_busy")
        with self.assertRaises(AdapterError) as error:
            app.worktrees("codex", str(self.repo), "delete", task_id="child", force=True)
        self.assertEqual(error.exception.code, "thread_busy")
        self.assertTrue((managed / "src").is_dir())

    def test_restore_rechecks_running_and_does_not_block_unrelated_stop(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        adapter.get_thread.side_effect = [dict(workspace_id=str(self.repo), running=state) for state in (False, True)]
        with patch.object(ops, "restore_checkpoint") as restore, self.assertRaises(AdapterError) as error:
            app.checkpoints("codex", TID, "restore", 1)
        self.assertEqual(error.exception.code, "thread_busy")
        restore.assert_not_called()
        other = self.fx.root / "other"
        other.mkdir()
        adapter.register_workspace(other, Path.is_dir)
        adapter.start_turn.return_value = dict(thread_id="other", turn_id="active")
        app.start_turn("codex", dict(workspace_id=str(other), prompt="start"))
        adapter.steer_or_stop.return_value = dict(ok=True)
        self.configure(app)
        entered, release = Event(), Event()

        def slow(*args):
            entered.set()
            release.wait(6)
            return dict(ok=True)

        with patch.object(ops, "restore_checkpoint", slow), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(app.checkpoints, "codex", TID, "restore", 1)
            try:
                self.assertTrue(entered.wait(2))
                stop = pool.submit(app.steer_or_stop, "codex", "other", "stop")
                self.assertTrue(stop.result(timeout=1)["ok"])
                self.assertFalse(pending.done())
            finally:
                release.set()
            self.assertTrue(pending.result()["ok"])

    def test_worktree_delete_waits_for_after_and_unregisters_even_on_cleanup_timeout(self):
        app = self.fx.start().local.app
        adapter = self.configure(app)
        path = app.worktrees("codex", str(self.repo), "create", task_id="late")["path"]
        adapter.start_turn.return_value = dict(thread_id=TID, turn_id="running")
        app.start_turn("codex", dict(workspace_id=path, prompt="run"))
        timeout = ops.GitOpError(504, "git_timeout", "cleanup timeout")
        with patch("hyperade_git_ops.checkpoint._clear_checkpoints", side_effect=timeout), \
                self.finishing("running") as pool:
            pending = pool.submit(app.worktrees, "codex", str(self.repo), "delete", task_id="late")
            with self.assertRaises(FutureTimeoutError):
                pending.result(timeout=0.3)
        self.assertTrue(pending.result()["checkpoint_cleanup_pending"])
        self.assertFalse(Path(path).exists())
        self.assertNotIn(path, app._workspaces["codex"])
        self.assertNotIn(path, [row["path"] for row in adapter.list_workspaces()])

    def test_paired_routes_and_cancellation_with_bounded_patch(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.fx.stack.enter_context(patch(target, ("127.0.0.0/8",)))
        hub = self.fx.start()
        peer = self.fx.node("peer")
        adapter = self.configure(peer)
        server = self.fx.stack.enter_context(running(NodeServer(peer, port=0)))
        self.call("POST", "/api/mesh/pair", 201, dict(tailscale_ip="127.0.0.1", port=server.server_port,
                                                      code=peer.issue_pairing_code().code))
        hub.remote["peer"].refresh_adapters()
        remote = BASE.replace("/local/", "/peer/")
        direct = remote.replace("/api/nodes/peer", "/node/v1")
        for method, suffix in (("GET", ""), ("GET", "/1/diff"), ("POST", "/1/restore")):
            self.assertEqual(request(server.server_port, method, direct + suffix, auth=False)[0], 401)
        adapter.start_turn.return_value = dict(thread_id=TID, turn_id="run")
        self.call("POST", "/api/nodes/peer/agents/codex/turns", 200, dict(self.fx.payload, prompt="test"))
        self.file.write_bytes(b"large\n" * 60000)
        self.publish("turn.completed", dict(status="cancelled", turn_id="run"), thread_id=TID)
        self.checkpoint(peer)
        with hub.log.ready:
            self.assertTrue(hub.log.ready.wait_for(
                lambda: any(b'"turn.checkpoint"' in row[2] for row in hub.log.rows), 5))
        self.assertEqual(len(self.call("GET", remote, 200)), 2)
        diff = self.call("GET", remote + "/2/diff", 200)
        self.assertTrue(diff["truncated"])
        self.assertLessEqual(len(diff["diff"].encode()), 262144)
        self.assertTrue(self.call("POST", remote + "/1/restore", 200)["ok"])
        self.assertEqual(self.file.read_bytes(), b"before\n")
        with patch("hyperade_git_ops.checkpoint._restore", side_effect=OSError("fixture")):
            failure = self.call("POST", remote + "/2/restore", 409)
        self.assertEqual(failure, {"error": "checkpoint_conflict", "pre_restore_seq": 4})
        self.assertEqual(self.call("GET", remote + "/999/diff", 404)["error"], "checkpoint_not_found")

    def test_legacy_stream_skips_checkpoints_but_advances_cursor(self):
        app = self.fx.start().local.app
        for kind in ("turn.completed", "turn.checkpoint", "thread.updated"):
            app.events.publish("codex", AgentEvent(0, utc_now(), "local", "codex", kind, {}, TID))
        frames = app.events.frames(0, 0.1, event_types=LEGACY_EVENT_TYPES)
        self.assertIn(b"turn.completed", next(frames))
        following = next(frames)
        self.assertTrue(following.startswith(b"id: 3\n"))
        self.assertIn(b"thread.updated", following)
        self.assertIsNone(next(frames))

    def test_unauthorized_unregistered_and_borrowed_restore_never_touch_git(self):
        hub = self.fx.start()
        adapter = self.configure(hub.local.app)
        primary = self.fx.primary
        tunnel = self.fx.stack.enter_context(running(primary.tunnel_listener(0, "mobile.example.test", Mock())))
        with patch.object(ops, "restore_checkpoint") as restore:
            self.call("GET", BASE, 401, auth=False)
            self.call("POST", RESTORE, 401, auth=False)
            self.call("POST", RESTORE, 403, headers={"Forwarded": "for=127.0.0.1"})
            self.call("POST", RESTORE, 400, {"workspace_id": str(self.fx.root)})
            self.call("GET", RESTORE, 404)
            self.call("POST", BASE + "/2/diff", 404)
            self.call("POST", BASE + "/0/restore", 400)
            self.call("POST", BASE.replace("thread%2Fone", "bad%2F..") + "/1/restore", 400)
            adapter.get_thread.side_effect = lambda tid: dict(id=tid, workspace_id=str(self.fx.root))
            self.call("POST", RESTORE, 404)
            status, _, _ = request(tunnel.server_port, "POST", RESTORE, auth=False,
                                   headers={"Host": tunnel.tunnel_host, "Cf-Access-Jwt-Assertion": "test"})
            self.assertEqual(status, 403)
            with patch.object(primary, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                    patch("hyperade_hub_gateway.server.tailnet_ipv4"):
                self.call("POST", RESTORE, 403)
            restore.assert_not_called()

    def test_demo_blocks_all_three_routes(self):
        self.fx.start(demo=True)
        demo = BASE.replace("/local/", "/workstation-1/")
        with patch("subprocess.Popen", side_effect=AssertionError("no Git in demo")):
            for method, suffix in (("GET", ""), ("GET", "/1/diff"), ("POST", "/1/restore")):
                self.call(method, demo + suffix, 403)
