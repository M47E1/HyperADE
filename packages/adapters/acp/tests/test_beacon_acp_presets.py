"""Protocol peers only: no installed agent CLI or authenticated session."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapter_fixtures import until, write_json
from hyperade_adapter_acp import ACP_PRESETS, AcpAdapter
from hyperade_adapter_acp.transport import _rpc_error
from hyperade_adapter_base import AdapterError, TurnRequest
from test_acp_adapter import Peer

PRESETS = {"gemini-cli": ("gemini", "--acp"), "opencode": ("opencode", "acp")}
PREFIX = "Read only. Do not write files or run mutating commands.\n\n"


class BeaconPresets(unittest.TestCase):
    def adapter(self, aid, *, skip=False):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        peer = Peer()
        if aid == "custom":
            preset = dict(command="custom", display_name="Custom", args=())
        else:
            preset = ACP_PRESETS[aid]
            self.assertEqual((preset["command"], *preset["args"]), PRESETS[aid])
        adapter = AcpAdapter(adapter_id=aid, display_name=preset["display_name"], cli_name=preset["command"],
                             cli_args=preset["args"], exe=str(Path(sys.executable).resolve()), spawn=peer.spawn,
                             workspace_roots=[root], data_dir=root / "threads", skip_permissions=skip,
                             timeout=2, prompt_timeout=10)
        self.addCleanup(adapter.close)
        self.assertEqual(adapter.health()["policy_support"], dict(
            default="enforced", read_only="prompt_only" if skip or aid == "custom" else "enforced",
            workspace_auto="prompt_only", full_access="unsupported"))
        return adapter, peer

    def test_gated_read_only_survives_steer_without_session_mode(self):
        tools = [{"kind": "edit"}, {"kind": "write"}, {"kind": "execute"}, {"kind": "mystery"},
                 {"kind": "read", "content": [{"type": "diff"}]}, {"kind": "search", "title": "Write file"},
                 {"kind": "read", "rawInput": {"command": "fixture"}}]
        for aid in PRESETS:
            with self.subTest(aid=aid):
                adapter, peer = self.adapter(aid)
                with self.assertRaises(AdapterError) as error:
                    adapter.start_turn(TurnRequest("blocked", execution_policy="full_access"))
                self.assertEqual((error.exception.status, error.exception.code), (400, "unsupported_policy"))
                self.assertFalse(peer.args)
                default = adapter.client.connection()
                peer.hold = peer.ask = True
                answers = lambda: [m["result"]["outcome"] for m in peer.inbox if m.get("id") == "permission"]
                with patch.object(adapter.events, "publish", wraps=adapter.events.publish) as published:
                    for i, tool in enumerate(tools):
                        peer.tool = tool
                        if i == len(tools) - 1:
                            peer.reject = None
                        if not i:
                            tid = adapter.start_turn(TurnRequest("0", execution_policy="read_only"))["thread_id"]
                            self.assertIsNot(adapter.active[tid].conn, default)
                            self.assertIs(adapter.client.connections[("read_only", ())], adapter.active[tid].conn)
                        else:
                            turn = adapter.steer_or_stop(tid, "steer", str(i))
                            self.assertEqual((turn["execution_policy"], turn["policy_enforcement"]), ("read_only", "enforced"))
                        until(lambda: len(answers()) == i + 1)
                        self.assertEqual(answers()[-1], {"outcome": "selected", "optionId": "no"}
                                         if peer.reject else {"outcome": "cancelled"})
                        self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [])
                    self.assertFalse(any(c.args[0] == "turn.approval_required" for c in published.call_args_list))
                self.assertEqual([tuple(argv[1:]) for argv in peer.args], [PRESETS[aid][1:]] * 2)
                self.assertFalse(any(m.get("method") == "session/set_mode" for m in peer.inbox))
                prompts = [m["params"]["prompt"][0]["text"] for m in peer.inbox if m.get("method") == "session/prompt"]
                self.assertEqual(prompts, [PREFIX + str(i) for i in range(len(tools))])
                self.assertEqual(adapter.get_thread(tid)["messages"][0]["text"], "0")
                adapter.steer_or_stop(tid, "stop")

    def test_read_and_search_can_be_approved_but_never_silently_granted(self):
        for aid in PRESETS:
            adapter, peer = self.adapter(aid)
            peer.ask = peer.hold = True
            for kind in ("read", "search"):
                peer.tool = {"kind": kind, "title": "Inspect"}
                tid = adapter.start_turn(TurnRequest("inspect", execution_policy="read_only"))["thread_id"]
                pending = lambda: adapter.get_thread(tid)["pending_approvals"]
                until(pending)
                item, = pending()
                self.assertEqual(item["tool_call"], peer.tool)
                start = len(peer.inbox)
                adapter.answer_approval(tid, item["request_id"], "accept")
                until(lambda: len(peer.inbox) > start)
                self.assertEqual(peer.inbox[start]["result"]["outcome"], {"outcome": "selected", "optionId": "yes"})
                adapter.steer_or_stop(tid, "stop")

    def test_permission_bypass_downgrades_but_retains_instruction(self):
        for aid in PRESETS:
            adapter, peer = self.adapter(aid, skip=True)
            peer.hold = True
            tid = adapter.start_turn(TurnRequest("inspect", execution_policy="read_only"))["thread_id"]
            until(lambda: any(m.get("method") == "session/prompt" for m in peer.inbox))
            self.assertEqual(peer.inbox[-1]["params"]["prompt"][0]["text"], PREFIX + "inspect")
            self.assertEqual(adapter.steer_or_stop(tid, "steer", "again")["policy_enforcement"], "prompt_only")
            adapter.steer_or_stop(tid, "stop")

    def test_custom_prompt_only_switch_does_not_require_session_load(self):
        adapter, peer = self.adapter("custom")
        tid = adapter.start_turn(TurnRequest("first"))["thread_id"]
        until(lambda: tid not in adapter.active)
        second = adapter.start_turn(TurnRequest("inspect", thread_id=tid, execution_policy="read_only"))
        self.assertEqual(second["thread_id"], tid)
        until(lambda: tid not in adapter.active)
        self.assertEqual(len(peer.args), 1)
        self.assertFalse(any(m.get("method") == "session/load" for m in peer.inbox))
        prompts = [m["params"]["prompt"][0]["text"] for m in peer.inbox if m.get("method") == "session/prompt"]
        self.assertEqual(prompts, ["first", PREFIX + "inspect"])

    def test_rpc_429_publishes_failure_without_changing_message(self):
        def respond(pipe, **msg):
            if msg.get("result") == {"stopReason": "end_turn"}:
                del msg["result"]
                msg["error"] = {"code": 429, "message": "Try again later"}
            write_json(pipe, **msg)

        for aid in PRESETS:
            adapter, peer = self.adapter(aid)
            with patch("test_acp_adapter.write_json", respond), \
                    patch.object(adapter.events, "publish", wraps=adapter.events.publish) as publish:
                tid = adapter.start_turn(TurnRequest("test"))["thread_id"]
                until(lambda: any(c.args[0] == "turn.failed" for c in publish.call_args_list))
                failure, = [c for c in publish.call_args_list if c.args[0] == "turn.failed"]
                self.assertEqual(failure.kwargs["thread_id"], tid)
                self.assertEqual(failure.args[1]["code"], "rate_limited")
                self.assertEqual(failure.args[1]["message"], "Try again later")

    def test_rpc_metadata_is_not_an_error_message(self):
        for data in ({"rate_limit": False}, {"quota_exceeded": False, "usage_limit": 10},
                     {"meta": {"status": 429}}, {"trace": "HTTP 429"}, {"error": {"rate_limited": False}}):
            error = _rpc_error(dict(code=401, message="sign in", data=data))
            self.assertEqual((error.status, error.code, str(error)), (503, "auth_required", "sign in"))

    def test_rpc_status_and_normal_error_fidelity(self):
        for code, message, data in (
            (429, "try later", None), ("429", "try later", None), ("resource_exhausted", "try later", None),
            (-32000, "HTTP 429", None), (-32001, "quota exceeded", None), (0, "Rate-limited", None),
            (0, "RESOURCE_EXHAUSTED", None), (0, "Too Many Requests", None),
            (0, "provider", {"status": 429}), (0, "provider", {"code": "insufficient_quota"}),
            (0, "provider", {"message": "rate_limit_exceeded"}),
            (0, "provider", "HTTP 429"), (0, "provider", {"error_code": "rate_limited"}),
            (0, "provider", {"detail": "quota exceeded"}), (0, "provider", {"reason": "rate limited"}),
            (0, "provider", {"error": "RESOURCE_EXHAUSTED"}), (0, "provider", {"error": {"statusCode": 429}}),
            (0, "provider", {"error": {"message": "Too Many Requests"}}),
        ):
            with self.subTest(code=code, message=message, data=data):
                error = _rpc_error(dict(code=code, message=message, data=data))
                self.assertEqual((error.status, error.code, str(error)), (429, "rate_limited", message))
        for code, message, status, expected in (
            (404, "404 not found", 404, "not_found"), (401, "sign in", 503, "auth_required"),
            (504, "timeout", 504, "timed_out"), (409, "busy", 409, "session_busy"),
            (-32800, "cancelled", 400, "cancelled"),
            (-32800, "cancelled after 429 retry", 400, "cancelled"),
            (-32800, "rate_limit_exceeded", 400, "cancelled"),
            (-32601, "method", 400, "unsupported"),
            *((0, msg, 400, "rpc_error") for msg in ("not rate limited", "not a rate limit error", "disk quota",
                "disk quota exceeded", "exit code 429", "process returned 429", "line 429: syntax error",
                "HTTP 4290", "no longer rate limited", "context length exceeded")),
        ):
            error = _rpc_error(dict(code=code, message=message))
            self.assertEqual((error.status, error.code, str(error)), (status, expected, message))
        cancelled_with_quota_data = _rpc_error(dict(code=-32800, message="cancelled during 429", data={"status": 429}))
        self.assertEqual((cancelled_with_quota_data.status, cancelled_with_quota_data.code, str(cancelled_with_quota_data)),
                         (400, "cancelled", "cancelled during 429"))
        exceeded = _rpc_error(dict(code="usage_limit_exceeded", message="Try later"))
        self.assertEqual((exceeded.status, exceeded.code, str(exceeded)), (429, "rate_limited", "Try later"))
        self.assertIsNone(exceeded.retry_after_s)
        with_retry = _rpc_error(dict(code=429, message="Too many requests", data={"retry_after": 3}))
        self.assertEqual((with_retry.status, with_retry.code, with_retry.retry_after_s), (429, "rate_limited", 3.0))

    def test_rpc_429_retry_after_propagates_and_short_backoff_retries_once(self):
        def respond_retry_after(pipe, **msg):
            if msg.get("result") == {"stopReason": "end_turn"}:
                del msg["result"]
                msg["error"] = {"code": 429, "message": "Retry after 12 seconds", "data": {"retry_after": 12}}
            write_json(pipe, **msg)

        adapter, _ = self.adapter("gemini-cli")
        with patch("test_acp_adapter.write_json", respond_retry_after), \
                patch.object(adapter.events, "publish", wraps=adapter.events.publish) as publish:
            tid = adapter.start_turn(TurnRequest("test"))["thread_id"]
            until(lambda: any(c.args[0] == "turn.failed" for c in publish.call_args_list))
            failure, = [c for c in publish.call_args_list if c.args[0] == "turn.failed"]
            self.assertEqual(failure.kwargs["thread_id"], tid)
            self.assertEqual(failure.args[1]["code"], "rate_limited")
            self.assertEqual(failure.args[1]["retry_after_s"], 12.0)
            self.assertIsInstance(failure.args[1]["retry_at"], float)

        # Short transient 429 (<= 5s) on session/new retries at most once; > 5s fails immediately.
        sleeps = []
        attempts = {"new": 0}

        def respond_transient(pipe, **msg):
            res = msg.get("result")
            if isinstance(res, dict) and "sessionId" in res:
                attempts["new"] += 1
                if attempts["new"] == 1:
                    del msg["result"]
                    msg["error"] = {"code": 429, "message": "Slow down", "data": {"retry_after": 1.5}}
            write_json(pipe, **msg)

        adapter2, _ = self.adapter("gemini-cli")
        with patch("test_acp_adapter.write_json", respond_transient), \
                patch("hyperade_adapter_acp.transport.sleep", side_effect=sleeps.append):
            receipt = adapter2.start_turn(TurnRequest("retry ok"))
            self.assertEqual(receipt["status"], "running")
            self.assertEqual(attempts["new"], 2)
            self.assertEqual(sleeps, [1.5])
            until(lambda: receipt["thread_id"] not in adapter2.active)

        sleeps.clear()
        attempts["new"] = 0

        def respond_long_quota(pipe, **msg):
            res = msg.get("result")
            if isinstance(res, dict) and "sessionId" in res:
                attempts["new"] += 1
                del msg["result"]
                msg["error"] = {"code": 429, "message": "Quota exhausted", "data": {"retry_after": 30}}
            write_json(pipe, **msg)

        adapter3, _ = self.adapter("gemini-cli")
        with patch("test_acp_adapter.write_json", respond_long_quota), \
                patch("hyperade_adapter_acp.transport.sleep", side_effect=sleeps.append):
            with self.assertRaises(AdapterError) as exc:
                adapter3.start_turn(TurnRequest("no retry"))
            self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.retry_after_s),
                             (429, "rate_limited", 30.0))
            self.assertEqual(attempts["new"], 1)
            self.assertEqual(sleeps, [])
