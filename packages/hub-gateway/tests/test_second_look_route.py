"""End-to-end Hub HTTP tests for POST .../threads/{tid}/second-look."""

from contextlib import ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import EventHub
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_node_agent import NodeApp, NodeServer
from test_hub_gateway import TOKEN, request, running

BASE = "/api/nodes/local/agents/codex/threads"


def _make_adapter(name, aid, repo=None, *, capabilities=None):
    catalog = WorkspaceCatalog()
    if repo is not None:
        catalog.register(repo, Path.is_dir)
    adapter = Mock(id=aid, display_name=aid, capabilities=dict(capabilities or {"workspaces": True}))
    adapter.thread_key = None
    adapter.health.return_value = {"online": True}
    adapter.get_thread.return_value = {"id": "rev", "running": False, "messages": []}
    adapter.list_workspaces = catalog.list
    adapter.register_workspace = catalog.register
    adapter.unregister_workspace = catalog.unregister
    adapter.list_threads.return_value = {"threads": [], "next_cursor": None, "has_more": False}
    counter = {"n": 0}
    captured = []

    def start_turn(req):
        counter["n"] += 1
        captured.append(req)
        return {"thread_id": f"{name}-{aid}-rev-{counter['n']}", "turn_id": f"turn-{counter['n']}", "status": "running"}

    adapter.start_turn.side_effect = start_turn
    adapter._captured = captured
    events = EventHub(name, aid)
    adapter.stream_events, adapter.close = events.stream, events.close
    return adapter


