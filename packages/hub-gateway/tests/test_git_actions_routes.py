from contextlib import ExitStack
from http.client import HTTPConnection
from ipaddress import ip_address
from pathlib import Path
from select import select
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

from hyperade_adapter_base import AdapterError
from hyperade_drop import is_plain_local
from hyperade_git_ops import Worktrees, commit_changes, stage_paths
from hyperade_git_ops.runner import _git_env
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_protocol import decode_json, encode_json

from test_checkpoint_routes import Adapter, GIT, IDLE, LOOPBACK
from test_hub_gateway import TOKEN, request, running

_ACTIONS = {
    "stage": {"paths": ["plain.txt"]}, "unstage": {"paths": "*"}, "discard": {"paths": ["plain.txt"]},
    "discard/undo": {"seq": 1},
    "commit": {"message": "test"}, "merge": {}, "merge/abort": {}, "push": {}, "pr": {"title": "test", "body": ""},
}


@unittest.skipUnless(GIT, "Git is required for the writable action routes")
class GitActionsRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        if not is_plain_local(self.root):
            # Some Windows test sandboxes deny the anchored Win32 directory
            # handle on an ancestor of TEMP. Keep the route fixture scoped to
            # its own temporary paths; git-ops still does real path validation.
            def fixture_local(path, *, file=False):
                path = Path(path)
                return path.resolve().is_relative_to(self.root) and (path.is_file() if file else path.is_dir())

            self.stack.enter_context(patch("hyperade_node_agent.app.is_plain_local", fixture_local))
            self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", return_value=TOKEN))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "plain.txt").write_bytes(b"base\n")
        self.git("init", "--template=", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("add", "--", "plain.txt")
        self.git("commit", "-m", "base")
        self.adapter = Adapter(self.repo)
        self.wid = self.adapter.workspace_id

    def git(self, *args):
        return subprocess.run([GIT, *args], cwd=self.repo, env=_git_env(), shell=False,
                              timeout=10, check=True, capture_output=True).stdout

    def node(self, *, embedded):
        app = NodeApp("node-git", data_dir=self.root / "node", adapters={self.adapter.id: self.adapter},
                      allowed_cidrs=LOOPBACK, embedded=embedded, drop_enabled=False, private_seed=bytes(range(32)))
        self.stack.callback(app.close)
        return app

    def hub(self, local, **options):
        hub = Gateway(data_dir=self.root / "hub", local_node=local, **options)
        self.stack.callback(hub.close)
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        self.base = f"/api/nodes/{hub.local_id}/agents/{self.adapter.id}"
        return hub

    def call(self, method, route, status, body=None, *, server=None, **kwargs):
        actual, _, raw = request((server or self.server).server_port, method, route, body=body, **kwargs)
        self.assertEqual(actual, status, raw)
        return decode_json(raw)

    def action(self, name, status=200, **options):
        return self.call("POST", f"{self.base}/git/{name}", status, {"workspace_id": self.wid} | options)

    def test_local_actions_demo_and_active_turn(self):
        app = self.node(embedded=True)
        hub = self.hub(EmbeddedNode(app))
        plain = self.repo / "plain.txt"
        plain.write_bytes(b"edit\n")
        self.assertEqual(self.action("stage", paths=["plain.txt"])["staged"], 1)
        self.assertEqual(self.action("unstage", paths="*")["unstaged"], 1)
        self.assertEqual(self.action("commit", 409, message="empty")["error"], "nothing_to_commit")
        self.assertEqual(self.action("discard", paths=["plain.txt"])["pre_discard_seq"], 1)
        self.assertEqual(plain.read_bytes(), b"base\n")
        self.assertEqual(self.action("stage", 403, paths=["../.env"])["error"], "forbidden")
        self.assertEqual(self.action("merge/abort", 409)["error"], "no_merge_in_progress")
        self.action("push", 400, force=True)
        with patch("hyperade_git_ops.push_branch", return_value={"pushed": True}) as push, patch(
                "hyperade_git_ops.create_pr", return_value={"number": 3}) as pr, patch(
                "hyperade_git_ops.pr_status", return_value={"available": True, "authenticated": True}):
            self.assertTrue(self.action("push")["pushed"])
            self.assertEqual(self.action("pr", title="Test", body="Body")["number"], 3)
            self.assertTrue(self.call("GET", f"{self.base}/git/pr/status?workspace_id={self.wid}", 200)["authenticated"])
            push.assert_called_once()
            pr.assert_called_once()

        self.adapter.finish_early = False
        self.call("POST", self.base + "/turns", 200, {"prompt": "hold", "workspace_id": self.wid})
        for action, fields in _ACTIONS.items():
            with self.subTest(action=action):
                self.assertEqual(self.action(action, 409, **fields)["error"], "thread_busy")
        # The merge target's active turn also blocks writes from a task tree.
        data = self.root / "managed"
        data.mkdir()
        task = Path(Worktrees(self.repo, data).create("route-busy")["path"])
        self.wid = self.adapter.list_workspaces.__self__.register(task, Path.is_dir)["id"]
        self.assertEqual(self.action("merge", 409)["error"], "thread_busy")
        self.assertEqual(self.action("merge/abort", 409)["error"], "thread_busy")

        hub.toggle_demo(True)
        self.base = f"/api/nodes/{next(iter(hub.simulated))}/agents/{self.adapter.id}"
        for action, fields in _ACTIONS.items():
            self.assertEqual(self.action(action, 403, **fields)["error"], "git_actions_disabled_in_demo")

    def test_remote_writes_blocked_before_any_cli_spawn(self):
        app = self.node(embedded=True)
        hub = self.hub(EmbeddedNode(app))
        tunnel_host = "mobile.example.test"
        tunnel = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, primary=self.server,
                                                                tunnel=(tunnel_host, Mock()))))
        server = self.stack.enter_context(running(NodeServer(app, port=0)))
        with patch("hyperade_git_ops.runner.subprocess.Popen") as spawn:
            for tail in ("push", "pr"):
                route = f"{self.base}/git/{tail}"
                body = {"workspace_id": self.wid} | _ACTIONS[tail]
                attempts = (
                    (self.server, {"Forwarded": "for=127.0.0.1"}, True),
                    (self.server, {"X-Forwarded-For": "127.0.0.1"}, True),
                    (self.server, {"Sec-CH-UA-Mobile": "?1"}, True),
                    (self.server, {}, False),
                    (tunnel, {"Host": tunnel_host, "Cf-Access-Jwt-Assertion": "synthetic"}, False),
                )
                for listener, headers, auth in attempts:
                    with self.subTest(tail=tail, headers=headers, auth=auth):
                        self.assertEqual(self.call("POST", route, 403, body, server=listener,
                                                   headers=headers, auth=auth)["error"], "git_remote_local_only")
                self.assertEqual(self.call("POST", f"/node/v1/agents/{self.adapter.id}/git/{tail}", 403, body,
                                           server=server, auth=False)["error"], "git_remote_local_only")
            # Model a borrowed tailnet listener once its ingress check has passed.
            with patch.object(self.server, "borrowed", True), patch.object(self.server, "verify_request", return_value=True), patch(
                    "hyperade_hub_gateway.server.Handler._ingress",
                    return_value=ip_address("127.0.0.1")):
                for tail in ("push", "pr"):
                    self.assertEqual(self.action(tail, 403, **_ACTIONS[tail])["error"], "git_remote_local_only")
            spawn.assert_not_called()

    def test_remote_denial_waits_for_whole_bounded_body_and_returns_json(self):
        app = self.node(embedded=True)
        self.hub(EmbeddedNode(app))
        server = self.stack.enter_context(running(NodeServer(app, port=0)))
        with patch("hyperade_git_ops.runner.subprocess.Popen") as spawn:
            for suffix in ("push", "pr"):
                for listener, base in ((self.server, self.base), (server, f"/node/v1/agents/{self.adapter.id}")):
                    with self.subTest(suffix=suffix, port=listener.server_port):
                        body = encode_json({"workspace_id": self.wid} | _ACTIONS[suffix]) + b" " * (128 << 10)
                        conn = HTTPConnection("127.0.0.1", listener.server_port, timeout=5)
                        try:
                            conn.putrequest("POST", f"{base}/git/{suffix}")
                            conn.putheader("Content-Type", "application/json")
                            conn.putheader("Content-Length", str(len(body)))
                            conn.putheader("Sec-CH-UA-Mobile", "?1")
                            conn.endheaders(body[:64])
                            # A reply here means the server may close with
                            # unread data and reset the connection on Windows.
                            self.assertFalse(select([conn.sock], [], [], 0.15)[0])
                            conn.send(body[64:])
                            with conn.getresponse() as response:
                                self.assertEqual(response.status, 403)
                                self.assertEqual(decode_json(response.read())["error"], "git_remote_local_only")
                        finally:
                            conn.close()
            spawn.assert_not_called()

    def test_discard_recovery_scopes_threadless_and_real_thread_checkpoints(self):
        self.hub(EmbeddedNode(self.node(embedded=True)))
        path = self.repo / "plain.txt"
        path.write_bytes(b"restore threadless edit\n")
        seq = self.action("discard", paths=["plain.txt"])["pre_discard_seq"]
        self.assertEqual(path.read_bytes(), b"base\n")
        self.action("discard/undo", 400, seq=True)
        restored = self.action("discard/undo", seq=seq)
        self.assertEqual(restored["restored_seq"], seq)
        self.assertGreater(restored["pre_restore_seq"], seq)
        self.assertEqual(path.read_bytes(), b"restore threadless edit\n")
        self.assertEqual(self.action("discard/undo", 404, seq=restored["pre_restore_seq"])["error"], "not_found")

        path.write_bytes(b"restore thread edit\n")
        receipt = self.action("discard", paths=["plain.txt"], thread_id=IDLE)
        thread_route = f"{self.base}/threads/{quote(IDLE, safe='')}/checkpoints"
        rows = self.call("GET", thread_route, 200)["checkpoints"]
        self.assertEqual([(r["seq"], r["kind"]) for r in rows], [(receipt["pre_discard_seq"], "pre_discard")])
        self.call("POST", f"{thread_route}/{receipt['pre_discard_seq']}/restore", 200, {})
        self.assertEqual(path.read_bytes(), b"restore thread edit\n")

    def test_paired_node_dispatch_conflict_details_and_backend_unavailable(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.stack.enter_context(patch(target, LOOPBACK))
        app = self.node(embedded=False)
        hub = self.hub(UnavailableNode(), discover=lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []})
        server = self.stack.enter_context(running(NodeServer(app, port=0)))
        self.call("POST", "/api/mesh/pair", 201, {"tailscale_ip": "127.0.0.1", "port": server.server_port,
                                                "code": app.issue_pairing_code().code})
        remote = hub.remote[app.node_id]
        remote.refresh_adapters()
        self.base = f"/api/nodes/{app.node_id}/agents/{self.adapter.id}"
        self.assertEqual(self.action("commit", 409, message="empty")["error"], "nothing_to_commit")
        path = self.repo / "plain.txt"
        path.write_bytes(b"peer edit\n")
        seq = self.action("discard", paths=["plain.txt"])["pre_discard_seq"]
        self.assertEqual(self.action("discard/undo", seq=seq)["restored_seq"], seq)
        self.assertEqual(path.read_bytes(), b"peer edit\n")
        self.action("discard", paths=["plain.txt"])
        (self.repo / ".gitattributes").write_bytes(b"*.bin filter=lfs\n")
        (self.repo / "x.bin").touch()
        self.assertEqual(self.action("stage", 409, paths=["x.bin"])["error"], "git_filter_unsupported")
        (self.repo / ".gitattributes").unlink()
        (self.repo / "x.bin").unlink()
        with patch("hyperade_node_agent.routes.worktree_backend", side_effect=AdapterError(
                503, "git_ops_unavailable", "fixture backend missing")):
            self.assertEqual(self.action("stage", 503, paths=["plain.txt"])["error"], "git_ops_unavailable")
        data = self.root / "managed"
        data.mkdir()
        task = Path(Worktrees(self.repo, data).create("route-conflict")["path"])
        self.wid = self.adapter.list_workspaces.__self__.register(task, Path.is_dir)["id"]
        for repo, content in ((self.repo, b"main\n"), (task, b"task\n")):
            (repo / "plain.txt").write_bytes(content)
            stage_paths(repo, ["plain.txt"])
            commit_changes(repo, "edit")
        self.assertEqual(self.action("merge", 409, target_branch="main"),
                         {"error": "merge_conflict", "conflicts": ["plain.txt"]})
        self.assertTrue(self.action("merge/abort")["aborted"])
        with patch("hyperade_git_ops.runner.subprocess.Popen") as spawn:
            for tail in ("push", "pr"):
                # Both the Hub and paired Node deny, even through a MAC'd
                # loopback peer request that bypasses the Hub's browser gate.
                args = {"workspace_id": self.wid} | _ACTIONS[tail]
                self.assertEqual(self.action(tail, 403, **_ACTIONS[tail])["error"], "git_remote_local_only")
                status, _, raw = remote.request("POST", f"/node/v1/agents/{self.adapter.id}/git/{tail}",
                                                 {"Content-Type": "application/json"}, encode_json(args))
                self.assertEqual((status, decode_json(raw)["error"]), (403, "git_remote_local_only"))
            spawn.assert_not_called()
