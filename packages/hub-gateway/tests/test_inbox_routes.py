"""HTTP, concurrency, restart, and full-chain filtering tests for the Decision Inbox."""

from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, Thread
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_state_store import inbox, tasks
from test_hub_gateway import TOKEN, read_events, request, running


AGENT = "/api/nodes/local/agents/codex"


def approval_event(request_id="req-1", *, thread_id="t1", adapter_id="codex", **payload):
    return {
        "type": "turn.approval_required",
        "ts": utc_now(),
        "node_id": "local",
        "adapter_id": adapter_id,
        "thread_id": thread_id,
        "payload": {"request_id": request_id, **payload},
    }


class InboxRoutesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @contextmanager
    def hub(self, handler=None, **kwargs):
        node = UnavailableNode()
        if handler is not None:
            node.request = handler
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            gateway = Gateway(data_dir=self.root, local_node=node, **kwargs)
            with running(GatewayServer(("127.0.0.1", 0), gateway, token=TOKEN)) as server:
                self.port = server.server_port
                yield gateway

    def api(self, method, path, body=None, status=200, **kwargs):
        actual, _, raw = request(self.port, method, path, body, **kwargs)
        self.assertEqual(actual, status, raw[:512])
        return json.loads(raw)

    def test_auth_validation_demo_and_reason_not_forwarded(self):
        calls = []

        def handle(method, target, headers, body):
            calls.append((method, target, json.loads(body) if body else None))
            return reply({"ok": True})

        with self.hub(handle) as hub:
            self.api("GET", "/api/inbox", status=401, auth=False)
            self.api("POST", "/api/inbox/abc/resolve", {"decision": "accept"}, status=401, auth=False)
            self.assertEqual(self.api("GET", "/api/inbox"), {"items": [], "pending_count": 0})
            self.api("GET", "/api/inbox?status=bogus", status=400)
            self.api("GET", "/api/inbox?extra=1", status=400)
            self.api("GET", "/api/inbox?limit=abc", status=400)

            hub._publish(approval_event("r1", title="Run tests", summary="pytest -q"), demo=False)
            listing = self.api("GET", "/api/inbox?status=pending&limit=10")
            self.assertEqual(listing["pending_count"], 1)
            item = listing["items"][0]
            self.assertEqual((item["title"], item["summary"], item["source"], item["kind"]),
                             ("Run tests", "pytest -q", "adapter", "approval"))

            # Oversized body (> 16 KiB) and overly long reason rejected before settlement.
            self.api("POST", f"/api/inbox/{item['id']}/resolve",
                     {"decision": "accept", "reason": "x" * 20000}, status=413)
            self.api("POST", f"/api/inbox/{item['id']}/resolve",
                     {"decision": "accept", "reason": "x" * 1001}, status=400)
            self.api("POST", f"/api/inbox/{item['id']}/resolve",
                     {"decision": "invalid"}, status=400)
            self.api("POST", "/api/inbox/missing-id/resolve", {"decision": "accept"}, status=404)
            self.assertEqual(len(calls), 0)

            cursor = hub.log.cursor()
            res = self.api("POST", f"/api/inbox/{item['id']}/resolve",
                           {"decision": "decline", "reason": "skip for now"})
            self.assertEqual(res["ok"], True)
            self.assertEqual(res["status"], "declined")
            self.assertEqual(res["reason_forwarded"], False)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][2], {"request_id": "r1", "decision": "decline"})
            # Reason persisted in DB even though adapter cannot receive it.
            with hub.store.transaction() as db:
                row = inbox.get_item(db, item["id"])
                self.assertEqual((row["status"], row["reason"]), ("declined", "skip for now"))
                # Declining does NOT force parent task to ABORTED.
                task = tasks.list_tasks(db)[0]
                self.assertEqual(task["state"], "RUNNING")

            evt, = read_events(self.port, f"/api/events?since={cursor}", 1)
            self.assertEqual((evt["type"], evt["payload"]), ("inbox.updated", {"pending_count": 0}))

            # Demo mode returns empty list and refuses resolve.
            hub.toggle_demo(True)
            self.assertEqual(self.api("GET", "/api/inbox"), {"items": [], "pending_count": 0})
            self.api("POST", f"/api/inbox/{item['id']}/resolve", {"decision": "accept"}, status=409)

    def test_concurrent_inbox_resolves_only_dispatch_once(self):
        entered = Event()
        release = Event()
        call_count = 0
        count_lock = Lock()
        locks_free = []

        def slow_node(method, target, headers, body):
            nonlocal call_count
            with count_lock:
                call_count += 1
            entered.set()
            release.wait(timeout=5)
            return reply({"ok": True})

        with self.hub(slow_node) as hub:
            hub._publish(approval_event("race-1", title="Deploy", summary="Check"), demo=False)
            item_id = self.api("GET", "/api/inbox")["items"][0]["id"]
            gate = Barrier(2)
            out = [None, None]
            first_done = Event()

            def call(idx):
                gate.wait()
                out[idx] = self.api("POST", f"/api/inbox/{item_id}/resolve", {"decision": "accept"})
                first_done.set()

            t1 = Thread(target=call, args=(0,))
            t2 = Thread(target=call, args=(1,))
            t1.start()
            t2.start()
            self.assertTrue(entered.wait(timeout=5))
            # While the winning request is blocked awaiting the node, neither DB lock nor Hub lock
            # is held, and the losing concurrent request returns already_settled immediately.
            self.assertTrue(first_done.wait(timeout=5))
            got_db = hub.store._lock.acquire(timeout=1.0)
            if got_db:
                hub.store._lock.release()
            got_hub = hub.lock.acquire(timeout=1.0)
            if got_hub:
                hub.lock.release()
            locks_free.extend([got_db, got_hub])
            release.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(call_count, 1)
            self.assertEqual(locks_free, [True, True])
            settled_flags = sorted(bool(r.get("already_settled")) for r in out)
            self.assertEqual(settled_flags, [False, True])
            loser = next(r for r in out if r.get("already_settled"))
            self.assertIn(loser["status"], ("resolving", "accepted"))

    def test_approve_route_and_inbox_resolve_race_share_claim(self):
        entered = Event()
        release = Event()
        calls = 0

        def slow_node(method, target, headers, body):
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=5)
            return reply({"ok": True})

        with self.hub(slow_node) as hub:
            hub._publish(approval_event("race-2", title="Edit", summary="file.py"), demo=False)
            item_id = self.api("GET", "/api/inbox")["items"][0]["id"]
            gate = Barrier(2)
            inbox_res = {}
            approve_res = {}

            def via_inbox():
                gate.wait()
                inbox_res["data"] = self.api("POST", f"/api/inbox/{item_id}/resolve", {"decision": "accept"})

            def via_approve():
                gate.wait()
                approve_res["data"] = self.api("POST", AGENT + "/threads/t1/approve",
                                               {"request_id": "race-2", "decision": "accept"})

            t1 = Thread(target=via_inbox)
            t2 = Thread(target=via_approve)
            t1.start()
            t2.start()
            self.assertTrue(entered.wait(timeout=5))
            release.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(calls, 1)
            self.assertEqual(
                sorted([bool(inbox_res["data"].get("already_settled")),
                        bool(approve_res["data"].get("already_settled"))]),
                [False, True],
            )
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, item_id)["status"], "accepted")

    def test_node_disconnect_timeout_and_5xx_mark_needs_reconcile(self):
        outcomes = [
            ConnectionResetError("node disconnected"),
            TimeoutError("timed out"),
            reply({"error": "upstream"}, 503),
            AdapterError(502, "bad_gateway", "down"),
        ]
        idx = 0

        def failing(method, target, headers, body):
            nonlocal idx
            outcome = outcomes[idx]
            idx += 1
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with self.hub(failing) as hub:
            for i in range(len(outcomes)):
                rid = f"fail-{i}"
                hub._publish(approval_event(rid, thread_id=f"t-{i}", title="Op", summary="Do op"), demo=False)
                item_id = next(x["id"] for x in self.api("GET", "/api/inbox")["items"] if x["request_id"] == rid)
                status, _, raw = request(self.port, "POST", f"/api/inbox/{item_id}/resolve", {"decision": "accept"})
                self.assertGreaterEqual(status, 500)
                body = json.loads(raw)
                self.assertEqual(body["status"], "needs_reconcile")
                with hub.store.transaction() as db:
                    self.assertEqual(inbox.get_item(db, item_id)["status"], "needs_reconcile")
            self.assertEqual(idx, len(outcomes))
            self.assertEqual(self.api("GET", "/api/inbox")["pending_count"], 0)

    def test_sensitive_sample_filtered_across_db_detail_sse_notify_and_blocked(self):
        secret = "sk-live-supersecret999888"
        oauth = "https://auth.example.com/oauth/authorize?client_id=1"
        detail_payload = {
            "id": "t1",
            "title": "Chat",
            "messages": [],
            "pending_approvals": [{
                "request_id": "sec-1",
                "title": f"Use {secret}",
                "summary": f"Open {oauth} and paste your API key",
                "command": ["curl", "-H", f"Authorization: Bearer {secret}"],
            }],
        }
        node = Mock(side_effect=lambda method, target, headers, body: reply(detail_payload if method == "GET" else {"ok": True}))

        with self.hub(node) as hub:
            hub.notify_store.update({
                "enabled": True,
                "events": ["turn.approval_required"],
                "channels": [{"type": "webhook", "url": "https://notify.example/hook"}],
            })
            cursor = hub.log.cursor()
            hub._publish(approval_event(
                "sec-1",
                title=f"Use {secret}",
                summary=f"Open {oauth} and paste your API key",
                command=["curl", "-H", f"Authorization: Bearer {secret}"],
                tool_call={"title": "login", "rawInput": {"api_key": secret}},
            ), demo=False)

            # 1. SSE stream is sanitized.
            sse_events = read_events(self.port, f"/api/events?since={cursor}", 2)
            sse_blob = json.dumps(sse_events)
            self.assertNotIn(secret, sse_blob)
            self.assertNotIn("oauth/authorize", sse_blob)

            # 2. DB (events, outbox, decision_items) is sanitized.
            with hub.store.transaction() as db:
                ev_blob = "\n".join(r[0] for r in db.execute("SELECT payload_json FROM events"))
                out_blob = "\n".join(r[0] for r in db.execute("SELECT payload_json FROM outbox"))
                items = inbox.list_items(db)
            self.assertNotIn(secret, ev_blob)
            self.assertNotIn("oauth/authorize", ev_blob)
            self.assertNotIn(secret, out_blob)
            self.assertNotIn("oauth/authorize", out_blob)
            self.assertEqual(len(items), 1)
            item = items[0]
            self.assertTrue(item["filtered"])
            self.assertEqual(item["title"], inbox.FILTERED_PLACEHOLDER)
            self.assertEqual(item["summary"], inbox.FILTERED_PLACEHOLDER)

            # 3. GET thread detail is sanitized.
            detail = self.api("GET", AGENT + "/threads/t1")
            detail_blob = json.dumps(detail)
            self.assertNotIn(secret, detail_blob)
            self.assertNotIn("oauth/authorize", detail_blob)
            self.assertTrue(detail["pending_approvals"][0]["filtered"])

            # 4. Accept, answer, non-empty answer, and credential-bearing reason are all blocked with 403.
            for bad_body in (
                {"decision": "accept"},
                {"decision": "answer", "answer": "anything"},
                {"decision": "decline", "answer": "smuggled"},
                {"decision": "decline", "reason": f"here is {secret}"},
            ):
                err = self.api("POST", f"/api/inbox/{item['id']}/resolve", bad_body, status=403)
                self.assertEqual(err["error"], "filtered_decision_blocked")
            # Legacy /approve accept is also blocked.
            err2 = self.api("POST", AGENT + "/threads/t1/approve",
                            {"request_id": "sec-1", "decision": "accept"}, status=403)
            self.assertEqual(err2["error"], "filtered_decision_blocked")

            # 5. Decline without credential-bearing reason succeeds safely.
            ok = self.api("POST", f"/api/inbox/{item['id']}/resolve",
                          {"decision": "decline", "reason": "untrusted prompt"})
            self.assertEqual(ok["status"], "declined")

    def test_mcp_cancelled_on_restart_and_adapter_preserved(self):
        with self.hub(lambda *_: reply({"ok": True})) as hub:
            mcp_item = hub.record_decision(
                source="mcp", kind="approval", node_id="local", adapter_id="mcp",
                thread_id="sess-1", request_id="mcp-1", title="MCP tool", summary="Run tool",
                handler=lambda *_: {"reason_forwarded": True},
            )
            hub._publish(approval_event("adp-1", title="Keep me", summary="Still pending"), demo=False)
            self.assertEqual(self.api("GET", "/api/inbox")["pending_count"], 2)

        with self.hub(lambda *_: reply({"ok": True})) as hub:
            listing = self.api("GET", "/api/inbox")
            self.assertEqual(listing["pending_count"], 1)
            self.assertEqual(listing["items"][0]["request_id"], "adp-1")
            with hub.store.transaction() as db:
                row = inbox.get_item(db, mcp_item["id"])
                self.assertEqual((row["status"], row["reason"]), ("cancelled", "hub_restarted"))

    def test_mcp_live_handler_and_codex_question_mapping(self):
        seen_mcp = []
        seen_node = []

        def node_handler(method, target, headers, body):
            seen_node.append(json.loads(body))
            return reply({"ok": True})

        with self.hub(node_handler) as hub:
            mcp_item = hub.record_decision(
                source="mcp", kind="approval", node_id="local", adapter_id="mcp",
                thread_id="sess-2", request_id="mcp-live", title="Allow MCP", summary="Read file",
                handler=lambda item, dec, reason, ans: seen_mcp.append((item["id"], dec, reason)) or {"reason_forwarded": True},
            )
            res = self.api("POST", f"/api/inbox/{mcp_item['id']}/resolve",
                           {"decision": "accept", "reason": "approved by operator"})
            self.assertEqual((res["status"], res["reason_forwarded"]), ("accepted", True))
            self.assertEqual(seen_mcp, [(mcp_item["id"], "accept", "approved by operator")])

            hub._publish(approval_event(
                "q-1", method="item/tool/requestUserInput",
                questions=[{"id": "env", "question": "Target environment?"}],
            ), demo=False)
            q_item = self.api("GET", "/api/inbox")["items"][0]
            self.assertEqual(q_item["kind"], "question")
            q_res = self.api("POST", f"/api/inbox/{q_item['id']}/resolve",
                             {"decision": "answer", "answer": "staging"})
            self.assertEqual(q_res["status"], "accepted")
            self.assertEqual(seen_node[-1], {"request_id": "q-1", "decision": {"env": {"answers": ["staging"]}}})

    def test_external_mcp_approval_unified_settlement_and_filtering(self):
        dispatched = []
        with self.hub(lambda *_: reply({"ok": True})) as hub:
            hub.notify_store.dispatch_event = lambda ev: dispatched.append(ev)
            # 1. Created via MCP external approval -> visible in inbox -> resolved via inbox.
            created = self.api("POST", "/api/approvals/external",
                               {"title": "Deploy", "summary": "Push staging", "risk_level": "high"}, status=201)
            aid = created["id"]
            items = self.api("GET", "/api/inbox")["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual((items[0]["source"], items[0]["request_id"]), ("mcp", aid))
            res = self.api("POST", f"/api/inbox/{items[0]['id']}/resolve", {"decision": "accept"})
            self.assertEqual(res["status"], "accepted")
            self.assertEqual(self.api("GET", f"/api/approvals/external/{aid}")["status"], "approved")
            err = self.api("POST", f"/api/approvals/external/{aid}/respond", {"decision": "deny"}, status=409)
            self.assertEqual(err["error"], "approval_already_resolved")

            # 2. Resolved via legacy /respond -> settled in inbox; cancel -> cancelled in inbox.
            c2 = self.api("POST", "/api/approvals/external",
                          {"title": "Run check", "summary": "Lint repo", "risk_level": "low"}, status=201)
            self.api("POST", f"/api/approvals/external/{c2['id']}/respond", {"decision": "deny"})
            with hub.store.transaction() as db:
                r2 = inbox.get_by_request(db, source="mcp", node_id="hub", adapter_id="mcp",
                                          thread_id="mcp", request_id=c2["id"])
                self.assertEqual(r2["status"], "declined")

            c3 = self.api("POST", "/api/approvals/external",
                          {"title": "Cancel me", "summary": "Temp step", "risk_level": "low"}, status=201)
            self.api("POST", f"/api/approvals/external/{c3['id']}/cancel", {})
            self.assertEqual(self.api("GET", "/api/inbox")["pending_count"], 0)

            # 3. Sensitive MCP approval filtered across DB/GET/SSE/notify and blocked on both routes.
            secret = "sk-live-secret999999"
            cs = self.api("POST", "/api/approvals/external",
                          {"title": "Need key", "summary": f"Use {secret}", "risk_level": "high"}, status=201)
            sid = cs["id"]
            inbox_s = self.api("GET", "/api/inbox")["items"][0]
            self.assertTrue(inbox_s["filtered"])
            self.assertNotIn(secret, json.dumps(inbox_s))
            detail_s = self.api("GET", f"/api/approvals/external/{sid}")
            self.assertNotIn(secret, json.dumps(detail_s))
            self.assertNotIn(secret, json.dumps(dispatched[-1]))
            with hub.store.transaction() as db:
                ev_blob = "\n".join(r[0] for r in db.execute("SELECT payload_json FROM events"))
                out_blob = "\n".join(r[0] for r in db.execute("SELECT payload_json FROM outbox"))
            self.assertNotIn(secret, ev_blob)
            self.assertNotIn(secret, out_blob)
            self.api("POST", f"/api/inbox/{inbox_s['id']}/resolve", {"decision": "accept"}, status=403)
            self.api("POST", f"/api/approvals/external/{sid}/respond", {"decision": "approve"}, status=403)
            self.api("POST", f"/api/approvals/external/{sid}/respond", {"decision": "deny"}, status=200)


if __name__ == "__main__":
    unittest.main()
