from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.parse import quote

from hyperade_adapter_base import AdapterError, EventHub
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_git_ops import GitOpError, create_checkpoint
from hyperade_git_ops.runner import _git_env
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_protocol import decode_json, validate_agent_event

from test_hub_gateway import TOKEN, request, running

GIT = shutil.which("git.exe" if os.name == "nt" else "git")
LOOPBACK = ("127.0.0.0/8",)
THREAD = "session/nested"
IDLE = "idle/session"


class Adapter:
    id, display_name, capabilities = "pi-rpc", "Checkpoint Test", {"workspaces": True}

    def __init__(self, repo):
        self.repo = repo
        catalog = WorkspaceCatalog()
        self.workspace_id = catalog.register(repo, Path.is_dir)["id"]
        self.list_workspaces = catalog.list
        self.events = EventHub("test", self.id)
        self.stream_events = self.events.stream
        self.turns, self.active, self.finish_early = 0, False, True

    def health(self):
        return {"online": True}

    def close(self):
        self.events.close()

    def get_thread(self, tid):
        if tid == IDLE:
            return {"id": tid, "workspace_id": self.workspace_id, "running": False, "messages": []}
        if tid != THREAD or not self.turns:
            raise AdapterError(404, "not_found", "Unknown test thread")
        return {"id": tid, "workspace_id": self.workspace_id, "running": self.active, "messages": []}

    def start_turn(self, req):
        self.turns += 1
        self.active = True
        (self.repo / "plain.txt").write_bytes(f"turn {self.turns}\n".encode())
        if self.finish_early:
            (self.repo / "config.txt").write_bytes(b'ACCESS_TOKEN="private-fixture-marker"\n')
            (self.repo / "binary.dat").write_bytes(b"\0binary-fixture-marker")
            (self.repo / "big.txt").write_bytes(b"long " * 60000)
            self.finish()
        return {"thread_id": THREAD, "turn_id": str(self.turns), "status": "running"}

    def finish(self, event_type="turn.completed"):
        self.active = False
        self.events.publish(event_type, {"turn_id": str(self.turns)}, thread_id=THREAD)


class AcpRestartAdapter(Adapter):
    id = "agy-acp"

    def __init__(self, repo):
        super().__init__(repo)
        self.finish_early = False
        self.restarting, self.resume = Event(), Event()

    def steer_or_stop(self, thread_id, action, text=""):
        if thread_id != THREAD or action != "steer" or not self.active:
            raise AdapterError(400, "invalid_request", "Expected a running ACP turn")
        self.finish()
        self.restarting.set()
        if not self.resume.wait(5):
            raise AdapterError(504, "timed_out", "Synthetic ACP restart did not resume")
        self.turns += 1
        self.active = True
        # Deliberately delay turn.started until after the restart receipt to
        # exercise both sides of the event/receipt race.
        return {"mode": "restart", "thread_id": THREAD, "turn_id": str(self.turns)}


