"""Git actions over the primary Hub, paired Node MAC and denied listeners."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
from threading import Event
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
import hyperade_git_ops as ops
from hyperade_node_agent import NodeServer
from test_hub_gateway import request, running
import test_worktree_routes as worktrees

LOCAL = worktrees.LOCAL + "/git/"
REMOTE = LOCAL.replace("/local/", "/peer/")
ACTIONS = ("stage", "unstage", "discard", "discard/undo", "commit", "merge", "merge/abort", "push", "pr")


@unittest.skipUnless(shutil.which("git"), "Git required")
class GitActionRoutes(unittest.TestCase):
    def setUp(self):
        self.fx = worktrees.WorktreeRoutes()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.call, self.repo, self.payload = self.fx.call, self.fx.repo, self.fx.payload
        self.file = self.repo / "file #1"
        config = self.fx.root / "identity"
        config.write_bytes(b"[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n")
        self.fx.stack.enter_context(patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1"))

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=self.repo,
                              env=env, check=True, capture_output=True, timeout=10, encoding="utf-8").stdout.strip()

    def pair(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.fx.stack.enter_context(patch(target, ("127.0.0.0/8",)))
        hub = self.fx.start()
        peer = self.fx.node("peer")
        server = self.fx.stack.enter_context(running(NodeServer(peer, port=0)))
        self.call("POST", "/api/mesh/pair", 201, dict(tailscale_ip="127.0.0.1", port=server.server_port,
                                                     code=peer.issue_pairing_code().code))
        hub.remote["peer"].refresh_adapters()
        return peer, server

    def post(self, action, status=200, base=LOCAL, **args):
        return self.call("POST", base + action, status, self.payload | args)

    def test_embedded_paths_stdin_discard_undo_and_pr(self):
        self.fx.start()
        self.file.write_bytes(b"to commit\n")
        (self.repo / ".env").write_bytes(b"excluded")
        self.post("stage", paths="*")
        self.assertEqual(self.git("ls-files"), self.file.name)
        self.post("unstage", paths=[self.file.name])
        self.assertEqual(self.git("ls-files"), "")
        self.post("stage", paths=[self.file.name])
        self.post("commit", message="-m\n\nsecond line")
        self.assertEqual(self.git("log", "-1", "--format=%B"), "-m\n\nsecond line")
        self.file.write_bytes(b"changed\n")
        extra = self.repo / "new"
        extra.write_bytes(b"new")
        result = self.post("discard", paths=[self.file.name, extra.name])
        self.assertEqual(result["pre_discard"]["kind"], "pre_discard")
        self.assertEqual(self.file.read_bytes(), b"to commit\n")
        self.assertFalse(extra.exists())
        self.post("discard/undo", checkpoint_id=result["checkpoint_id"])
        self.assertEqual((self.file.read_bytes(), extra.read_bytes()), (b"changed\n", b"new"))
        with patch.object(ops, "pr_status", return_value={"available": False, "authenticated": False}):
            self.assertFalse(self.call("GET", LOCAL + "pr/status", 200)["available"])
        pr = {"url": "https://github.com/example/project/pull/5", "number": 5}
        with patch.object(ops, "create_pr", return_value=pr) as create:
            self.assertEqual(self.post("pr", title="Title", body="text", draft=True, expected_branch="main"), pr)
            create.assert_called_once_with(self.repo, title="Title", body="text", draft=True, expected_branch="main")

    def test_contract_rejects_unknown_fields_paths_methods_and_unregistered_workspaces(self):
        self.fx.start()
        self.post("stage", 404, workspace_id=str(self.fx.root), paths="*")
        for action, args in (("stage", {}), ("unstage", dict(paths=[])), ("discard", dict(paths="*")),
                             ("commit", dict(message="字" * 3000)), ("merge", dict(target_branch="--abort")),
                             ("merge", {}), ("push", {}), ("pr", dict(title="x", body="ok")),
                             ("push", dict(force=True, expected_branch="main")),
                             ("push", dict(remote="--force-with-lease", expected_branch="main")),
                             ("push", dict(set_upstream="1", expected_branch="main")),
                             ("pr", dict(title="x", body="ok", draft=1, expected_branch="main")),
                             ("pr", dict(body="ok", expected_branch="main")), ("stage", dict(paths="*", check=False))):
            self.post(action, 400, **args)
        for path in ("../x", "C:/x", ".env", "sub/x.key", "nested/auth.json", "nul.txt", "dir/../a"):
            self.assertEqual(self.post("stage", 403, paths=[path])["error"], "unsafe_path")
        self.post("stage?paths=*", 400, paths="*")
        self.call("GET", LOCAL + "stage", 404)
        self.post("pr/status", 404)
        self.call("GET", LOCAL + "pr/status?foo=x", 400)
        self.call("POST", LOCAL + "commit", 401, self.payload, auth=False)
        self.call("POST", LOCAL + "pr", 415, b"not json", headers={"Content-Type": "text/plain"})
        self.call("POST", LOCAL + "pr", 400, b"[]", headers={"Content-Type": "application/json"})
        self.assertEqual(self.git("ls-files"), "")

    def test_paired_push_merge_conflict_abort_and_error_projection(self):
        peer, server = self.pair()
        direct = "/node/v1/agents/codex/git/push"
        self.assertEqual(request(server.server_port, "POST", direct, self.payload, auth=False)[0], 401)
        bare = self.fx.root / "remote.git"
        self.git("init", "--bare", "--template=", str(bare))
        self.git("remote", "add", "origin", str(bare))
        for action, args in (("push", {}), ("pr", dict(title="x", body="ok"))):
            self.assertEqual(self.post(action, 409, REMOTE, expected_branch="old", **args), {"error": "branch_changed"})
        self.post("push", base=REMOTE, set_upstream=True, expected_branch="main")
        self.assertEqual(self.git("rev-parse", "@{upstream}"), self.git("rev-parse", "HEAD"))
        self.file.write_bytes(b"source")
        self.post("stage", base=REMOTE, paths="*")
        self.post("commit", base=REMOTE, message="source")
        task = self.call("POST", worktrees.TREES.replace("/local/", "/peer/"), 201, self.payload | {"task_id": "work"})
        linked = Path(task["path"])
        (linked / self.file.name).write_bytes(b"task")
        self.post("stage", base=REMOTE, workspace_id=str(linked), paths="*")
        self.post("commit", base=REMOTE, workspace_id=str(linked), message="task")
        self.file.write_bytes(b"main")
        self.post("stage", base=REMOTE, paths="*")
        self.post("commit", base=REMOTE, message="main")
        merge = dict(workspace_id=str(linked), source_branch=task["branch"], target_branch="main")
        with peer._exclusive_workspace(self.repo):
            self.assertEqual(self.post("merge", 409, REMOTE, **merge)["error"], "thread_busy")
        for changed in (dict(target_branch="old"), dict(source_branch="hyperade/old")):
            self.assertEqual(self.post("merge", 409, REMOTE, **(merge | changed)), {"error": "branch_changed"})
        conflict = self.post("merge", 409, REMOTE, **merge)
        self.assertEqual(conflict, {"error": "merge_conflict", "conflicts": [self.file.name]})
        summary = self.call("GET", REMOTE + "summary" + self.fx.query, 200)
        self.assertTrue(summary["merging"])
        self.assertEqual(summary["merge_source"], task["branch"])
        self.post("merge/abort", 400, REMOTE)
        stale = self.post("merge/abort", 403, REMOTE, source_branch="hyperade/old")
        self.assertEqual(stale["error"], "merge_not_owned")
        self.assertEqual(self.call("GET", REMOTE + "summary" + self.fx.query, 200)["merge_source"], task["branch"])
        with peer._exclusive_workspace(linked):
            self.assertEqual(self.post("merge/abort", 409, REMOTE, source_branch=task["branch"])["error"], "thread_busy")
        self.post("merge/abort", base=REMOTE, workspace_id=str(linked), source_branch=task["branch"])
        self.assertFalse(self.call("GET", REMOTE + "summary" + self.fx.query, 200)["merging"])
        self.assertEqual(self.file.read_bytes(), b"main")
        with patch.object(ops, "push", side_effect=ops.GitOpError(409, "git_auth_required", "private")):
            self.assertEqual(self.post("push", 409, REMOTE, expected_branch="main"), {"error": "git_auth_required"})
        with patch.object(ops, "pr_status", return_value={"available": False, "authenticated": False}):
            self.assertFalse(self.call("GET", REMOTE + "pr/status" + self.fx.query, 200)["available"])
        with patch.object(server, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                patch.object(peer, "git_action") as execute:
            for action in ACTIONS:
                self.post(action, 403, REMOTE, body="x" * 131072)
            client = self.fx.primary.gateway.remote["peer"]
            self.assertEqual(client.request("POST", direct, {}, b"not-json")[0], 403)
            execute.assert_not_called()

    def test_tunnel_borrowed_forwarded_mobile_and_demo_never_dispatch(self):
        hub = self.fx.start()
        primary = self.fx.primary
        tunnel = self.fx.stack.enter_context(running(primary.tunnel_listener(0, "phone.example.test", Mock())))
        headers = {"Host": tunnel.tunnel_host, "Cf-Access-Jwt-Assertion": "test"}
        large = dict(self.payload, title="Title", body="p" * 300000)
        invalid = b"[" * 300000
        with patch.object(hub.local, "request") as dispatch:
            self.call("POST", LOCAL + "push", 401, invalid, auth=False)
            self.call("POST", LOCAL + "push", 403, invalid, headers={"User-Agent": "iPhone"})
            self.assertEqual(request(tunnel.server_port, "POST", LOCAL + "push", invalid, headers, auth=False)[0], 403)
            for action in ACTIONS:
                status, _, raw = request(tunnel.server_port, "POST", LOCAL + action, large, headers, auth=False)
                self.assertEqual((status, json.loads(raw)["error"]), (403, "git_actions_local_only"))
            for fields in ({"Forwarded": "for=127.0.0.1"}, {"Sec-CH-UA-Mobile": "?1"}, {"User-Agent": "iPhone"},
                           {"Cf-Connecting-Ip": "127.0.0.1"}, {"X-Forwarded-For": "127.0.0.1"}):
                self.call("POST", LOCAL + "push", 403, self.payload, headers=fields)
            with patch.object(primary, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                    patch("hyperade_hub_gateway.server.tailnet_ipv4"):
                for action in ACTIONS:
                    self.call("POST", LOCAL + action, 403, large)
                self.call("POST", LOCAL + "pr", 403, b"[]", headers={"Content-Type": "application/json"})
                self.call("POST", LOCAL + "pr", 403, invalid, headers={"Content-Type": "text/plain"})
            dispatch.assert_not_called()
        self.call("POST", "/api/demo/toggle", 200, dict(enabled=True))
        with patch.object(ops, "pr_status") as probe, patch("subprocess.Popen", side_effect=AssertionError("Git in demo")):
            demo = LOCAL.replace("/local/", "/workstation-1/")
            for action in ACTIONS:
                self.post(action, 403, demo)
            self.call("POST", demo + "push", 403, invalid)
            self.call("GET", demo + "pr/status", 403)
            probe.assert_not_called()

    def test_nested_worktree_merge_claims_parent_and_child_atomically(self):
        app = self.fx.start().local.app
        with patch.object(app, "data_dir", self.repo / "node-data"):
            task = self.call("POST", worktrees.TREES, 201, self.payload | {"task_id": "nested"})
            linked = Path(task["path"])
            self.assertTrue(linked.is_relative_to(self.repo))
            (linked / "new").write_bytes(b"task")
            self.post("stage", workspace_id=str(linked), paths=["new"])
            self.post("commit", workspace_id=str(linked), message="task")
            with app._exclusive_workspace(linked):
                self.assertEqual(self.post("merge", 409, workspace_id=str(linked), target_branch="main")["error"],
                                 "thread_busy")
                self.assertEqual(app._checkpoint_writes, {linked})
            with app._exclusive_workspaces((linked, self.repo, linked)):
                self.assertEqual(app._checkpoint_writes, {self.repo})
            self.post("merge", workspace_id=str(linked), target_branch="main")
            self.assertFalse(app._checkpoint_writes)
            self.assertEqual((self.repo / "new").read_bytes(), b"task")

    def test_codex_without_binding_and_git_writes_exclude_each_other_during_dispatch(self):
        app = self.fx.start().local.app
        adapter = app._adapter("codex")
        adapter.thread_key = lambda tid: tid
        with app._exclusive_workspace(self.repo):
            with self.assertRaises(AdapterError) as busy:
                app.start_turn("codex", dict(prompt="implicit"))
            self.assertEqual(busy.exception.code, "thread_busy")
            adapter.start_turn.assert_not_called()
        entered, release = Event(), Event()

        def start(_req):
            entered.set()
            release.wait(5)
            return dict(thread_id="implicit", turn_id="active")

        adapter.start_turn.side_effect = start
        adapter.get_thread.return_value = dict(running=True, workspace_id=str(self.repo))
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(app.start_turn, "codex", dict(prompt="implicit"))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.post("discard", 409, paths=["new"])["error"], "thread_busy")
            finally:
                release.set()
            pending.result()
        self.assertEqual(self.post("stage", 409, paths="*")["error"], "thread_busy")
        adapter.get_thread.return_value["running"] = False
        self.post("stage", paths="*")

    def test_exclusive_lease_rejects_concurrent_turns_and_keeps_other_stop_responsive(self):
        app = self.fx.start().local.app
        adapter = app._adapter("codex")
        adapter.thread_key = lambda tid: tid
        adapter.start_turn.return_value = dict(thread_id="active", turn_id="first")
        adapter.get_thread.return_value = dict(running=True, id="active", workspace_id=str(self.repo))
        app.start_turn("codex", dict(self.payload, prompt="start"))
        self.assertEqual(self.post("stage", 409, paths="*")["error"], "thread_busy")
        other = self.fx.root / "other"
        other.mkdir()
        adapter.register_workspace(other, Path.is_dir)
        adapter.steer_or_stop.return_value = {"ok": True}
        entered, release = Event(), Event()

        def slow(*args, **kwargs):
            entered.set()
            release.wait(5)
            return {"ok": True}

        with patch.object(ops, "push", slow), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(app.git_action, "codex", str(other), "push")
            try:
                self.assertTrue(entered.wait(2))
                stop = pool.submit(app.steer_or_stop, "codex", "active", "stop")
                self.assertTrue(stop.result(timeout=1)["ok"])
                with self.assertRaises(AdapterError) as busy:
                    app.start_turn("codex", dict(workspace_id=str(other), prompt="start"))
                self.assertEqual(busy.exception.code, "thread_busy")
                self.assertFalse(pending.done())
            finally:
                release.set()
            self.assertTrue(pending.result()["ok"])
