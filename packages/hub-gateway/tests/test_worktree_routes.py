from contextlib import ExitStack
from ipaddress import ip_address
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from hyperade_adapter_base import AdapterError, EventHub
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_hub_gateway.auth_tiers import check_turn_execution_policy
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_node_agent import NodeApp, NodeServer
from test_hub_gateway import TOKEN, request, running

LOCAL = "/api/nodes/local/agents/codex"
TREES = LOCAL + "/worktrees"
FIXTURES = Path(__file__).parents[2] / "protocol/fixtures"
POLICY = json.loads((FIXTURES / "execution_policy.json").read_text("utf-8"))


class TurnPolicyTests(unittest.TestCase):
    def test_contract_guards_require_positive_evidence(self):
        spec = POLICY
        facts = dict(direct_loopback_owner=True, is_local_embedded=True, is_managed_worktree=True,
                     adapter_meta=spec["adapters"]["codex"])
        for policy in spec["policies"]:
            self.assertEqual(check_turn_execution_policy(policy, **facts), (policy, "enforced"))
        self.assertEqual(check_turn_execution_policy("default", **dict(facts, adapter_meta={})),
                         ("default", "prompt_only"))
        for policy, change, code in (
            ("full_access", {"direct_loopback_owner": 1}, "owner_loopback_required"),
            ("full_access", {"is_local_embedded": False}, "owner_loopback_required"),
            ("full_access", {"adapter_meta": spec["adapters"]["experimental_acp"]}, "unsupported_policy"),
            ("workspace_auto", {"is_managed_worktree": None}, "worktree_required_for_auto"),
        ):
            with self.assertRaises(AdapterError) as caught:
                check_turn_execution_policy(policy, **(facts | change))
            self.assertEqual(dict(status=caught.exception.status, code=caught.exception.code), spec["error_codes"][code])