@unittest.skipUnless(GIT, "Git is required for the checkpoint route tests")
class CheckpointRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "plain.txt").write_bytes(b"base\n")
        (self.repo / ".gitignore").write_bytes(b".env\n")
        self.git("init", "--template=", "-b", "main")
        self.git("add", "--", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
        (self.repo / ".env").write_bytes(b"never expose or replace")
        self.adapter = Adapter(self.repo)

    def git(self, *args):
        return subprocess.run([GIT, *args], cwd=self.repo, env=_git_env(), shell=False,
                              timeout=10, check=True, capture_output=True).stdout

    def host(self, *, embedded):
        app = NodeApp("node-test", data_dir=self.root / "node", adapters={self.adapter.id: self.adapter},
                      allowed_cidrs=LOOPBACK, embedded=embedded, drop_enabled=False, private_seed=bytes(range(32)))
        self.stack.callback(app.close)
        return app

    def hub(self, local, **kwargs):
        hub = Gateway(data_dir=self.root / "hub", local_node=local, **kwargs)
        self.stack.callback(hub.close)
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        return hub

    def call(self, method, route, status, body=None, **kwargs):
        actual, _, raw = request(self.server.server_port, method, route, body=body, **kwargs)
        self.assertEqual(actual, status, raw)
        return decode_json(raw)

    def agent_path(self, node):
        return f"/api/nodes/{node}/agents/{self.adapter.id}"

    def events(self, app, expected):
        ends = monotonic() + 10
        # The node replay window can be read without blocking on the next event.
        while monotonic() < ends:
            with app.events._condition:
                ready = app.events._seq
            if ready >= expected:
                stream = app.stream_events()
                try:
                    return [validate_agent_event(next(stream).to_dict()) for _ in range(ready)]
                finally:
                    stream.close()
            sleep(0.02)
        self.fail("Checkpoint event did not arrive")

    def test_embedded_terminal_events_redacted_diff_restore_and_demo(self):
        app = self.host(embedded=True)
        hub = self.hub(EmbeddedNode(app))
        base = self.agent_path(hub.local_id)
        route = f"{base}/threads/{quote(THREAD, safe='')}/checkpoints"
        receipt = self.call("POST", base + "/turns", 200,
                            {"prompt": "edit files", "workspace_id": self.adapter.workspace_id})
        events = self.events(app, 2)
        self.assertEqual([event["type"] for event in events], ["turn.completed", "turn.checkpoint"])
        self.assertEqual(events[-1]["thread_id"], THREAD)
        self.assertEqual(events[-1]["payload"], {"turn_id": receipt["turn_id"], "checkpoint_seq": 2})
        rows = self.call("GET", route, 200)["checkpoints"]
        self.assertEqual([(r["seq"], r["kind"], r["turn_id"]) for r in rows], [(1, "before", "1"), (2, "after", "1")])
        self.assertEqual((rows[-1]["files_changed"], rows[-1]["additions"], rows[-1]["deletions"]), (4, 3, 1))
        diff = self.call("GET", route + "/2/diff", 200)
        self.assertEqual(diff["previous_seq"], 1)
        self.assertIn("+turn 1", diff["diff"])
        self.assertNotIn("fixture-marker", str(diff))
        self.assertNotIn("never expose", str(diff))
        files = {f["path"]: f for f in diff["files"]}
        self.assertTrue(files["config.txt"]["redacted"])
        self.assertTrue(files["binary.dat"]["binary"])
        self.assertTrue(files["big.txt"]["truncated"])
        for path in ("/0/diff", "/-1/diff", "/x/diff"):
            self.call("GET", route + path, 400)
        self.call("POST", route + "/1/restore", 401, auth=False)
        self.call("POST", route + "/1/restore", 400, {"force": True})
        self.call("GET", route + "/123/diff", 404)
        self.call("DELETE", route + "/1/restore", 404)
        # An existing thread starts from the latest identical tree, not a second baseline.
        self.adapter.finish_early = False
        self.call("POST", base + "/turns", 200, {"prompt": "second", "thread_id": THREAD})
        self.call("POST", route + "/1/restore", 409)
        self.adapter.finish("turn.failed")
        events = self.events(app, 4)
        self.assertEqual([event["type"] for event in events[-2:]], ["turn.failed", "turn.checkpoint"])
        self.assertEqual(events[-1]["payload"], {"turn_id": "2", "checkpoint_seq": 3})
        self.assertEqual(self.call("GET", route, 200)["checkpoints"][-1]["files_changed"], 1)
        restore = self.call("POST", route + "/1/restore", 200, {})
        self.assertEqual((restore["restored_seq"], restore["pre_restore_seq"]), (1, 4))
        self.assertEqual((self.repo / "plain.txt").read_bytes(), b"base\n")
        self.assertEqual((self.repo / ".env").read_bytes(), b"never expose or replace")
        self.assertFalse((self.repo / "config.txt").exists())
        hub.toggle_demo(True)
        demo_route = next(iter(hub.simulated))
        self.assertEqual(self.call("POST", route.replace(hub.local_id, demo_route) + "/1/restore", 403)["error"],
                         "checkpoints_disabled_in_demo")

    def test_remote_routes_and_optional_backend(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.stack.enter_context(patch(target, LOOPBACK))
        discovery = lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []}
        app = self.host(embedded=False)
        hub = self.hub(UnavailableNode(), discover=discovery)
        node = self.stack.enter_context(running(NodeServer(app, port=0)))
        self.call("POST", "/api/mesh/pair", 201, {"tailscale_ip": "127.0.0.1", "port": node.server_port,
                                                "code": app.issue_pairing_code().code})
        hub.remote[app.node_id].refresh_adapters()
        base = self.agent_path(app.node_id)
        route = f"{base}/threads/{quote(THREAD, safe='')}/checkpoints"
        self.call("POST", base + "/turns", 200, {"prompt": "edit", "workspace_id": self.adapter.workspace_id})
        self.events(app, 2)
        direct = route.replace(f"/api/nodes/{app.node_id}", "/node/v1")
        self.assertEqual(request(node.server_port, "GET", direct, auth=False)[0], 401)
        self.assertEqual(len(self.call("GET", route, 200)["checkpoints"]), 2)
        self.assertIn("+turn 1", self.call("GET", route + "/2/diff", 200)["diff"])
        with patch("hyperade_node_agent.routes.worktree_backend", side_effect=AdapterError(
                503, "git_ops_unavailable", "Checkpoint support is not installed")):
            for method, tail in (("GET", ""), ("GET", "/2/diff"), ("POST", "/1/restore")):
                self.assertEqual(self.call(method, route + tail, 503)["error"], "git_ops_unavailable")
        self.assertEqual(self.call("POST", route + "/1/restore", 200)["files_restored"], 1)

    def test_acp_restart_blocks_restore_on_another_thread_during_and_after_handoff(self):
        self.adapter = AcpRestartAdapter(self.repo)
        self.stack.callback(self.adapter.resume.set)
        app = self.host(embedded=True)
        hub = self.hub(EmbeddedNode(app))
        base = self.agent_path(hub.local_id)
        idle_route = f"{base}/threads/{quote(IDLE, safe='')}/checkpoints/1/restore"
        create_checkpoint(self.repo, IDLE, "idle-turn", "before")
        self.call("POST", base + "/turns", 200, {"prompt": "start", "workspace_id": self.adapter.workspace_id})
        # Model the ACP lifecycle started event on the first turn.
        self.adapter.events.publish("turn.started", {"turn_id": "1"}, thread_id=THREAD)
        request_result = []
        steer = Thread(target=lambda: request_result.append(request(
            self.server.server_port, "POST", f"{base}/threads/{quote(THREAD, safe='')}/steer", body={"text": "steer"})))
        steer.start()
        try:
            self.assertTrue(self.adapter.restarting.wait(3))
            self.assertEqual(self.call("POST", idle_route, 409)["error"], "thread_busy")
        finally:
            self.adapter.resume.set()
            steer.join(6)
        self.assertFalse(steer.is_alive())
        self.assertEqual(request_result[0][0], 200, request_result)
        self.assertEqual(self.call("POST", idle_route, 409)["error"], "thread_busy")
        self.adapter.events.publish("turn.started", {"turn_id": "2"}, thread_id=THREAD)
        self.adapter.finish()

        def restore_when_idle():
            end = monotonic() + 5
            while monotonic() < end:
                status, _, raw = request(self.server.server_port, "POST", idle_route)
                if status == 200:
                    self.assertEqual(decode_json(raw)["restored_seq"], 1)
                    return
                self.assertEqual(status, 409, raw)
                sleep(0.02)
            self.fail("Restore stayed blocked after the ACP turn completed")

        restore_when_idle()
        # No NodeApp receipt for this turn: lifecycle events alone must still
        # register and release shared workspace activity.
        self.adapter.turns += 1
        self.adapter.active = True
        with app.events._condition:
            expected = app.events._seq + 1
        self.adapter.events.publish("turn.started", {"turn_id": "3"}, thread_id=THREAD)
        self.events(app, expected)
        self.assertEqual(self.call("POST", idle_route, 409)["error"], "thread_busy")
        self.adapter.finish()
        restore_when_idle()

    def test_failed_start_publishes_no_baseline_and_success_uses_real_turn_id(self):
        app = self.host(embedded=True)
        hub = self.hub(EmbeddedNode(app))
        base = self.agent_path(hub.local_id)
        route = f"{base}/threads/{quote(THREAD, safe='')}/checkpoints"
        self.call("POST", base + "/turns", 200, {"prompt": "first", "workspace_id": self.adapter.workspace_id})
        self.events(app, 2)
        before = self.call("GET", route, 200)["checkpoints"]
        (self.repo / "plain.txt").write_bytes(b"user changed before retry\n")
        payload = {"prompt": "resume", "thread_id": THREAD, "request_id": "not-the-turn-id"}
        with patch.object(self.adapter, "start_turn", side_effect=AdapterError(409, "thread_busy", "Rejected")):
            self.call("POST", base + "/turns", 409, payload)
        self.assertEqual(self.call("GET", route, 200)["checkpoints"], before)
        receipt = self.call("POST", base + "/turns", 200, payload)
        baseline = self.call("GET", route, 200)["checkpoints"][len(before)]
        self.assertEqual((baseline["kind"], baseline["turn_id"]), ("before", receipt["turn_id"]))

    def test_after_git_work_does_not_block_relay_and_pre_snapshot_has_short_budget(self):
        from hyperade_git_ops import snapshot_tree
        app = self.host(embedded=True)
        hub = self.hub(EmbeddedNode(app))
        base = self.agent_path(hub.local_id)
        release, entered = Event(), Event()
        self.stack.callback(release.set)

        def delayed(*args, **kwargs):
            if args[3] == "after":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("Worker release timed out")
            return create_checkpoint(*args, **kwargs)

        with patch("hyperade_git_ops.create_checkpoint", side_effect=delayed), patch(
                "hyperade_git_ops.snapshot_tree", wraps=snapshot_tree) as snapshot:
            self.call("POST", base + "/turns", 200, {"prompt": "edit", "workspace_id": self.adapter.workspace_id})
            self.assertLessEqual(snapshot.call_args.kwargs["timeout"], 5)
            self.assertTrue(entered.wait(2))
            try:
                self.adapter.events.publish("thread.updated", {"running": False}, thread_id=THREAD)
                kinds = [event["type"] for event in self.events(app, 2)]
                self.assertEqual(kinds, ["turn.completed", "thread.updated"])
            finally:
                release.set()
            self.assertEqual(self.events(app, 3)[-1]["type"], "turn.checkpoint")
        with patch("hyperade_git_ops.snapshot_tree", side_effect=GitOpError(504, "git_timeout", "Fixture timeout")):
            self.call("POST", base + "/turns", 200, {"prompt": "fallback", "thread_id": THREAD})