@unittest.skipUnless(shutil.which("git"), "Git required")
class SecondLookRouteTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", return_value=os.urandom(32).hex()))
        self.stack.enter_context(patch("hyperade_node_agent.app.is_plain_local",
                                       lambda p: self.root in p.parents and p.is_dir() and p.resolve() == p))
        self.stack.enter_context(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("HYPERADE_AGY_SKIP_PERMISSIONS", None)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "app.py").write_bytes(b"value = 1\n")
        (self.repo / ".env").write_bytes(b"SECRET_KEY=env_initial\n")
        (self.repo / "prod.key").write_bytes(b"PRIVATE_KEY=key_initial\n")
        self._git("init", "--template=", "-b", "main")
        self._git("add", "app.py", ".env", "prod.key")
        self._git("commit", "-m", "initial")

    def _git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "core.hooksPath=" + os.devnull, *args],
            cwd=self.repo, env=env, check=True, capture_output=True, timeout=10, encoding="utf-8",
        ).stdout

    def _snapshot_repo(self):
        return (
            self._git("status", "--porcelain"),
            self._git("rev-parse", "HEAD"),
            self._git("rev-parse", "--abbrev-ref", "HEAD"),
            self._git("worktree", "list", "--porcelain"),
            {p.name: p.read_bytes() for p in sorted(self.repo.iterdir()) if p.is_file()},
        )

    def _start(self, *, demo=False, adapters=None):
        if demo:
            hub = Gateway(data_dir=self.root / "hub-demo", demo=True)
            self.local_adapters = {}
        else:
            self.local_adapters = adapters or {
                "codex": _make_adapter("local", "codex", self.repo),
                "claude-code": _make_adapter("local", "claude-code", self.repo),
                "agy-acp": _make_adapter("local", "agy-acp", self.repo, capabilities={"workspaces": True, "approvals": True}),
                "enforced-ro": _make_adapter("local", "enforced-ro", self.repo, capabilities={"workspaces": True, "read_only_enforced": True}),
            }
            app = NodeApp("local", data_dir=self.root / "local", private_seed=os.urandom(32), drop_enabled=False,
                          adapters=self.local_adapters, auto_probe=False, allowed_cidrs=("127.0.0.0/8",), embedded=True)
            hub = Gateway(data_dir=self.root / "hub", local_node=EmbeddedNode(app),
                          discover=lambda _: {"self": {"tailscale_ip": "127.0.0.1"}, "peers": []})
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)))
        self.port = self.server.server_port
        self.hub = hub
        return hub

    def _call(self, method, path, status, body=None, headers=None, port=None):
        actual, _, raw = request(port or self.port, method, path, body, headers=headers)
        self.assertEqual(actual, status, raw)
        return json.loads(raw)

    def _pair_peer(self):
        for target in ("hyperade_hub_gateway.gateway.TAILNET", "hyperade_hub_gateway.remote.TAILNET",
                       "hyperade_mesh_auth.pairing._TAILNET"):
            self.stack.enter_context(patch(target, ("127.0.0.0/8",)))
        peer_repo = self.root / "peer-repo"
        peer_repo.mkdir()
        peer_adapter = _make_adapter("peer", "claude-code", peer_repo, capabilities={"read_only_enforced": True})
        self.peer_agy = _make_adapter("peer", "agy-acp", peer_repo, capabilities={"approvals": True})
        peer_app = NodeApp("peer", data_dir=self.root / "peer", private_seed=os.urandom(32), drop_enabled=False,
                           adapters={"claude-code": peer_adapter, "agy-acp": self.peer_agy}, auto_probe=False,
                           allowed_cidrs=("127.0.0.0/8",), embedded=False)
        self.peer_app = peer_app
        peer_server = self.stack.enter_context(running(NodeServer(peer_app, port=0)))
        self._call("POST", "/api/mesh/pair", 201, {
            "tailscale_ip": "127.0.0.1", "port": peer_server.server_port,
            "code": peer_app.issue_pairing_code().code,
        })
        self.hub.remote["peer"].refresh_adapters()
        return peer_adapter

    def test_demo_auth_tunnel_and_input_guards(self):
        oversized = {"target_adapter_id": "claude-code", "focus": "a" * 17000}
        self._start(demo=True)
        demo_path = "/api/nodes/workstation-1/agents/codex/threads/t1/second-look"
        self.assertEqual(self._call("POST", demo_path, 403, {"target_adapter_id": "claude-code"})["error"], "forbidden")
        self.assertEqual(self._call("POST", demo_path, 403, oversized)["error"], "forbidden")

        # Live server guards: unauthenticated, bearer token, tunnel listener, query, content-type, >16 KiB, traversal.
        self._start()
        path = f"{BASE}/t1/second-look"
        self.assertEqual(request(self.port, "POST", path, {"target_adapter_id": "claude-code"}, auth=False)[0], 401)
        self.assertEqual(request(self.port, "POST", path, oversized, auth=False)[0], 401)
        self.assertEqual(self._call("POST", path, 403, oversized,
                                   headers={"Authorization": "Bearer scoped-token"})["error"], "forbidden")
        self.assertEqual(
            self._call("POST", path, 403, {"target_adapter_id": "claude-code"},
                       headers={"Authorization": "Bearer scoped-token"})["error"],
            "forbidden",
        )
        self.assertEqual(self._call("POST", path + "?x=1", 400, {"target_adapter_id": "claude-code"})["error"], "invalid_request")
        self.assertEqual(self._call("POST", f"{BASE}/a%2F..%2Fb/second-look", 400, {"target_adapter_id": "claude-code"})["error"], "invalid_request")

        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", path, b'{"target_adapter_id":"claude-code"}',
                         {HEADER_TOKEN: TOKEN, "Content-Type": "text/plain", "Host": f"127.0.0.1:{self.port}"})
            self.assertEqual(conn.getresponse().status, 415)
        finally:
            conn.close()

        boundary = b'{"target_adapter_id":"claude-code"}'.ljust(16 << 10)
        with patch.object(Handler, "_body", autospec=True, side_effect=Handler._body) as read:
            self._call("POST", path, 201, boundary, headers={"Content-Type": "application/json"})
            self.assertEqual([call.args[1] for call in read.call_args_list], [16 << 10])
        self._call("POST", path, 413, boundary + b" ", headers={"Content-Type": "application/json"})

        verifier = Mock()
        verifier.verify_exp.return_value = 9_999_999_999
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "hub.example.invalid", verifier)))
        with patch.object(Handler, "_body", autospec=True, side_effect=Handler._body) as read:
            for body in ({"target_adapter_id": "claude-code"}, oversized):
                res = self._call("POST", path, 403, body, headers={"Host": "hub.example.invalid"}, port=tunnel.server_port)
                self.assertEqual(res["error"], "ingress_denied")
            read.assert_not_called()

    def test_review_dispatches_explicit_policy_only_to_capable_targets(self):
        adapters = {aid: _make_adapter("local", aid, self.repo) for aid in ("codex", "claude-code", "agy-acp")}
        adapters["claude-code"].policy_support = {"read_only": "enforced"}
        adapters["agy-acp"].policy_support = {"read_only": "prompt_only"}
        adapters["codex"].policy_support = {"read_only": "unsupported"}
        self._start(adapters=adapters)
        denied = self._call("POST", f"{BASE}/rev/second-look", 400, {"target_adapter_id": "codex"})
        self.assertEqual(denied["error"], "unsupported_policy")
        adapters["codex"].start_turn.assert_not_called()
        for aid, level in (("claude-code", "enforced"), ("agy-acp", "prompt_only")):
            res = self._call("POST", f"{BASE}/rev/second-look", 201, {"target_adapter_id": aid})
            self.assertEqual(res["read_only_mode"], level)
            self.assertEqual(adapters[aid]._captured[0].execution_policy, "read_only")

    def test_encoded_tid_redaction_read_only_modes_and_worktree_untouched(self):
        self._start()
        (self.repo / "app.py").write_bytes(b"value = 2\n")
        (self.repo / ".env").write_bytes(b"SECRET_KEY=env_modified_secret\n")
        (self.repo / "prod.key").write_bytes(b"PRIVATE_KEY=key_modified_secret\n")
        before = self._snapshot_repo()

        codex = self.local_adapters["codex"]
        codex.get_thread.return_value = {
            "id": "dir/thread 1",
            "title": "Demo",
            "workspace_id": str(self.repo),
            "running": True,
            "messages": [
                {"role": "assistant", "text": "Done using Bearer reply_secret_token"},
                {"role": "user", "text": "Wait"},
                {"role": "assistant", "text": "interim commentary", "final": True},
                {"role": "assistant", "text": "partial unfinished text"},
            ],
        }
        res = self._call("POST", f"{BASE}/dir%2Fthread%201/second-look", 201, {
            "target_adapter_id": "claude-code",
            "focus": "Check sk-focus_secret_12345 handling",
        })
        codex.get_thread.assert_called_once_with("dir/thread 1")
        self.assertEqual(set(res), {"review_node_id", "review_adapter_id", "review_thread_id", "read_only_mode", "truncated", "warnings"})
        self.assertEqual((res["review_node_id"], res["review_adapter_id"], res["read_only_mode"]),
                         ("local", "claude-code", "prompt_only"))
        self.assertFalse(res["truncated"])
        claude = self.local_adapters["claude-code"]
        self.assertEqual(len(claude._captured), 1)
        req = claude._captured[0]
        self.assertEqual(req.execution_policy, "default")
        self.assertIsNone(req.thread_id)
        self.assertIn("value = 2", req.prompt)
        self.assertIn("Done using", req.prompt)
        self.assertNotIn("interim commentary", req.prompt)
        self.assertNotIn("partial unfinished text", req.prompt)
        for leaked in ("reply_secret_token", "sk-focus_secret_12345", "env_modified_secret", "key_modified_secret"):
            self.assertNotIn(leaked, req.prompt)
            self.assertNotIn(leaked, str(res["warnings"]))

        # Enforced read-only adapter reports "enforced".
        codex.get_thread.return_value = dict(codex.get_thread.return_value, running=False, messages=[
            {"role": "assistant", "text": "Final answer"},
        ])
        res_enforced = self._call("POST", f"{BASE}/dir%2Fthread%201/second-look", 201, {
            "target_adapter_id": "enforced-ro",
        })
        self.assertEqual(res_enforced["read_only_mode"], "enforced")
        self.assertEqual(before, self._snapshot_repo())

    def test_sensitive_diff_blocks_then_confirms_with_unmodified_bytes(self):
        self._start()
        (self.repo / "app.py").write_bytes(b"APP_TOKEN=supersecretvalue\n")
        before = self._snapshot_repo()
        self.local_adapters["codex"].get_thread.return_value = {
            "id": "t-sec",
            "workspace_id": str(self.repo),
            "running": False,
            "messages": [{"role": "assistant", "text": "Updated config", "blocks": [
                {"kind": "tool_call", "summary": "run internal/path", "output": "tool response"},
            ]}],
        }
        blocked = self._call("POST", f"{BASE}/t-sec/second-look", 409, {"target_adapter_id": "claude-code"})
        self.assertEqual(blocked["error"], "sensitive_confirmation_required")
        self.assertTrue(blocked["warnings"])
        self.assertNotIn("supersecretvalue", str(blocked["warnings"]))
        self.assertEqual(len(self.local_adapters["claude-code"]._captured), 0)

        # include_diff=False skips diff without confirmation.
        no_diff = self._call("POST", f"{BASE}/t-sec/second-look", 201, {
            "target_adapter_id": "claude-code", "include_diff": False,
        })
        self.assertEqual(no_diff["review_adapter_id"], "claude-code")
        prompt = self.local_adapters["claude-code"]._captured[-1].prompt
        self.assertIn("Updated config", prompt)
        for leaked in ("supersecretvalue", "run internal/path", "tool response"):
            self.assertNotIn(leaked, prompt)

        # confirm_sensitive=True proceeds with exact unmodified diff bytes.
        confirmed = self._call("POST", f"{BASE}/t-sec/second-look", 201, {
            "target_adapter_id": "claude-code", "confirm_sensitive": True,
        })
        self.assertTrue(confirmed["warnings"])
        self.assertIn("+APP_TOKEN=supersecretvalue", self.local_adapters["claude-code"]._captured[-1].prompt)
        self.assertEqual(before, self._snapshot_repo())

    def test_cross_node_and_skip_permissions_require_confirm_target(self):
        self._start()
        peer_adapter = self._pair_peer()
        codex = self.local_adapters["codex"]
        codex.get_thread.return_value = {
            "id": "t-x",
            "running": False,
            "workspace_id": str(self.repo),
            "messages": [{"role": "assistant", "text": "Ready for cross-node review"}],
        }

        # Cross-node denied without confirm_target (and does not even dispatch or read thread).
        denied = self._call("POST", f"{BASE}/t-x/second-look", 409, {
            "target_node_id": "peer", "target_adapter_id": "claude-code",
        })
        self.assertEqual(denied, {"error": "target_confirmation_required", "reason": "cross_node"})
        self.assertEqual(len(peer_adapter._captured), 0)
        codex.get_thread.assert_not_called()

        # Non-'1' env value does not trigger skip_permissions.
        with patch.dict(os.environ, {"HYPERADE_AGY_SKIP_PERMISSIONS": "true"}):
            ok_local = self._call("POST", f"{BASE}/t-x/second-look", 201, {"target_adapter_id": "agy-acp"})
            self.assertEqual(ok_local["read_only_mode"], "prompt_only")

        # Literal '1' requires confirm_target locally, and combines with cross_node remotely.
        with patch.dict(os.environ, {"HYPERADE_AGY_SKIP_PERMISSIONS": "1"}):
            skip_local = self._call("POST", f"{BASE}/t-x/second-look", 409, {"target_adapter_id": "agy-acp"})
            self.assertEqual(skip_local, {"error": "target_confirmation_required", "reason": "skip_permissions"})
            skip_both = self._call("POST", f"{BASE}/t-x/second-look", 409, {
                "target_node_id": "peer", "target_adapter_id": "claude-code",
            })
            self.assertEqual(skip_both, {"error": "target_confirmation_required", "reason": "cross_node_and_skip_permissions"})

        # Cross-node with confirm_target=True succeeds and omits source workspace_id.
        ok_peer = self._call("POST", f"{BASE}/t-x/second-look", 201, {
            "target_node_id": "peer", "target_adapter_id": "claude-code", "confirm_target": True,
        })
        self.assertEqual((ok_peer["review_node_id"], ok_peer["review_adapter_id"]), ("peer", "claude-code"))
        self.assertEqual(ok_peer["read_only_mode"], "prompt_only")
        self.assertIn("prompt-only", peer_adapter._captured[0].prompt)
        self.assertEqual(len(peer_adapter._captured), 1)
        self.assertIsNone(peer_adapter._captured[0].workspace_id)
        self.assertIsNone(peer_adapter._captured[0].thread_id)
        self.assertIn("Ready for cross-node review", peer_adapter._captured[0].prompt)

        # Oversized reply sets truncated=True.
        codex.get_thread.return_value = {
            "id": "t-big",
            "running": False,
            "messages": [{"role": "assistant", "text": "r" * 40000}],
        }
        big = self._call("POST", f"{BASE}/t-big/second-look", 201, {"target_adapter_id": "claude-code"})
        self.assertTrue(big["truncated"])

    def test_remote_same_node_agy_requires_confirmation_even_with_cached_approvals(self):
        self._start()
        source = self._pair_peer()
        path = "/api/nodes/peer/agents/claude-code/threads/t/second-look"
        args = {"target_adapter_id": "agy-acp", "include_diff": False}
        self.assertEqual(self._call("POST", path, 409, args),
                         {"error": "target_confirmation_required", "reason": "skip_permissions"})
        source.get_thread.assert_not_called()
        self.peer_agy.start_turn.assert_not_called()
        args["confirm_target"] = True
        stale = {"id": "t", "messages": [], "node_instance_id": "retired"}
        with patch.object(self.peer_app, "get_thread", return_value=stale):
            self.assertEqual(self._call("POST", path, 409, args)["reason"], "target_changed")
        self.peer_agy.start_turn.assert_not_called()
        self.assertEqual(self._call("POST", path, 201, args)["read_only_mode"], "prompt_only")
        self.peer_agy.start_turn.assert_called_once()

    def test_remote_snapshot_and_instance_changes_abort_before_dispatch(self):
        self._start()
        # Keep background SSE refreshes from racing the deliberately stale snapshot.
        self.stack.enter_context(patch("hyperade_hub_gateway.remote.RemoteNode.schedule_adapters"))
        peer = self._pair_peer()
        remote = self.hub.remote["peer"]
        args = {"target_node_id": "peer", "target_adapter_id": "claude-code", "confirm_target": True}

        def rejected():
            self.assertEqual(self._call("POST", f"{BASE}/t/second-look", 409, args),
                             {"error": "target_confirmation_required", "reason": "target_changed"})
            peer.start_turn.assert_not_called()

        remote.adapters["claude-code"]["skip_permissions"] = True
        rejected()
        with patch.object(remote, "refresh_adapters", side_effect=OSError):
            rejected()
        with patch.object(self.hub, "_node_identity", side_effect=["generation-a", "generation-b"]):
            rejected()

        def restart(_):
            self.peer_app.instance_id = "new-instance"
            return {"id": "t", "messages": [], "running": False}

        self.local_adapters["codex"].get_thread.side_effect = restart
        rejected()

        # Even after the last status check a rejected session cannot trigger a replay.
        dispatch = self.hub.task_request

        def expire(*args, **kwargs):
            self.peer_app._sessions.revoke(remote.sid)
            return dispatch(*args, **kwargs)

        with patch.object(self.hub, "task_request", side_effect=expire) as send:
            rejected()
            send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