@unittest.skipUnless(shutil.which("git"), "Git required")
class WorktreeRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        # Disposable identities: exercise real session MACs without a private key store.
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", return_value=os.urandom(32).hex()))
        # Isolate the Drop directory-handle dependency. Only real directories in this
        # fixture qualify; Git Ops runs its own path and ownership checks unmodified.
        self.stack.enter_context(patch("hyperade_node_agent.app.is_plain_local",
                                       lambda p: self.root in p.parents and p.is_dir() and p.resolve() == p))
        self.repo = self.root / "project #1"
        self.repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        for args in (("init", "--template=", "-b", "main"), ("commit", "--allow-empty", "-m", "base")):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                           cwd=self.repo, env=env, capture_output=True, check=True, timeout=10)
        self.payload = {"workspace_id": str(self.repo)}
        self.query = "?" + urlencode(self.payload)

    def adapter(self, name, aid="codex"):
        catalog = WorkspaceCatalog()
        catalog.register(self.repo, Path.is_dir)
        adapter = Mock(id=aid, display_name=aid, capabilities={"workspaces": True})
        adapter.policy_support = POLICY["adapters"][aid]["policy_support"]
        adapter.health.return_value = {"online": True}
        adapter.list_workspaces, adapter.register_workspace = catalog.list, catalog.register
        adapter.unregister_workspace = catalog.unregister
        events = EventHub(name, aid)
        adapter.stream_events, adapter.close = events.stream, events.close
        return adapter

    def node(self, name):
        return NodeApp(name, data_dir=self.root / name, private_seed=os.urandom(32), drop_enabled=False,
                       adapters={"codex": self.adapter(name)}, auto_probe=False,
                       allowed_cidrs=("127.0.0.0/8",), embedded=name == "local")

    def start(self, demo=False):
        hub = Gateway(data_dir=self.root / "hub", demo=demo,
                      local_node=None if demo else EmbeddedNode(self.node("local")),
                      discover=lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []})
        self.primary = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        self.port = self.primary.server_port
        return hub

    def call(self, method, target, status, body=None, **kwargs):
        actual, _, raw = request(self.port, method, target, body, **kwargs)
        self.assertEqual(actual, status, raw)
        return json.loads(raw)

    def test_turn_policy_ingress_matrix(self):
        hub = self.start()
        self.assertEqual(hub.route_node("POST", TREES + "/prune", ""),
                         (hub.local, "/node/v1/agents/codex/worktrees/prune"))
        tunnel = self.stack.enter_context(running(self.primary.tunnel_listener(0, "mobile.example.test", Mock())))
        body = {"execution_policy": "full_access", "prompt": "review"}
        target = LOCAL + "/turns"
        denied = "owner_loopback_required"
        self.assertTrue(self.call("GET", "/api/mesh/state", 200)["can_full_access"])
        with patch.object(hub.local, "request") as dispatch:
            for headers in ({"Sec-CH-UA-Mobile": "?1"}, {"User-Agent": "Mobile Safari"},
                            {"Authorization": "Bearer test"}, {"Forwarded": "for=127.0.0.1"}):
                self.assertFalse(self.call("GET", "/api/mesh/state", 200, headers=headers)["can_full_access"])
                self.assertEqual(self.call("POST", target, 403, body, headers=headers)["error"], denied)
            with patch.object(Handler, "_ingress", return_value=ip_address("100.64.0.2")):
                self.assertEqual(self.call("POST", target, 403, body)["error"], denied)
            with patch.object(self.primary, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                    patch("hyperade_hub_gateway.server.tailnet_ipv4"):
                self.assertEqual(self.call("POST", target, 403, body)["error"], denied)
            status, _, raw = request(tunnel.server_port, "POST", target, body, {"Host": tunnel.tunnel_host})
            self.assertEqual((status, json.loads(raw)["error"]), (403, denied))
            for value in ("bogus", None, []):
                self.assertEqual(self.call("POST", target, 400, dict(body, execution_policy=value))["error"],
                                 "unsupported_policy")
            hub.local.app._health["codex"]["policy_support"] = {"full_access": "unsupported"}
            self.assertEqual(self.call("POST", target, 400, body)["error"], "unsupported_policy")
            dispatch.assert_not_called()

    def test_turn_policy_worktree_binding_receipt_and_default(self):
        hub = self.start()
        app = hub.local.app
        self.check_policy_support("local")
        tree = self.call("POST", TREES, 201, self.payload)
        target = LOCAL + "/turns"
        auto = dict(prompt="review", execution_policy="workspace_auto")
        plain = self.root / "plain"
        plain.mkdir()
        app._adapters["codex"].register_workspace(plain, Path.is_dir)
        with patch.object(app, "_start_checkpoint") as submit:
            for wid in (str(self.repo), str(plain), "unknown", None):
                res = self.call("POST", target, 400, dict(auto, workspace_id=wid))
                self.assertEqual(res["error"], "worktree_required_for_auto")
            submit.assert_not_called()
            submit.return_value = dict(thread_id="one", turn_id="t1")
            body = dict(auto, workspace_id=tree["workspace_id"])
            receipt = self.call("POST", target, 200, body)
            self.assertEqual((receipt["execution_policy"], receipt["policy_enforcement"]), ("workspace_auto", "enforced"))
            with hub.store.transaction() as db:
                row = db.execute("SELECT execution_policy,policy_enforcement FROM tasks WHERE thread_id='one'").fetchone()
                self.assertEqual(tuple(row), ("workspace_auto", "enforced"))
            with patch.object(app._adapters["codex"], "get_thread", return_value={"id": "one", "workspace_id": tree["workspace_id"]}):
                submit.return_value = dict(thread_id="one", turn_id="t2")
                self.call("POST", target, 200, dict(auto, thread_id="one"))
                res = self.call("POST", target, 400, dict(auto, thread_id="one", workspace_id=str(self.repo)))
                self.assertEqual(res["error"], "worktree_required_for_auto")
            submit.return_value = dict(thread_id="two", turn_id="t3")
            self.call("POST", target, 200, dict(auto, execution_policy="full_access"))
            self.assertEqual(submit.call_args.args[1].execution_policy, "full_access")
        # A legacy target without node-side verification must still be gated before dispatch.
        del app._health["codex"]["verifies_workspace_auto"]
        with patch.object(app, "start_turn", return_value=dict(thread_id="three", turn_id="t4")) as submit:
            self.assertEqual(self.call("POST", target, 400, dict(auto, request_id="legacy") | self.payload)["error"],
                             "worktree_required_for_auto")
            submit.assert_not_called()
            self.assertEqual(self.call("POST", target, 200, {"prompt": " original "}), submit.return_value)
            self.assertEqual(submit.call_args.args[1], {"prompt": " original "})

    def test_replay_cannot_relabel_a_default_turn(self):
        hub = self.start()
        app = hub.local.app
        body = dict(prompt="review", request_id="one-policy")
        with patch.object(app, "_start_checkpoint", return_value=dict(thread_id="original", turn_id="turn")) as start:
            first = self.call("POST", LOCAL + "/turns", 200, body)
            for policy in ("read_only", "workspace_auto"):
                conflict = self.call("POST", LOCAL + "/turns", 409, dict(body, execution_policy=policy))
                self.assertEqual(conflict["error"], "request_policy_conflict")
            self.assertEqual(self.call("POST", LOCAL + "/turns", 200, body), first)
            start.assert_called_once()
        with hub.store.transaction() as db:
            row = db.execute("SELECT execution_policy,turn_count FROM tasks WHERE thread_id='original'").fetchone()
            self.assertEqual(tuple(row), ("default", 1))

    def test_replay_precedes_checkout_validation_after_prune(self):
        app = self.start().local.app
        tree = self.call("POST", TREES, 201, self.payload)
        target = LOCAL + "/turns"
        body = dict(prompt="go", request_id="auto", execution_policy="workspace_auto", workspace_id=tree["workspace_id"])
        with patch.object(app, "_start_checkpoint", return_value=dict(thread_id="one", turn_id="turn")) as start:
            first = self.call("POST", target, 200, body)
            self.assertEqual(first["policy_enforcement"], "enforced")
            self.call("POST", TREES + "/prune", 200, self.payload)
            self.assertFalse(Path(tree["path"]).exists())
            app._health["codex"]["policy_support"]["workspace_auto"] = "prompt_only"
            self.assertEqual(self.call("POST", target, 200, body), first)
            for wid in (str(self.repo), tree["workspace_id"]):
                fresh = dict(body, request_id="new", workspace_id=wid)
                self.assertEqual(self.call("POST", target, 400, fresh)["error"], "worktree_required_for_auto")
            start.assert_called_once()

    def test_explicit_default_replay_keeps_original_enforcement(self):
        app = self.start().local.app
        body = dict(prompt="go", execution_policy="default", request_id="explicit-default")
        with patch.object(app, "_start_checkpoint", return_value=dict(thread_id="original", turn_id="turn")) as start:
            first = self.call("POST", LOCAL + "/turns", 200, body)
            self.assertEqual(first["policy_enforcement"], "enforced")
            app._health["codex"]["policy_support"]["default"] = "prompt_only"
            self.assertEqual(self.call("POST", LOCAL + "/turns", 200, body), first)
            start.assert_called_once()

    def check_policy_support(self, node_id):
        state = self.call("GET", "/api/mesh/state", 200)
        node = next(n for n in state["nodes"] if n["id"] == node_id)
        health = self.call("GET", f"/api/nodes/{node_id}/agents/codex/health", 200)
        self.assertEqual(health["policy_support"], POLICY["adapters"]["codex"]["policy_support"])
        self.assertEqual(node["adapters"][0]["policy_support"], health["policy_support"])

    def test_worktree_runtime_and_prune_wire(self):
        self.start()
        runtime = json.loads((FIXTURES / "worktree_runtime.json").read_text("utf-8"))
        created = self.call("POST", TREES, 201, self.payload)
        primary, tree = self.call("GET", TREES + self.query, 200)
        for row in (created, tree):
            self.assertEqual({k: row[k] for k in ("slot_id", "port_base")}, runtime["slot_vectors"][0])
            self.assertEqual(row["linked_dirs"], [])
        self.assertEqual((primary["task_id"], primary["slot_id"], primary["port_base"]), (None, None, None))
        prune = TREES + "/prune"
        self.call("POST", prune, 400, dict(self.payload, target_ref=None))
        result = self.call("POST", prune, 200, dict(self.payload, target_ref=primary["head"]))
        self.assertEqual(set(result), {"target_ref", "pruned", "skipped"})
        self.assertEqual((result["target_ref"], result["skipped"]), (primary["head"], []))
        self.assertEqual([r["task_id"] for r in result["pruned"]], [tree["task_id"]])
        self.assertNotIn(created["workspace"], self.call("GET", LOCAL + "/workspaces", 200))
        self.assertEqual(self.call("POST", prune, 200, self.payload)["target_ref"], "HEAD")

    def test_embedded_workspace_registration_dirty_refusal_and_local_force(self):
        hub = self.start()
        created = self.call("POST", TREES, 201, self.payload)
        path = Path(created["path"])
        self.assertRegex(created["task_id"], r"^[a-z0-9][a-z0-9_-]{0,47}$")
        self.assertEqual(created["workspace_id"], str(path))
        self.assertIn(created["workspace"], self.call("GET", LOCAL + "/workspaces", 200))
        registry = hub.local.app.data_dir / "workspaces.json"
        self.assertIn(str(path), json.loads(registry.read_bytes())["codex"])
        self.assertEqual(self.call("GET", TREES + self.query, 200)[1]["branch"], created["branch"])
        target = TREES + "/" + created["task_id"] + self.query
        (path / "pending").touch()
        self.assertEqual(self.call("DELETE", target + "&force=0", 409),
                         {"error": "dirty_worktree", "dirty_paths": ["pending"]})
        self.assertIn(created["workspace"], self.call("GET", LOCAL + "/workspaces", 200))
        self.assertTrue(self.call("DELETE", target + "&force=1&delete_branch=1", 200)["branch_deleted"])
        self.assertFalse(path.exists())
        self.assertNotIn(created["workspace"], self.call("GET", LOCAL + "/workspaces", 200))
        self.assertNotIn(str(path), json.loads(registry.read_bytes())["codex"])

    def test_registry_capacity_checked_before_git_creation(self):
        app = self.start().local.app
        with patch("hyperade_node_agent.app.wire.DEFAULT_MAX_JSON_BYTES", 16), \
                patch("hyperade_git_ops.create_worktree") as create:
            for options in ({}, {"task_id": "explicit"}):
                response = self.call("POST", TREES, 409, self.payload | options)
                self.assertEqual(response["error"], "workspace_registry_full")
            create.assert_not_called()
        self.assertFalse((app.data_dir / "worktrees").exists())
        self.assertFalse(app._workspace_path.exists())

    def test_delete_forgets_worktree_across_adapters_even_if_path_is_reused(self):
        app = self.start().local.app
        created = self.call("POST", TREES, 201, self.payload | {"task_id": "task"})
        path = Path(created["path"])
        child = path / "child"
        child.mkdir()
        # Simulate a second adapter restoring the checkout, and one not yet attached.
        app._workspaces.update({"agy-acp": [str(path), str(child), str(self.repo)],
                                "offline": [str(path), str(self.repo)]})
        app._workspace_path.write_text(json.dumps(app._workspaces))
        app._attach("agy-acp", self.adapter("local", "agy-acp"))
        other = LOCAL.replace("codex", "agy-acp")
        self.assertIn(created["workspace"], self.call("GET", other + "/workspaces", 200))
        self.call("DELETE", other + "/worktrees/task" + self.query, 200)
        expected = {"codex": [], "agy-acp": [str(self.repo)], "offline": [str(self.repo)]}
        self.assertEqual(json.loads(app._workspace_path.read_bytes()), expected)
        self.assertEqual(app._workspaces, expected)
        child.mkdir(parents=True)
        for agent in (LOCAL, other):
            rows = self.call("GET", agent + "/workspaces", 200)
            self.assertEqual([row["path"] for row in rows], [str(self.repo)])
            self.call("GET", agent + "/worktrees?" + urlencode({"workspace_id": str(path)}), 404)

    def test_paired_node_verifies_delete_and_returns_only_dirty_paths(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.stack.enter_context(patch(target, ("127.0.0.0/8",)))
        hub = self.start()
        peer = self.node("peer")
        server = self.stack.enter_context(running(NodeServer(peer, port=0)))
        self.call("POST", "/api/mesh/pair", 201, dict(tailscale_ip="127.0.0.1", port=server.server_port,
                                                      code=peer.issue_pairing_code().code))
        hub.remote["peer"].refresh_adapters()
        self.check_policy_support("peer")
        remote = "/api/nodes/peer/agents/codex/worktrees"
        invalid = self.call("POST", remote + "/prune", 400, dict(self.payload, target_ref="missing"))
        self.assertEqual(invalid, {"error": "invalid_target_ref"})
        turns = "/api/nodes/peer/agents/codex/turns"
        self.assertEqual(self.call("POST", turns, 403, dict(prompt="x", execution_policy="full_access"))["error"],
                         "owner_loopback_required")
        created = self.call("POST", remote, 201, dict(self.payload, task_id="peer-task", base_ref="main"))
        auto = dict(prompt="review", execution_policy="workspace_auto", request_id="paired")
        with patch.object(peer, "_start_checkpoint", return_value=dict(thread_id="paired", turn_id="one")) as start:
            self.assertEqual(self.call("POST", turns, 400, auto | self.payload)["error"], "worktree_required_for_auto")
            first = self.call("POST", turns, 200, dict(auto, workspace_id=created["workspace_id"]))
            self.assertEqual(self.call("POST", turns, 200, auto | self.payload), first)
            self.assertEqual(self.call("POST", turns, 409, dict(auto, execution_policy="default"))["error"],
                             "request_policy_conflict")
            start.assert_called_once()
        with patch.object(peer, "_start_checkpoint", return_value=dict(thread_id="peer-thread", turn_id="turn")) as submit:
            auto = dict(prompt="review", execution_policy="workspace_auto")
            self.assertEqual(self.call("POST", turns, 400, auto | self.payload)["error"], "worktree_required_for_auto")
            submit.assert_not_called()
            self.call("POST", turns, 200, dict(auto, workspace_id=created["workspace_id"]))
        path = Path(created["path"])
        self.assertTrue(path.is_relative_to(peer.data_dir))
        self.assertEqual(self.call("GET", remote + self.query, 200)[1]["path"], str(path))
        target = remote + "/peer-task" + self.query
        direct = "/node/v1/agents/codex/worktrees/peer-task" + self.query
        self.assertEqual(request(server.server_port, "DELETE", direct, auth=False)[0], 401)
        self.assertEqual(request(server.server_port, "DELETE", "/node/v1/health", auth=False)[0], 405)
        (path / "draft").touch()
        self.assertEqual(self.call("DELETE", target, 409), {"error": "dirty_worktree", "dirty_paths": ["draft"]})
        self.assertEqual(self.call("DELETE", target + "&force=1", 403)["error"], "worktree_force_local_only")
        status, _, body = hub.remote["peer"].request("DELETE", direct + "&force=1", {}, None)
        self.assertEqual((status, json.loads(body)["error"]), (403, "worktree_force_local_only"))
        (path / "draft").unlink()
        self.assertTrue(self.call("DELETE", target + "&delete_branch=1", 200)["ok"])
        self.assertFalse(path.exists())

    def test_tunnel_forwarded_and_mobile_force_never_reach_node(self):
        hub = self.start()
        tunnel = self.stack.enter_context(running(self.primary.tunnel_listener(0, "mobile.example.test", Mock())))
        target = TREES + "/task" + self.query + "&%66orce=%31"
        with patch.object(hub.local, "request") as dispatch:
            status, _, raw = request(tunnel.server_port, "DELETE", target, auth=False,
                                     headers={"Host": tunnel.tunnel_host, "Cf-Access-Jwt-Assertion": "test"})
            self.assertEqual((status, json.loads(raw)["error"]), (403, "worktree_force_local_only"))
            for headers in ({"Forwarded": "for=127.0.0.1"}, {"X-Forwarded-Host": "localhost"},
                            {"Cf-Connecting-IP": "127.0.0.1"}, {"User-Agent": "Mobile"}, {"Sec-CH-UA-Mobile": "?1"}):
                self.assertEqual(self.call("DELETE", target, 403, headers=headers)["error"],
                                 "worktree_force_local_only")
            with patch.object(self.primary, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                    patch("hyperade_hub_gateway.server.tailnet_ipv4"):
                self.assertEqual(self.call("DELETE", target, 403)["error"], "worktree_force_local_only")
            dispatch.assert_not_called()

    def test_fail_closed_delete_and_input_validation(self):
        self.start()
        for path in ("/api/ext/foo/anything", "/api/system/update/apply", "/api/mesh/pair",
                     LOCAL + "/workspaces", LOCAL + "/threads/worktrees", TREES, TREES + "/id/extra"):
            self.call("DELETE", path, 405)
        self.call("DELETE", TREES + "/id" + self.query, 401, auth=False)
        for extra in ("&force=true", "&force=0&force=1", "&delete_branch=2", "&path=other"):
            self.call("DELETE", TREES + "/id" + self.query + extra, 400)
        self.call("DELETE", TREES + "/id" + self.query, 400, {"force": True})
        self.call("POST", TREES, 404, {"workspace_id": str(self.root)})
        for args in ({"task_id": "../other"}, {"base_ref": "--force"}, {"allow_env_include": 1}, {"path": "other"}):
            self.call("POST", TREES, 400, self.payload | args)
        self.call("GET", TREES + self.query + "&extra=1", 400)
        self.assertFalse((self.root / "local" / "worktrees").exists())

    def test_missing_package_isolated_from_other_routes(self):
        self.start()
        with patch.dict(sys.modules, {"hyperade_git_ops": None}):
            for method, target, body in (("GET", TREES + self.query, None), ("POST", TREES, self.payload),
                                         ("DELETE", TREES + "/task" + self.query, None)):
                self.assertEqual(self.call(method, target, 503, body)["error"], "git_ops_unavailable")
            self.assertEqual(len(self.call("GET", LOCAL + "/workspaces", 200)), 1)

    def test_demo_writes_never_touch_git(self):
        self.start(demo=True)
        trees = "/api/nodes/workstation-1/agents/codex/worktrees"
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected child process")):
            self.assertEqual(self.call("GET", trees + "?workspace_id=sample-project", 200), [])
            self.call("POST", trees, 409, {"workspace_id": "sample-project"})
            self.call("POST", trees + "/prune", 409, {"workspace_id": "sample-project"})
            res = self.call("POST", trees.removesuffix("worktrees") + "turns", 403,
                            dict(prompt="test", execution_policy="full_access"))
            self.assertEqual(res["error"], "owner_loopback_required")
            res = self.call("POST", trees.removesuffix("worktrees") + "turns", 400,
                            dict(prompt="test", request_id="demo", execution_policy="workspace_auto"))
            self.assertEqual(res["error"], "worktree_required_for_auto")
            self.call("DELETE", trees + "/task?workspace_id=sample-project", 409)
