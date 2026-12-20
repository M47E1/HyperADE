"""Real adapters with the existing isolated scripted CLI peers and a real Git root."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
from time import monotonic
import unittest
from unittest.mock import patch

from hyperade_adapter_base import AdapterError, AgentEvent, RoomMcpLaunch, utc_now
import hyperade_git_ops as ops
import test_agent_turn_routes as turns


@unittest.skipUnless(shutil.which("git"), "Git required")
class CheckpointTurns(unittest.TestCase):
    def setUp(self):
        self.fx = turns.AgentTurnRoutesTest()
        self.addCleanup(self.fx.doCleanups)
        # The fixture supplies a disposable seed and a private temporary directory.
        guard = patch("hyperade_node_agent.app.is_plain_local",
                      lambda p, file=False: self.fx.root in p.parents and p.resolve() == p
                      and (p.is_file() if file else p.is_dir()))
        guard.start()
        self.addCleanup(guard.stop)
        self.fx.setUp()
        self.app, self.repo = self.fx.app, self.fx.parent
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "init", "--template=", "-b", "main"], cwd=self.repo, env=env,
                       check=True, capture_output=True, timeout=10)
        self.file = self.repo / "example"
        self.file.write_bytes(b"before\n")

    def check_after(self, aid, tid, turn):
        deadline = monotonic() + 8
        for event in self.app.stream_events(heartbeat_seconds=0.05):
            if event and event.type == "turn.checkpoint":
                self.assertEqual((event.adapter_id, event.thread_id, event.payload["turn_id"]), (aid, tid, turn))
                break
            if monotonic() > deadline:
                self.fail("Missing checkpoint")
        base = f"/agents/{aid}/threads/{tid}/checkpoints"
        status, rows = self.fx.request("GET", base)
        self.assertEqual(status, 200)
        self.assertEqual([row["kind"] for row in rows], ["after", "before"])
        self.assertEqual(rows[0]["base_tree"], rows[1]["tree"])
        self.assertIn("+final", self.fx.request("GET", base + "/2/diff")[1]["diff"])

    def test_acp_restart_then_stop_uses_original_baseline(self):
        aid = "agy-acp"
        self.fx.acp_peer.hold = True
        first = self.app.start_turn(aid, {"prompt": "start"})
        tid = first["thread_id"]
        self.file.write_bytes(b"intermediate\n")
        second = self.app.steer_or_stop(aid, tid, "steer", "change")
        self.assertNotEqual(first["turn_id"], second["turn_id"])
        with self.assertRaises(AdapterError) as busy:
            self.app.checkpoints(aid, tid, "restore", 1)
        self.assertEqual(busy.exception.code, "thread_busy")
        self.file.write_bytes(b"final\n")
        self.app.steer_or_stop(aid, tid, "stop")
        self.check_after(aid, tid, second["turn_id"])

    def test_codex_interrupt_publishes_checkpoint(self):
        aid = "codex"
        self.fx.codex_peer.hold = True
        first = self.app.start_turn(aid, {"prompt": "start", "workspace_id": str(self.repo)})
        self.file.write_bytes(b"final\n")
        self.app.steer_or_stop(aid, first["thread_id"], "stop")
        self.check_after(aid, first["thread_id"], first["turn_id"])

    def test_stop_under_checkpoint_contention_releases_lease_without_dispatch(self):
        self.fx.codex_peer.hold = True
        receipt = self.app.start_turn("codex", {"prompt": "start", "workspace_id": str(self.repo)})
        run, = self.app._checkpoint_turns
        tid = receipt["thread_id"]
        adapter = self.app._adapter("codex")
        with patch.object(adapter, "steer_or_stop", wraps=adapter.steer_or_stop) as dispatch, \
                ThreadPoolExecutor(1) as pool:
            for lock in (run.lock, self.app._checkpoint_lock):
                with lock, self.assertRaises(AdapterError) as busy:
                    pool.submit(self.app.steer_or_stop, "codex", tid, "stop",
                                expected_turn_seq=receipt["turn_seq"]).result(timeout=1)
                self.assertEqual(busy.exception.code, "thread_busy")
                self.assertFalse(self.app._busy)
                dispatch.assert_not_called()
            self.file.write_bytes(b"final\n")
            self.app.steer_or_stop("codex", tid, "stop", expected_turn_seq=receipt["turn_seq"])
            dispatch.assert_called_once()
        self.check_after("codex", tid, receipt["turn_id"])

    def test_room_steer_holds_original_lease_and_checkpoint(self):
        self.fx.codex_peer.hold = True
        private = self.fx.root / ".hyperade-private"
        private.mkdir(mode=0o700)
        launch = RoomMcpLaunch("127.0.0.1", 1234, str(private / "seat.token"))
        adapter = self.app._adapter("codex")
        with patch.object(adapter, "start_turn", wraps=adapter.start_turn) as start:
            receipt = self.app.start_turn("codex", {"prompt": "user", "workspace_id": str(self.repo)},
                                          room_mcp=launch)
            self.assertIs(start.call_args.args[0].room_mcp, launch)
        tid = receipt["thread_id"]
        self.app.steer_or_stop("codex", tid, "steer", "answer")
        self.file.write_bytes(b"final\n")
        self.app.steer_or_stop("codex", tid, "stop", expected_turn_seq=receipt["turn_seq"])
        self.check_after("codex", tid, receipt["turn_id"])
        self.assertFalse(adapter.conn or adapter._rooms or list(private.iterdir()))
        binding = self.app._binding_path(("codex", tid))
        self.assertEqual(json.loads(binding.read_bytes()), str(self.repo))
        later = self.app.start_turn("codex", {"prompt": "next", "thread_id": tid, "workspace_id": str(self.repo)})
        self.assertGreater(later["turn_seq"], receipt["turn_seq"])
        with self.assertRaises(AdapterError) as stale:
            self.app.steer_or_stop("codex", tid, "stop", expected_turn_seq=receipt["turn_seq"])
        self.assertEqual(stale.exception.code, "stale_turn_seq")
        self.assertIn(tid, adapter.active)

    def test_stopped_event_finishes_checkpoint_without_reporting_success(self):
        aid = "codex"
        self.fx.codex_peer.hold = True
        first = self.app.start_turn(aid, {"prompt": "start", "workspace_id": str(self.repo)})
        tid, turn = first["thread_id"], first["turn_id"]
        self.file.write_bytes(b"final\n")
        # Script a stopped event directly: Codex interrupt normally emits turn.failed.
        adapter = self.app._adapter(aid)
        stopped = AgentEvent(1, utc_now(), self.app.node_id, aid, "turn.stopped", {"turn_id": turn}, tid)
        with patch.object(adapter, "stream_events", return_value=[stopped]):
            self.app._relay(aid, adapter)
        self.check_after(aid, tid, turn)
        events = self.app.stream_events(heartbeat_seconds=0.05)
        terminal = next(e for e in events if e and e.type in ("turn.stopped", "turn.completed", "turn.checkpoint"))
        self.assertEqual(terminal.type, "turn.stopped")

    def test_codex_project_path_and_id_share_one_lease_and_failed_start_has_no_ref(self):
        aid = "codex"
        self.fx.codex_peer.hold = True
        adapter = self.app._adapter(aid)
        adapter.roots = ()
        adapter._connection()  # Make the RPC-only project visible before the first checkpoint lookup.
        with self.assertRaises(AdapterError) as error:
            self.app.start_turn(aid, dict(thread_id="missing", workspace_id=str(self.repo), prompt="no"))
        self.assertEqual(error.exception.status, 404)
        self.assertEqual(ops.list_checkpoints(self.repo, "codex\0missing"), [])
        self.assertEqual(self.app.list_workspaces(aid)[0]["id"], "project")
        first = self.app.start_turn(aid, dict(workspace_id=str(self.repo), prompt="first"))
        with self.assertRaises(AdapterError) as error:
            self.app.start_turn(aid, dict(workspace_id="project", prompt="second"))
        self.assertEqual(error.exception.code, "thread_busy")
        self.file.write_bytes(b"final\n")
        self.app.steer_or_stop(aid, first["thread_id"], "stop")
        self.check_after(aid, first["thread_id"], first["turn_id"])

    def _seed_worktree_repo(self):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base"],
                       cwd=self.repo, env=env, check=True, capture_output=True, timeout=10)

    def test_worktree_runtime_turn_terminal_and_prune_route(self):
        self._seed_worktree_repo()
        route = "/agents/codex/worktrees"
        body = {"workspace_id": str(self.repo)}
        tasks = []
        for name in ("one", "two"):
            status, task = self.fx.request("POST", route, dict(body, task_id=name))
            self.assertEqual(status, 201)
            tasks.append(task)
        self.assertEqual([(t["slot_id"], t["port_base"]) for t in tasks], [(1, 19010), (2, 19020)])
        adapter = self.app._adapter("codex")
        with patch.object(adapter, "start_turn", return_value={}) as start:
            for wid, expected in [(str(self.repo), ()), (tasks[0]["workspace_id"], (
                    ("HYPERADE_WORKTREE_ID", "one"), ("HYPERADE_WORKTREE_SLOT", "1"),
                    ("HYPERADE_PORT_BASE", "19010")))]:
                self.app.start_turn("codex", dict(prompt="start", workspace_id=wid))
                self.assertEqual(start.call_args.args[0].worktree_env, expected)
                self.assertEqual(self.app.terminals.env_for(Path(wid)), expected)

        for bad in (dict(body, force=True), dict(body, target_ref=1), dict(body, target_ref=None)):
            self.fx.rejection(400, "invalid_request", "POST", route + "/prune", bad)
        first, second = (Path(t["path"]) for t in tasks)
        (second / "draft").touch()
        with self.app._exclusive_workspace(first):
            self.fx.rejection(409, "thread_busy", "POST", route + "/prune", body)
        with patch.object(adapter, "unregister_workspace", wraps=adapter.unregister_workspace) as unregister:
            status, result = self.fx.request("POST", route + "/prune", dict(body, target_ref="main"))
            unregister.assert_called_once_with(first)
        self.assertEqual((status, result["target_ref"]), (200, "main"))
        self.assertEqual([r["task_id"] for r in result["pruned"]], ["one"])
        self.assertEqual(result["skipped"][0]["reason"], "dirty_worktree")
        self.assertFalse(first.exists())
        self.assertEqual(self.app._workspaces["codex"], [str(second)])
        self.assertEqual(json.loads(self.app._workspace_path.read_bytes()), self.app._workspaces)
        status, reused = self.fx.request("POST", route, dict(body, task_id="three"))
        self.assertEqual((status, reused["slot_id"], reused["port_base"]), (201, 1, 19010))

    def test_codex_unknown_default_does_not_claim_first_project(self):
        self.fx.codex_peer.hold = True
        adapter = self.app._adapter("codex")
        with patch.object(adapter, "get_thread", return_value=dict(running=True, workspace_id=None)), \
                patch.object(ops, "snapshot_tree") as capture:
            turn = self.app.start_turn("codex", dict(prompt="implicit"))
            capture.assert_not_called()
            self.assertFalse(self.app._checkpoint_turns)
        self.app.steer_or_stop("codex", turn["thread_id"], "stop")

    def _restart_acp(self, tid):
        self.app.close()
        transcript = self.fx.root / "brain" / tid / ".system_generated" / "logs" / "transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_bytes(b'{"type":"USER_INPUT","text":"start"}\n')
        return self.fx.app_with_adapters()

    def test_auto_workspace_revalidates_acp_checkpoint_after_restart(self):
        self._seed_worktree_repo()
        aid = "agy-acp"
        tree = self.app.worktrees(aid, str(self.repo), "create", task_id="bound")
        other = self.app.worktrees(aid, str(self.repo), "create", task_id="other")
        tid = self.app.start_turn(aid, dict(prompt="start", workspace_id=tree["workspace_id"]))["thread_id"]
        app = self._restart_acp(tid)
        adapter = app._adapter(aid)
        self.assertIsNone(adapter.get_thread(tid)["workspace_id"])
        request = dict(prompt="continue", thread_id=tid, execution_policy="workspace_auto")

        def rejected(**overrides):
            with self.assertRaises(AdapterError) as error:
                app.start_turn(aid, request | overrides)
            self.assertEqual((error.exception.status, error.exception.code), (400, "worktree_required_for_auto"))

        rejected(workspace_id=other["workspace_id"])
        with patch.object(adapter, "list_workspaces", return_value=[]):
            rejected()
        binding = app._binding_path((aid, tid))
        saved = binding.read_bytes()
        binding.write_bytes(json.dumps(str(self.repo)).encode())
        rejected()
        binding.write_bytes(saved)
        with patch.object(adapter, "start_turn", wraps=adapter.start_turn) as start:
            self.assertEqual(app.start_turn(aid, request)["thread_id"], tid)
            self.assertEqual(start.call_args.args[0].workspace_id, tree["workspace_id"])

    def test_acp_missing_native_workspace_rebinds_only_while_registered(self):
        aid = "agy-acp"
        self.fx.acp_peer.hold = True
        first = self.app.start_turn(aid, dict(prompt="start"))
        tid = first["thread_id"]
        self.file.write_bytes(b"final\n")
        self.app.steer_or_stop(aid, tid, "stop")
        self.check_after(aid, tid, first["turn_id"])
        restarted = self._restart_acp(tid)
        adapter = restarted._adapter(aid)
        self.assertIsNone(adapter.get_thread(tid)["workspace_id"])
        self.assertEqual(len(restarted.checkpoints(aid, tid, "list")), 2)
        self.assertIn("+final", restarted.checkpoints(aid, tid, "diff", 2)["diff"])
        with patch.object(adapter, "list_workspaces", return_value=[]), self.assertRaises(AdapterError) as error:
            restarted.checkpoints(aid, tid, "restore", 1)
        self.assertEqual(error.exception.status, 404)
        self.assertTrue(restarted.checkpoints(aid, tid, "restore", 1)["ok"])
        self.assertEqual(self.file.read_bytes(), b"before\n")

    def test_claude_synchronous_write_during_dispatch_is_captured(self):
        aid = "claude-code"
        adapter = self.app._adapter(aid)
        spawn = adapter._spawn

        def edit(*args, **kwargs):
            self.file.write_bytes(b"final\n")
            return spawn(*args, **kwargs)

        with patch.object(adapter, "_spawn", edit):
            first = self.app.start_turn(aid, {"prompt": "start"})
        self.check_after(aid, first["thread_id"], first["turn_id"])
