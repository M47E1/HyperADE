import os
from contextlib import ExitStack
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_git_ops.runner import _git_env
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_protocol import decode_json

from test_hub_gateway import TOKEN, request, running

_GIT = shutil.which("git.exe" if os.name == "nt" else "git")
_LOOPBACK = ("127.0.0.0/8",)


class _Adapter:
    id, display_name, capabilities = "codex", "Test adapter", {"workspaces": True}

    def __init__(self, repo):
        self.catalog = WorkspaceCatalog()
        self.list_workspaces = self.catalog.list
        self.register_workspace = self.catalog.register
        self.register_workspace(repo, Path.is_dir)

    def health(self):
        return {"online": True}

    def close(self):
        pass

    def stream_events(self, **_):
        return iter(())


@unittest.skipUnless(_GIT, "Git is required for the worktree route tests")
class WorktreeRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.repo = self.root / "repo with spaces"
        self.repo.mkdir()
        self.git("init", "--template=", "-b", "main")
        self.git("-c", "user.name=Route Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
        self.query = "?" + urlencode({"workspace_id": str(self.repo)})

    def git(self, *args):
        return subprocess.run([_GIT, *args], cwd=self.repo, env=_git_env(), shell=False,
                              timeout=10, check=True, capture_output=True).stdout

    def host(self, name, *, embedded=False):
        app = NodeApp(name, data_dir=self.root / name, adapters={"codex": _Adapter(self.repo)},
                      allowed_cidrs=_LOOPBACK, embedded=embedded, drop_enabled=False)
        self.stack.callback(app.close)
        return app

    def hub(self, local, **kwargs):
        hub = Gateway(data_dir=self.root / "hub", local_node=local, **kwargs)
        self.stack.callback(hub.close)
        server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        return hub, server

    def call(self, server, method, route, expect, **kwargs):
        status, _, body = request(server.server_port, method, route, **kwargs)
        self.assertEqual(status, expect, body)
        return decode_json(body)

    def test_embedded_create_register_restore_list_clean_delete_and_demo(self):
        app = self.host("local-test", embedded=True)
        hub, server = self.hub(EmbeddedNode(app))
        base = f"/api/nodes/{hub.local_id}/agents/codex/"
        route = base + "worktrees"
        self.call(server, "POST", route, 401, body={"workspace_id": str(self.repo)}, auth=False)
        self.call(server, "DELETE", base + "workspaces", 404)
        self.call(server, "POST", route, 400, body={"workspace_id": str(self.repo), "task_id": None})
        created = self.call(server, "POST", route, 201, body={"workspace_id": str(self.repo), "task_id": "task"})
        path = Path(created["path"])
        self.assertEqual(created["workspace_id"], str(path))
        workspace_ids = [row["id"] for row in self.call(server, "GET", base + "workspaces", 200)]
        self.assertIn(str(path), workspace_ids)
        restored = self.host("local-test", embedded=True)
        self.assertIn(str(path), [row["id"] for row in restored.list_workspaces("codex")])
        restored.close()
        rows = self.call(server, "GET", route + self.query, 200)["worktrees"]
        self.assertEqual([(r["branch"], r["workspace_id"], r["dirty_count"]) for r in rows],
                         [("main", str(self.repo), 0), ("hyperade/task", str(path), 0)])
        self.call(server, "DELETE", route + "/main" + self.query + "&force=1", 403)
        self.call(server, "DELETE", route + "/task" + self.query + "&delete_branch=1", 200)
        self.assertFalse(path.exists())
        path.mkdir()  # an unrelated directory at the old location is not re-authorized
        self.assertNotIn(str(path), [row["id"] for row in self.call(server, "GET", base + "workspaces", 200)])
        hub.toggle_demo(True)
        demo = f"/api/nodes/{next(iter(hub.simulated))}/agents/codex/worktrees"
        for method, target, body in (("POST", demo, {"workspace_id": str(self.repo)}),
                                     ("DELETE", demo + "/task" + self.query, None)):
            error = self.call(server, method, target, 409, body=body)
            self.assertEqual(error["error"], "worktrees_disabled_in_demo")

    def test_paired_remote_dirty_paths_and_force_blocked_on_tunnel(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.stack.enter_context(patch(target, _LOOPBACK))
        discovery = lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []}
        hub, server = self.hub(UnavailableNode(), discover=discovery)
        app = self.host("remote")
        node_server = self.stack.enter_context(running(NodeServer(app, port=0)))
        self.call(server, "POST", "/api/mesh/pair", 201, body={"tailscale_ip": "127.0.0.1",
                  "port": node_server.server_port, "code": app.issue_pairing_code().code})
        hub.remote["remote"].refresh_adapters()
        route = "/api/nodes/remote/agents/codex/worktrees"
        payload = {"workspace_id": str(self.repo), "task_id": "paired"}
        self.call(node_server, "POST", "/node/v1/agents/codex/worktrees", 401, body=payload, auth=False)
        forbidden = "/node/v1/agents/codex/worktrees/paired" + self.query
        self.call(node_server, "DELETE", forbidden + "&force=1", 401, auth=False)
        row = self.call(server, "POST", route, 201, body=payload)
        path = Path(row["path"])
        self.assertEqual(path.parent.parent, app.data_dir / "worktrees")
        (path / "draft.txt").touch()
        listed = self.call(server, "GET", route + self.query, 200)["worktrees"]
        self.assertTrue(listed[1]["dirty"])
        deletion = route + "/paired" + self.query
        error = self.call(server, "DELETE", deletion, 409)
        self.assertEqual((error["error"], error["dirty_paths"]), ("dirty_worktree", ["draft.txt"]))
        tunnel = self.stack.enter_context(running(server.tunnel_listener(
            0, "hyperade.example.invalid", SimpleNamespace(verify_exp=lambda _: time() + 60, clock=time))))
        self.call(tunnel, "DELETE", deletion, 409, auth=False, headers={"Host": tunnel.tunnel_host})
        self.call(tunnel, "DELETE", deletion + "&%66orce=%31", 403, auth=False, headers={"Host": tunnel.tunnel_host})
        self.call(server, "DELETE", deletion + "&force=1", 403, headers={"Sec-CH-UA-Mobile": "?1"})
        self.assertTrue(path.is_dir())
        receipt = self.call(server, "DELETE", deletion + "&force=1&delete_branch=1", 200)
        self.assertTrue(receipt["branch_deleted"])
        self.assertFalse(path.exists())
