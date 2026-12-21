"""Loopback HTTP, private profile storage, embedded workspace selection and real SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from ipaddress import ip_address
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from hyperade_hub_gateway import auth_tiers, verify
from hyperade_hub_gateway.assets import AssetCache, CSP, LOCAL_PREVIEW_CSP
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.remote import PREFIX, reply
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_loopback_auth.fs import write_private
from hyperade_node_agent import NodeApp
from hyperade_state_store import events
from hyperade_ops_dx.verify_runner import DEFAULT_TIMEOUT_S, VerifyResult
from test_hub_gateway import TOKEN, directory_link, request, running

PROFILES = "/api/verify-profiles"
GET = PROFILES + "?workspace_id=ws"
AGENT = "/api/nodes/local/agents/codex"
RUN = AGENT + "/verify"
WS = {"workspace_id": "ws"}
PUT = dict(WS, argv=["tool", "test with spaces"])
ROUTES = (("GET", GET, None), ("PUT", PROFILES, PUT), ("POST", RUN, WS))


class BeaconRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.app = NodeApp("local", data_dir=self.root / "node", private_seed=os.urandom(32),
                           adapters={}, auto_probe=False, embedded=True, drop_enabled=False)
        self.app.list_workspaces = Mock(return_value=[{"id": "ws", "path": str(self.repo)}])
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            self.hub = Gateway(data_dir=self.root / "hub", local_node=EmbeddedNode(self.app))
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        self.file = self.hub.data / "verify-profiles.json"

    def api(self, method, path, body=None, status=200, *, port=None, **kwargs):
        actual, headers, raw = request(port or self.server.server_port, method, path, body, **kwargs)
        self.assertEqual(actual, status, (path, raw[:256]))
        self.assertEqual(headers.get_all("Content-Length"), [str(len(raw))])
        return json.loads(raw)

    def denied(self, **kwargs):
        for method, path, body in ROUTES:
            self.assertEqual(self.api(method, path, body, 403, **kwargs), {"error": "owner_loopback_required"})

    def test_live_preview_csp_only_for_direct_desktop(self):
        (self.repo / "index.html").write_bytes(b"<p>fixture</p>")
        self.hub.assets = AssetCache(self.repo)

        def policy(headers=None, server=self.server):
            status, out, _ = request(server.server_port, "GET", "/", headers=headers)
            self.assertEqual(status, 200)
            return out["Content-Security-Policy"]

        self.assertEqual(policy(), LOCAL_PREVIEW_CSP)
        self.assertEqual(LOCAL_PREVIEW_CSP, CSP + "; frame-src 'self' http://127.0.0.1:*")
        self.assertNotIn("127.0.0.1:*", CSP)
        for headers in ({"User-Agent": "Mobile"}, {"Authorization": "Bearer fixture"}, {"Forwarded": "for=proxy"}):
            self.assertEqual(policy(headers), CSP)
        with patch.object(self.hub, "demo_mode", True):
            self.assertEqual(policy(), CSP)
        with patch.object(self.server, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                patch("hyperade_hub_gateway.server.tailnet_ipv4"):
            self.assertEqual(policy(), CSP)
        with running(self.server.tunnel_listener(0, "mobile.example.test", Mock())) as tunnel:
            self.assertEqual(policy({"Host": tunnel.tunnel_host, "Cf-Access-Jwt-Assertion": "test"}, tunnel), CSP)

    def test_owner_matrix_before_payload_or_execution(self):
        for spec in (auth_tiers.VERIFY_PROFILES_GET, auth_tiers.VERIFY_PROFILES_PUT, auth_tiers.VERIFY_RUN):
            self.assertIs(spec.tier, auth_tiers.AuthTier.T3_LOOPBACK_OWNER)
        for method, path, body in ROUTES:
            self.assertEqual(self.api(method, path, body, 401, auth=False), {"error": "authentication_required"})
        for header in ({"User-Agent": "Android"}, {"Sec-CH-UA-Mobile": "?1"}, {"Authorization": ""},
                       {"Authorization": "Bearer fixture"}, {"X-HyperADE-Room-Token": "x"},
                       {"Forwarded": "for=localhost"}, {"X-Forwarded-For": "127.0.0.1"},
                       {"X-Tailscale-User": "x"}, {"Cf-Connecting-IP": "127.0.0.1"}, {"Via": "proxy"}):
            with self.subTest(header=header):
                self.denied(headers=header)
        with patch.object(Handler, "_ingress", return_value=ip_address("100.64.0.9")):
            self.denied()
        with patch.object(self.server, "borrowed", True), patch("hyperade_protocol.listeners.tailnet_ipv4"), \
                patch("hyperade_hub_gateway.server.tailnet_ipv4"):
            self.denied()
        with running(self.server.tunnel_listener(0, "mobile.example.test", Mock())) as tunnel:
            self.denied(port=tunnel.server_port, headers={"Host": tunnel.tunnel_host})
        with running(self.server.ephemeral_listener()) as isolated:
            self.denied(port=isolated.server_port)
        with patch.object(self.hub, "demo_mode", True):
            self.denied()
        with patch.object(self.hub, "local", UnavailableNode()):
            self.denied()
        remote = RUN.replace("/local/", "/other/")
        self.assertEqual(self.api("POST", remote, WS, 403)["error"], "owner_loopback_required")
        self.assertFalse(self.file.exists())

    def test_private_profile_crud_and_missing_profile(self):
        empty = dict(WS, profile=None)
        (self.repo / self.file.name).write_text(json.dumps({"ws": PUT}), encoding="utf-8")
        self.assertEqual(self.api("GET", GET), empty)
        self.assertEqual(self.api("POST", RUN, WS, 404)["error"], "verify_profile_not_found")
        for delete in (None, []):
            profile = dict(argv=PUT["argv"], timeout_s=DEFAULT_TIMEOUT_S)
            self.assertEqual(self.api("PUT", PROFILES, PUT), dict(WS, profile=profile))
            profile.update(argv=["tool", "new"], timeout_s=2.5)
            self.api("PUT", PROFILES, WS | profile)
            self.assertEqual(self.api("PUT", PROFILES, WS, 400), {"error": "invalid_request"})
            self.assertEqual(json.loads(self.file.read_bytes()), {"ws": profile})
            self.assertEqual(self.api("GET", GET), dict(WS, profile=profile))
            self.assertEqual(self.api("PUT", PROFILES, dict(WS, argv=delete)), empty)
            self.assertEqual(json.loads(self.file.read_bytes()), {})
            self.assertEqual(self.api("GET", GET), empty)

    def test_linked_storage_is_neither_read_nor_replaced(self):
        other = self.root / "other.json"
        other.write_bytes(b"{}")
        os.link(other, self.file)
        self.api("GET", GET, status=502)
        self.api("PUT", PROFILES, PUT, 502)
        self.assertTrue(os.path.samefile(other, self.file))
        self.assertEqual(other.read_bytes(), b"{}")

    def test_strict_queries_json_fields_and_budget(self):
        for suffix in ("", "?workspace_id=", "?workspace_id=ws&workspace_id=", "?workspace_id=ws&x=1", "?x=ws",
                       "?workspace_id=ws&thread_id=t", "?workspace_id=ws&adapter_id=bad!",
                       "?workspace_id=ws&adapter_id=codex&thread_id="):
            self.api("GET", PROFILES + suffix, status=400)
        for method, path, body in ROUTES[1:]:
            self.api(method, path + "?x=1", body, 400)
            self.api(method, path, b"{}", 415)
            self.api(method, path, dict(body, workspace_id="x" * 16384), 413)
            for bad in ({}, dict(body, cwd="."), *[dict(body, workspace_id=v)
                        for v in ("", " ", "a\nb", "a\0", "x" * 513, True, 5)]):
                self.assertEqual(self.api(method, path, bad, 400)["error"], "invalid_request")
        for shell in ("sh", "/bin/bash", "cmd.exe", "PowerShell.EXE", "pwsh"):
            self.api("PUT", PROFILES, dict(WS, argv=[shell, "test"]), 400)
        for timeout in (True, -1, 0, 601, "30"):
            self.api("PUT", PROFILES, dict(PUT, timeout_s=timeout), 400)
        self.assertFalse(self.file.exists())
        self.api("PUT", PROFILES, PUT)
        with patch.object(verify, "run_verify") as run:
            for bad in ({"round_idx": True}, {"round_idx": -1}, {"round_idx": 1.0}, {"max_rounds": True},
                        {"max_rounds": 3}, {"max_rounds": -1}, {"max_rounds": "2"}, {"argv": ["tool"]},
                        {"thread_id": None}, {"thread_id": " "}, {"thread_id": "x\n"}, {"thread_id": "t" * 257},
                        {"reset_only": True}, {"reset_only": 0}, {"reset_rounds": 1}):
                self.api("POST", RUN, WS | bad, 400)
            run.assert_not_called()

    def test_workspace_and_managed_worktree_only(self):
        tree = self.root / "task"
        tree.mkdir()
        row = dict(path=str(tree), is_hyperade=True, task_id="task", branch="hyperade/task")
        self.app.worktrees = Mock(return_value=[row])
        self.api("PUT", PROFILES, PUT)
        ok = VerifyResult(True, 0, False, 4, "ok", False, ("tool",))
        with patch.object(verify, "run_verify", return_value=ok) as run:
            for path, root in ((None, self.repo), (str(self.repo), self.repo), (str(tree), tree)):
                self.api("POST", RUN, dict(WS, worktree_path=path))
                profile, roots = run.call_args.args
                self.assertEqual((profile.cwd, roots, profile.argv), (str(root), (root,), tuple(PUT["argv"])))
            self.app.worktrees.assert_called_once_with("codex", "ws", "list")
            run.reset_mock()
            link = self.root / "linked"
            with directory_link(link, tree):
                for bad in ("", 1, str(link), str(self.root), str(tree / ".." / "project"), str(tree / "missing")):
                    data = self.api("POST", RUN, dict(WS, worktree_path=bad), 403)
                    self.assertEqual(data["error"], "invalid_verify_cwd")
            for change in ({"is_hyperade": 1}, {"task_id": "../x", "branch": "hyperade/../x"}, {"branch": "main"}):
                self.app.worktrees.return_value = [row | change]
                self.api("POST", RUN, dict(WS, worktree_path=str(tree)), 403)
            run.assert_not_called()

    def test_real_runner_and_two_round_breaker(self):
        argv = [sys.executable, "-B", "-S", "-c", "print('fixture'); raise SystemExit(1)"]
        self.api("PUT", PROFILES, dict(WS, argv=argv))
        for idx in range(3):
            result = self.api("POST", RUN, dict(WS, round_idx=idx))
            self.assertEqual((result["exit_code"], result["timed_out"], result["round_idx"], result["max_rounds"]),
                             (1, False, idx, 2))
            self.assertIn("fixture", result["output_tail"])
            if idx < 2:
                self.assertEqual(result["next_step"], "retry_turn")
                self.assertIn(f"round {idx + 1}/2", result["repair_prompt"])
            else:
                self.assertEqual(result["next_step"], "circuit_broken_needs_human")
                self.assertIsNone(result["repair_prompt"])
        self.api("PUT", PROFILES, dict(WS, argv=argv[:-1] + ["print('green')"]))
        result = self.api("POST", RUN, WS)
        self.assertEqual((result["next_step"], result["repair_prompt"]), ("verified_green", None))

    def test_thread_breaker_persists_across_switch_and_reset(self):
        profile = self.api("PUT", PROFILES, PUT)
        thread = dict(WS, thread_id="t", round_idx=0)
        query = GET + "&adapter_id=codex&thread_id=t"
        empty = dict(profile, round_idx=0, circuit_broken=False)
        self.assertEqual(self.api("GET", query), empty)
        self.assertEqual(self.api("GET", GET + "&adapter_id=codex"), profile)
        failed = VerifyResult(False, 1, False, 3, "failure", False, ("tool",))
        with patch.object(verify, "run_verify", return_value=failed) as run:
            # Simulate a freshly opened client sending zero on every attempt.
            for idx in (0, 1):
                result = self.api("POST", RUN, thread)
                self.assertEqual((result["round_idx"], result["next_step"]), (idx, "retry_turn"))
                self.assertIn(f"round {idx + 1}/2", result["repair_prompt"])
                self.assertEqual(self.api("GET", query), dict(profile, round_idx=idx + 1, circuit_broken=False))
            result = self.api("POST", RUN, thread)
            self.assertEqual((result["round_idx"], result["next_step"], result["repair_prompt"]),
                             (2, "circuit_broken_needs_human", None))
            self.assertEqual(self.api("GET", query), dict(profile, round_idx=2, circuit_broken=True))
            self.assertEqual(self.api("GET", query + "2"), empty)
            self.assertEqual(self.api("GET", query.replace("codex", "opencode")), empty)
            self.assertEqual(self.api("GET", GET), profile)
            self.assertEqual(self.api("POST", RUN, WS)["next_step"], "retry_turn")
            result = self.api("POST", RUN, thread)
            self.assertEqual((result["round_idx"], result["next_step"], result["repair_prompt"]),
                             (2, "circuit_broken_needs_human", None))
            state = json.loads((self.hub.data / "verify-state.json").read_bytes())
            self.assertEqual(state, {json.dumps(["codex", "ws", "t"]): dict(round_idx=2, circuit_broken=True)})
            run.reset_mock()
            self.assertEqual(self.api("POST", RUN, dict(thread, reset_only=True)),
                             dict(ok=True, round_idx=0, circuit_broken=False))
            run.assert_not_called()
            self.assertEqual(self.api("GET", query), empty)
            result = self.api("POST", RUN, dict(thread, max_rounds=0))
            self.assertEqual((result["round_idx"], result["next_step"], result["repair_prompt"]),
                             (0, "circuit_broken_needs_human", None))
            self.assertEqual(self.api("GET", query), dict(profile, round_idx=0, circuit_broken=True))
            result = self.api("POST", RUN, thread)
            self.assertEqual((result["round_idx"], result["next_step"], result["repair_prompt"]),
                             (2, "circuit_broken_needs_human", None))
            result = self.api("POST", RUN, dict(thread, reset_rounds=True))
            self.assertEqual((result["round_idx"], result["next_step"]), (0, "retry_turn"))
            self.assertEqual(self.api("GET", query), dict(profile, round_idx=1, circuit_broken=False))
            self.assertEqual(self.api("POST", RUN, thread)["round_idx"], 1)
            run.return_value = VerifyResult(True, 0, False, 3, "ok", False, ("tool",))
            result = self.api("POST", RUN, thread)
            self.assertEqual((result["round_idx"], result["next_step"], result["repair_prompt"]),
                             (2, "verified_green", None))
            self.assertEqual(self.api("GET", query), empty)
            self.assertEqual(json.loads((self.hub.data / "verify-state.json").read_bytes()), {})

    def test_breaker_lru_preserves_recently_read_thread(self):
        self.api("PUT", PROFILES, PUT)
        path = self.hub.data / "verify-state.json"
        keys = [json.dumps(["codex", "ws", str(i)]) for i in range(257)]
        broken = dict(round_idx=2, circuit_broken=True)
        retry = dict(round_idx=1, circuit_broken=False)
        rows = dict.fromkeys(keys[:-1], broken)
        rows[keys[1]] = rows[keys[2]] = retry
        write_private(path, json.dumps(rows).encode())
        # Thread 0 is pinned; touching 1 makes 2 the oldest eligible entry.
        self.assertFalse(self.api("GET", GET + "&adapter_id=codex&thread_id=1")["circuit_broken"])
        failed = VerifyResult(False, 1, False, 1, "", False, ("tool",))
        with patch.object(verify, "run_verify", return_value=failed):
            self.api("POST", RUN, dict(WS, thread_id="256"))
        del rows[keys[2]]
        rows[keys[-1]] = retry
        self.assertEqual(json.loads(path.read_bytes()), rows)

    def test_full_breaker_store_rejects_unrecorded_retry_but_allows_green_and_reset(self):
        self.api("PUT", PROFILES, PUT)
        path = self.hub.data / "verify-state.json"
        keys = [json.dumps(["codex", "ws", str(i)]) for i in range(257)]
        rows = dict.fromkeys(keys[:-1], dict(round_idx=2, circuit_broken=True))
        original = json.dumps(rows).encode()
        write_private(path, original)
        incoming = dict(WS, thread_id="256")
        failed = VerifyResult(False, 1, False, 1, "", False, ("tool",))
        green = VerifyResult(True, 0, False, 1, "", False, ("tool",))
        with patch.object(verify, "run_verify", side_effect=[failed, green, failed, green]):
            self.assertEqual(self.api("POST", RUN, incoming, 409), {"error": "verify_state_full"})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(self.api("POST", RUN, incoming)["next_step"], "verified_green")
            self.assertEqual(path.read_bytes(), original)
            self.api("POST", RUN, dict(WS, thread_id="0", reset_only=True))
            self.assertEqual(self.api("POST", RUN, incoming)["next_step"], "retry_turn")
            del rows[keys[0]]
            rows[keys[-1]] = dict(round_idx=1, circuit_broken=False)
            self.assertEqual(json.loads(path.read_bytes()), rows)
            self.assertEqual(self.api("POST", RUN, dict(WS, thread_id="1"))["next_step"], "verified_green")
            del rows[keys[1]]
            self.assertEqual(json.loads(path.read_bytes()), rows)

    def test_exec_errors_sanitized_and_no_hub_lock(self):
        self.api("PUT", PROFILES, PUT)

        def probe():
            if not self.hub.lock.acquire(timeout=1):
                return False
            self.hub.lock.release()
            return True

        def fail(*args):
            with ThreadPoolExecutor(max_workers=1) as pool:
                if not pool.submit(probe).result():
                    raise ValueError("locked")
            raise OSError(str(self.root))

        with patch.object(verify, "run_verify", side_effect=fail):
            self.assertEqual(self.api("POST", RUN, WS, 400), {"error": "verify_exec_failed"})
        with patch.object(verify, "run_verify", side_effect=ValueError("bad spec")):
            self.assertEqual(self.api("POST", RUN, WS, 400), {"error": "invalid_request"})

    def test_thread_usage_and_latest_terminal_by_generation(self):
        path = AGENT + "/threads/t"
        messages = [{"role": "assistant", "text": "ok", "meta": {"duration_ms": 2}}]
        catalog = {aid: {"online": True} for aid in ("opencode", "codex", "gemini-cli", "claude-code")}
        catalog.update(goose={"online": False}, cline={"online": 1})
        self.app.health = Mock(return_value={"adapters": catalog})
        self.hub.local.request = lambda *_: reply(dict(id="t", messages=messages, error_code=429))

        def log(kind, generation="", thread="t", **payload):
            event = dict(node_id="local", adapter_id="codex", thread_id=thread, type=kind, payload=payload)
            with self.hub.store.transaction() as db:
                events.append(db, event, node_generation=generation)

        clear = dict(is_quota_error=False, suggested_adapters=[], reason=None)
        first = self.api("GET", path)
        self.assertFalse(first["usage_summary"]["has_tokens"])
        self.assertEqual(first["quota_hint"], clear)
        for payload in ({"turn": {"error": {"message": "HTTP 429 Too Many Requests", "httpStatusCode": 429}}},
                        {"code": "failed", "error": {"httpStatusCode": 429, "message": "try later"}},
                        {"turn": {"error": {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}}},
                        {"error": {"codexErrorInfo": "usageLimitReached"}},
                        {"error": {"codexErrorInfo": "usageLimitExceeded"}},
                        {"error": {"status": "RESOURCE_EXHAUSTED"}}, {"turn": {"error": "HTTP 429"}},
                        {"error": {"additionalDetails": "quota exceeded"}}):
            log("turn.failed", **payload)
            self.assertTrue(self.api("GET", path)["quota_hint"]["is_quota_error"])
        log("turn.metrics", input_tokens=91, output_tokens=92, generation="previous")
        log("turn.metrics", input_tokens=95, thread="other")
        log("turn.metrics", turn_id="one", input_tokens=12, output_tokens=5)
        log("turn.metrics", turn_id="one", input_tokens=14, output_tokens=6)
        messages[0].pop("meta")
        usage = self.api("GET", path)["usage_summary"]
        self.assertEqual((usage["turns_with_metrics"], usage["total_input_tokens"], usage["total_output_tokens"]),
                         (1, 14, 6))
        messages[0]["meta"] = dict(duration_ms=2, input_tokens=7, output_tokens=3, model="fixture")
        log("turn.failed", code=429)
        log("turn.completed", generation="previous")
        log("turn.stopped", thread="other")
        result = self.api("GET", path)
        self.assertEqual(result["messages"], messages)
        summary = result["usage_summary"]
        self.assertTrue(summary["has_tokens"])
        self.assertEqual((summary["total_input_tokens"], summary["total_output_tokens"], summary["last_model"]),
                         (7, 3, "fixture"))
        self.assertEqual(result["quota_hint"], dict(is_quota_error=True, reason="quota_error_code",
                                                    suggested_adapters=["claude-code", "gemini-cli", "opencode"]))
        for kind in ("turn.completed", "turn.stopped"):
            log(kind)
            self.assertEqual(self.api("GET", path)["quota_hint"], clear)
            log("turn.failed", error="HTTP 429")
            self.assertEqual(self.api("GET", path)["quota_hint"]["reason"], "quota_error_message")
        for message in ("not rate limited", "disk quota exceeded", "exit code 429", "404 not found"):
            log("turn.failed", message=message)
            self.assertEqual(self.api("GET", path)["quota_hint"], clear)

    def test_metrics_fallback_includes_all_505_turns(self):
        self.hub.local.request = lambda *_: reply(dict(id="long", messages=[]))
        with self.hub.store.transaction() as db:
            for i in range(1, 506):
                payload = dict(turn_id=str(i), input_tokens=i, output_tokens=2, duration_ms=3)
                events.append(db, dict(node_id="local", adapter_id="codex", thread_id="long",
                                       type="turn.metrics", payload=payload), node_generation="")
        usage = self.api("GET", AGENT + "/threads/long")["usage_summary"]
        self.assertEqual(usage["turns_with_metrics"], 505)
        self.assertEqual(usage["total_input_tokens"], sum(range(1, 506)))
        self.assertEqual(usage["total_output_tokens"], 505 * 2)
        self.assertEqual(usage["total_duration_ms"], 505 * 3)

    def test_storeless_detail_and_snapshot(self):
        node = UnavailableNode()
        node.adapters = {"opencode": {"online": True}}
        node.request = lambda *_: reply(dict(messages=[], last_error="RESOURCE_EXHAUSTED"))
        with patch.object(self.hub, "store", None):
            result, detail = self.hub.read_agent("stub", node, PREFIX + "/agents/codex/threads/t")
            node.request = lambda *_: reply(dict(messages=[], turn={"error": {"httpStatusCode": 429}}))
            _, nested = self.hub.read_agent("stub", node, PREFIX + "/agents/codex/threads/t")
            self.assertEqual(nested["quota_hint"]["reason"], "quota_error_code")
        self.assertEqual(json.loads(result[2]), detail)
        self.assertEqual(detail["quota_hint"]["suggested_adapters"], ["opencode"])
        self.assertFalse(detail["usage_summary"]["has_tokens"])
