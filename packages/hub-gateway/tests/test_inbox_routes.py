"""HTTP, concurrency, restart, and full-chain filtering tests for the Decision Inbox."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, Thread
from time import time
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_hub_gateway import inbox_service
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_state_store import inbox, tasks
from test_hub_gateway import TOKEN, read_events, request, running


AGENT = "/api/nodes/local/agents/codex"
EXTERNAL = "/api/approvals/external"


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
                code, _, raw = request(self.port, "POST", f"/api/inbox/{item_id}/resolve", {"decision": "accept"})
                out[idx] = code, json.loads(raw)
                first_done.set()

            t1 = Thread(target=call, args=(0,))
            t2 = Thread(target=call, args=(1,))
            t1.start()
            t2.start()
            self.assertTrue(entered.wait(timeout=5))
            # While the winning request is blocked awaiting the node, neither DB lock nor Hub lock
            # is held, and the losing concurrent request reports an unconfirmed claim immediately.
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
            self.assertEqual(sorted(code for code, _ in out), [200, 409])
            self.assertEqual(dict(out)[409], {"ok": False, "error": "approval_in_progress",
                                             "already_settled": False, "in_progress": True, "status": "resolving"})
            self.assertEqual(dict(out)[200]["status"], "accepted")
            self.assertFalse(dict(out)[200]["already_settled"])
            retry = self.api("POST", f"/api/inbox/{item_id}/resolve", {"decision": "decline"})
            self.assertTrue(retry["already_settled"])
            self.assertEqual(retry["status"], "accepted")
            self.assertEqual(call_count, 1)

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

        with self.hub(slow_node) as hub, ThreadPoolExecutor(max_workers=1) as pool:
            for legacy_first in (False, True):
                entered.clear()
                release.clear()
                tid = "t2" if legacy_first else "t1"
                hub._publish(approval_event("race-2", thread_id=tid, title="Edit", summary="file.py"), demo=False)
                item_id = self.api("GET", "/api/inbox")["items"][0]["id"]
                routes = [(f"/api/inbox/{item_id}/resolve", {"decision": "accept"}),
                          (AGENT + f"/threads/{tid}/approve", {"request_id": "race-2", "decision": "accept"})]
                if legacy_first:
                    routes.reverse()
                first = pool.submit(self.api, "POST", *routes[0])
                try:
                    self.assertTrue(entered.wait(timeout=3))
                    other = self.api("POST", *routes[1], status=409)
                    self.assertTrue(other["in_progress"])
                    self.assertFalse(other["ok"] or other["already_settled"])
                finally:
                    release.set()
                winner = first.result(timeout=3)
                if legacy_first:
                    self.assertEqual(winner, {"ok": True})  # Native receipt is passed through.
                else:
                    self.assertEqual(winner["status"], "accepted")
                    self.assertFalse(winner["already_settled"])
                with hub.store.transaction() as db:
                    self.assertEqual(inbox.get_item(db, item_id)["status"], "accepted")
            self.assertEqual(calls, 2)

    def test_external_approval_is_in_progress_until_the_mirror_commits(self):
        with self.hub() as hub, ThreadPoolExecutor(1) as pool:
            aid = hub.approvals.create({"title": "Review", "summary": "Change", "risk_level": "high"})["id"]
            item, = hub.list_inbox({})["items"]
            path = f"{EXTERNAL}/{aid}/respond"
            entered, release = Event(), Event()
            respond = hub.approvals.respond

            def pause(*args):
                result = respond(*args)
                entered.set()
                release.wait(5)
                return result

            with patch.object(hub.approvals, "respond", side_effect=pause) as action:
                first = pool.submit(self.api, "POST", path, {"decision": "deny"})
                try:
                    self.assertTrue(entered.wait(2))
                    for url, body in ((path, {"decision": "approve"}), (f"{EXTERNAL}/{aid}/cancel", {})):
                        other = self.api("POST", url, body, 409)
                        self.assertEqual(other, {"error": "approval_in_progress", "status": "resolving",
                                                 "ok": False, "in_progress": True, "already_settled": False})
                    other = self.api("POST", f"/api/inbox/{item['id']}/resolve", {"decision": "accept"}, 409)
                    self.assertTrue(other["in_progress"])
                    self.assertFalse(other["ok"] or other["already_settled"])
                finally:
                    release.set()
                self.assertEqual(first.result(2)["status"], "denied")
                self.assertEqual(self.api("POST", path, {"decision": "approve"}, 409)["error"],
                                 "approval_already_resolved")
                action.assert_called_once()

    def test_external_respond_phase_one_failure_keeps_the_approval_pending(self):
        with self.hub() as hub:
            aid = hub.approvals.create({"title": "Review", "summary": "Change", "risk_level": "high"})["id"]
            item, = hub.list_inbox({})["items"]
            path = f"{EXTERNAL}/{aid}/respond"
            with patch.object(hub.approvals, "respond", wraps=hub.approvals.respond) as action:
                for step in ("get_item", "claim_resolving"):
                    with self.subTest(step=step), patch.object(inbox, step, side_effect=sqlite3.OperationalError("busy")):
                        result = self.api("POST", path, {"decision": "approve"}, 503)
                        self.assertEqual(result, {"ok": False, "error": "inbox_unavailable",
                                                  "action_completed": False, "projection_confirmed": False,
                                                  "already_settled": False})
                action.assert_not_called()
            self.assertEqual(hub.approvals.get(aid)["status"], "pending")
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, item["id"])["status"], "pending")

    def test_external_respond_preserves_unconfirmed_action_receipt(self):
        with self.hub() as hub:
            aid = hub.approvals.create({"title": "Review", "summary": "Change", "risk_level": "high"})["id"]
            path = f"{EXTERNAL}/{aid}"
            finalize = inbox.finalize

            def fail(db, item_id, status, **kwargs):
                if status == "declined":
                    raise sqlite3.OperationalError("busy")
                return finalize(db, item_id, status, **kwargs)

            with (patch.object(inbox, "finalize", fail),
                  patch.object(hub.approvals, "respond", wraps=hub.approvals.respond) as action):
                result = self.api("POST", path + "/respond", {"decision": "deny"}, 503)
                self.assertEqual((result["error"], result["status"]), ("needs_reconcile", "needs_reconcile"))
                self.assertTrue(result["action_completed"])
                self.assertFalse(result["ok"] or result["projection_confirmed"] or result["already_settled"])
                self.assertEqual(hub.approvals.get(aid)["status"], "denied")
                for route, body in (("/respond", {"decision": "approve"}), ("/cancel", {})):
                    self.assertEqual(self.api("POST", path + route, body, 503)["error"], "needs_reconcile")
                action.assert_called_once()

    def test_mirror_read_error_cannot_prevent_revocation_or_confirm_terminal_state(self):
        with self.hub() as hub:
            cid = "ext-" + "b" * 24
            aid = hub.approvals.create(dict(title="Check", summary="Test", risk_level="low", client_id=cid))["id"]
            with patch.object(inbox, "get_by_request", side_effect=sqlite3.OperationalError("busy")):
                for route, body in ((f"{cid}/cancel", {}), (f"{aid}/respond", {"decision": "approve"})):
                    result = self.api("POST", f"{EXTERNAL}/{route}", body, 503)
                    self.assertEqual(result["error"], "needs_reconcile")
                    self.assertFalse(result["projection_confirmed"] or result["already_settled"])
                    self.assertTrue(result["action_completed"])
                    self.assertEqual(hub.approvals.get(aid)["status"], "cancelled")
            self.assertEqual(self.api("POST", f"{EXTERNAL}/{cid}/cancel", {})["status"], "cancelled")

    def test_unconfirmed_finalization_never_acknowledges_or_repeats_the_action(self):
        node = Mock(return_value=reply({"ok": True}))
        handler = Mock(return_value={})
        finalize = inbox.finalize

        def failed(db, item_id, status, **kwargs):
            if status == "accepted":
                raise sqlite3.OperationalError("busy")
            return finalize(db, item_id, status, **kwargs)

        with self.hub(node) as hub:
            hub._publish(approval_event("failed-mirror", title="Change", summary="Check"), demo=False)
            adapter, = hub.list_inbox({})["items"]
            room = hub.record_decision(source="room", kind="approval", node_id="local", adapter_id="room",
                                       thread_id="r", request_id="local", handler=handler)
            for item, failure in ((room, failed), (adapter, lambda *_a, **_kw: (False, None))):
                path = f"/api/inbox/{item['id']}/resolve"
                with self.subTest(source=item["source"]), patch.object(inbox, "finalize", side_effect=failure):
                    result = self.api("POST", path, {"decision": "accept"}, 503)
                    self.assertTrue(result["action_completed"])
                    self.assertFalse(result["ok"] or result["projection_confirmed"])
                    self.assertEqual(result["error"], "needs_reconcile")
                    self.assertNotEqual(result["status"], "accepted")
                if item is room:
                    again = self.api("POST", path, {"decision": "accept"})
                    self.assertTrue(again["already_settled"])
                    self.assertEqual(again["status"], "needs_reconcile")
                else:
                    self.assertTrue(self.api("POST", path, {"decision": "accept"}, 409)["in_progress"])
            node.assert_called_once()
            handler.assert_called_once()

    def test_adapter_projection_exception_never_reopens_a_successful_action(self):
        node = Mock(return_value=reply({"ok": True}))
        with self.hub(node) as hub:
            hub._publish(approval_event("projection", title="Change"), demo=False)
            item, = hub.list_inbox({})["items"]
            path = AGENT + "/threads/t1/approve"
            body = {"request_id": "projection", "decision": "accept"}
            with patch.object(hub.log, "project", side_effect=sqlite3.OperationalError("busy")):
                result = self.api("POST", path, body, 503)
            self.assertTrue(result["action_completed"])
            self.assertFalse(result["projection_confirmed"])
            self.assertEqual(result["status"], "needs_reconcile")
            self.assertTrue(self.api("POST", path, body, 503)["already_settled"])
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, item["id"])["status"], "needs_reconcile")
            node.assert_called_once()

    def test_queued_projection_replays_task_but_not_approval_before_unconfirmed(self):
        node = Mock(return_value=reply({"ok": True}))
        failed, replayed = Event(), Event()
        answer, unconfirmed = tasks.answer, inbox_service._unconfirmed

        def fail_once(*args, **kwargs):
            answer(*args, **kwargs)
            if not failed.is_set():
                failed.set()
                raise sqlite3.OperationalError("busy")
            replayed.set()

        def after_replay(*args, **kwargs):
            # Let the real reconciler take the queued callback before settlement.
            self.assertTrue(replayed.wait(3))
            return unconfirmed(*args, **kwargs)

        with self.hub(node) as hub:
            hub._publish(approval_event("replay", title="Change"), demo=False)
            item, = hub.list_inbox({})["items"]
            with (patch.object(tasks, "answer", fail_once),
                  patch.object(inbox_service, "_unconfirmed", after_replay)):
                result = self.api("POST", f"/api/inbox/{item['id']}/resolve", {"decision": "accept"}, 503)
            self.assertEqual((result["error"], result["status"]), ("needs_reconcile", "needs_reconcile"))
            self.assertTrue(result["action_completed"])
            self.assertFalse(result["projection_confirmed"])
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, item["id"])["status"], "needs_reconcile")
                self.assertEqual(tasks.list_tasks(db)[0]["state"], "RUNNING")
            node.assert_called_once()

    def test_negative_receipts_cannot_approve_or_implicitly_replay(self):
        node, handler = Mock(), Mock()
        with self.hub(node) as hub:
            for i, receipt in enumerate((False, {"ok": False, "error": "unknown"})):
                tid = f"t{i}"
                node.return_value = reply(receipt)
                hub._publish(approval_event("negative", thread_id=tid, title="Edit"), demo=False)
                adapter, = hub.list_inbox({})["items"]
                handler.return_value = receipt
                room = hub.record_decision(source="room", kind="approval", node_id="local", adapter_id="room",
                                           thread_id=tid, request_id="negative", handler=handler)
                for item in (adapter, room):
                    path = f"/api/inbox/{item['id']}/resolve"
                    result = self.api("POST", path, {"decision": "accept"}, 503)
                    self.assertEqual(result["status"], "needs_reconcile")
                    self.assertIsNone(result["action_completed"])
                    self.assertTrue(self.api("POST", path, {"decision": "accept"})["already_settled"])
                retry = self.api("POST", AGENT + f"/threads/{tid}/approve",
                                 {"request_id": "negative", "decision": "accept"}, 503)
                self.assertEqual(retry["error"], "needs_reconcile")
                self.assertTrue(retry["already_settled"])
                self.assertFalse(retry["ok"])
            self.assertEqual((node.call_count, handler.call_count), (2, 2))

    def test_only_explicit_non_execution_can_restore_a_negative_handler(self):
        handler = Mock(side_effect=[{"ok": False, "executed": False}, {"ok": True}])
        with self.hub() as hub:
            item = hub.record_decision(source="room", kind="approval", node_id="local", adapter_id="room",
                                       thread_id="t", request_id="r", handler=handler)
            path = f"/api/inbox/{item['id']}/resolve"
            self.assertEqual(self.api("POST", path, {"decision": "accept"}, 409)["status"], "pending")
            self.assertEqual(self.api("POST", path, {"decision": "decline"})["status"], "declined")
            self.assertEqual(handler.call_count, 2)

    def test_node_disconnect_timeout_and_5xx_mark_needs_reconcile(self):
        outcomes = [
            ConnectionResetError("node disconnected"),
            TimeoutError("timed out"),
            ValueError("malformed remote response"),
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

    def test_non_success_receipt_reporting_execution_cannot_reopen_the_claim(self):
        node = Mock()
        with self.hub(node) as hub:
            for flag in ("executed", "action_completed"):
                node.return_value = reply({"error": "rejected", flag: True}, 409)
                hub._publish(approval_event(flag, title="Run tests"), demo=False)
                item, = hub.list_inbox({})["items"]
                path = f"/api/inbox/{item['id']}/resolve"
                result = self.api("POST", path, {"decision": "accept"}, 503)
                self.assertEqual(result["status"], "needs_reconcile")
                self.assertTrue(result["action_completed"])
                self.assertTrue(self.api("POST", path, {"decision": "accept"})["already_settled"])
            self.assertEqual(node.call_count, 2)

    def test_only_definite_rejections_can_be_retried(self):
        node = Mock()
        with self.hub(node) as hub:
            for code in (400, 403, 409, 422, 404, 408, 429):
                for raises in (False, True):
                    rid = f"p-{code}-{raises}"
                    hub._publish(approval_event(rid, title="Run tests"), demo=False)
                    item = self.api("GET", "/api/inbox")["items"][0]
                    path = f"/api/inbox/{item['id']}/resolve"
                    node.side_effect = AdapterError(code, "rejected", "test") if raises else None
                    node.return_value = reply({"error": "rejected"}, code)
                    result = self.api("POST", path, {"decision": "accept"}, status=code)
                    state = "cancelled" if code == 404 else "needs_reconcile" if code in (408, 429) else "pending"
                    self.assertEqual(result["status"], state)
                    with hub.store.transaction() as db:
                        row = inbox.get_item(db, item["id"])
                        self.assertEqual(row["status"], state)
                        if code == 404:
                            self.assertEqual(row["reason"], "approval_not_found")
                    node.reset_mock(side_effect=True)
                    node.return_value = reply({"ok": True})
                    retry = self.api("POST", path, {"decision": "decline"})
                    self.assertEqual(retry["already_settled"], state != "pending")
                    self.assertEqual(node.call_count, int(state == "pending"))

    def test_local_unexpected_exception_is_not_a_pending_retry(self):
        with self.hub() as hub:
            handler = Mock(side_effect=ValueError("unexpected"))
            item = hub.record_decision(source="room", kind="approval", node_id="local", adapter_id="room",
                                       thread_id="t", request_id="r", handler=handler)
            path = f"/api/inbox/{item['id']}/resolve"
            self.assertEqual(self.api("POST", path, {"decision": "accept"}, 502)["status"], "needs_reconcile")
            self.assertEqual(self.api("POST", path, {"decision": "accept"})["status"], "needs_reconcile")
            handler.assert_called_once()
            self.assertNotIn(item["id"], hub._decision_handlers)

    def test_missing_mirror_uses_task_prompt_not_post_and_requires_request_id(self):
        node = Mock(return_value=reply({"ok": True}))
        with self.hub(node) as hub:
            path = AGENT + "/threads/t1/approve"
            with patch("hyperade_hub_gateway.inbox_service.observe_published"):
                hub._publish(approval_event("s", source={"kind": [{"token": "hidden"}]}), demo=False)
                hub._publish(dict(approval_event("plain", questions=[{"question": "Continue?"}]),
                                  type="turn.question"), demo=False)
                hub._publish(dict(approval_event(), type="thread.updated",
                                  payload={"pending_approvals": [{"request_id": "s"}, {"request_id": "plain"}]}),
                             demo=False)
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)
            for rid in (None, "", "unknown"):
                self.api("POST", path, {"request_id": rid, "decision": "accept"}, 404)
            blocked = self.api("POST", path, {"request_id": "s", "decision": "accept"}, 403)
            self.assertEqual(blocked["error"], "filtered_decision_blocked")
            node.assert_not_called()
            ok = {"request_id": "plain", "decision": "accept"}
            self.api("POST", path, ok)
            self.assertTrue(self.api("POST", path, ok)["already_settled"])
            node.assert_called_once()
            rows = {r["request_id"]: r for r in hub.list_inbox({"status": "all"})["items"]}
            self.assertTrue(rows["s"]["filtered"])
            self.assertEqual((rows["plain"]["kind"], rows["plain"]["status"]), ("question", "accepted"))

    def test_incomplete_approvals_are_deny_only_on_live_and_detail_paths(self):
        sent = []
        prompts = [
            {"request_id": "cut", "method": "item/tool/requestUserInput", "truncated": True},
            {"request_id": "partial", "command": "preview", "truncated": True},
            {"request_id": "empty", "method": "item/commandExecution/requestApproval"},
            {"request_id": "metadata", "itemId": "item"},
            {"request_id": "secret", "method": "item/tool/requestUserInput", "has_secret": True,
             "questions": [{"id": "q", "question": "Value?"}]},
        ]

        def node(method, target, headers, body):
            if method == "GET":
                return reply({"pending_approvals": prompts})
            sent.append(json.loads(body))
            return reply({"ok": True})

        with self.hub(node) as hub:
            for prompt in prompts:
                hub._publish(approval_event(thread_id="live", **prompt), demo=False)
            detail = self.api("GET", AGENT + "/threads/detail")
            self.assertTrue(all(p["filtered"] for p in detail["pending_approvals"]))
            items = hub.list_inbox({})["items"]
            self.assertEqual(len(items), 2 * len(prompts))
            for item in items:
                self.assertTrue(item["filtered"])
                path = f"/api/inbox/{item['id']}/resolve"
                url = AGENT + f"/threads/{item['thread_id']}/approve"
                rid = item["request_id"]
                for route, payload in ((path, {"decision": "accept"}),
                                       (path, {"decision": "answer", "answer": "yes"}),
                                       (url, {"request_id": rid, "decision": "accept"}),
                                       (url, {"request_id": rid, "decision": {"approved": False, "answers": {}}})):
                    self.assertEqual(self.api("POST", route, payload, 403)["error"], "filtered_decision_blocked")
                deny = "decline" if item["thread_id"] == "live" else "cancel"
                self.api("POST", path, {"decision": deny})
                self.assertEqual(sent[-1], {"request_id": rid, "decision": deny})
            self.assertEqual(len(sent), len(items))

    def test_truncated_event_without_mirror_cannot_fall_back_to_a_bare_receipt(self):
        node = Mock(return_value=reply({"ok": True}))
        with self.hub(node) as hub:
            hub.log.add(approval_event("cut", method="item/tool/requestUserInput", truncated=True))
            body = {"request_id": "cut", "decision": {"q": {"answers": ["yes"]}}}
            blocked = self.api("POST", AGENT + "/threads/t1/approve", body, 403)
            self.assertEqual(blocked["error"], "filtered_decision_blocked")
            node.assert_not_called()

    def test_legacy_stub_without_a_list_or_run_does_not_exempt_live_bare_prompts(self):
        node = Mock(return_value=reply({"ok": True}))
        with self.hub(node) as hub:
            path = AGENT + "/threads/t1/approve"
            for decision in ("accept", "decline"):
                self.api("POST", path, {"request_id": "legacy", "decision": decision})
            self.assertEqual([c.args[0] for c in node.call_args_list], ["GET", "POST"] * 2)
            node.reset_mock()
            hub._publish(approval_event("bare"), demo=False)
            item, = hub.list_inbox({})["items"]
            self.assertTrue(item["filtered"])
            self.api("POST", path, {"request_id": "bare", "decision": "accept"}, 403)
            node.assert_not_called()

    def test_missing_or_id_only_prompt_requires_authoritative_content(self):
        node = Mock()
        with self.hub(node) as hub:
            path = AGENT + "/threads/t1/approve"
            hub.log.add(approval_event("only-id"))
            with hub.store.transaction() as db:
                # Retain the projection but not the original event, as after pruning.
                tasks.observe(db, approval_event("pruned", title="Review"))
            req = {"request_id": "pruned", "decision": "accept", "summary": "Untrusted"}
            for upstream, expected in ((404, 404), (503, 502), (504, 504)):
                node.return_value = reply({}, upstream)
                self.api("POST", path, req, expected)
            for detail in ({"id": "t1"}, {"pending_approvals": []},
                           {"pending_approvals": [{"request_id": "pruned", "title": " "}]}):
                node.return_value = reply(detail)
                self.api("POST", path, req, 404)
            self.assertEqual(hub.list_inbox({"status": "all"})["items"], [])
            node.return_value = reply({"pending_approvals": [
                {"request_id": "only-id", "title": "Enter your password"},
                {"request_id": "pruned", "summary": "Run tests"},
            ]})
            blocked = self.api("POST", path, dict(req, request_id="only-id"), 403)
            self.assertEqual(blocked["error"], "filtered_decision_blocked")
            self.assertEqual([c.args[0] for c in node.call_args_list], ["GET"] * 7)
            self.assertTrue(node.call_args.args[1].endswith("/threads/t1"))
            node.reset_mock()
            node.return_value = reply({"ok": True})
            self.api("POST", path, req)
            self.assertTrue(self.api("POST", path, req)["already_settled"])
            node.assert_called_once()
            rows = {r["request_id"]: r for r in hub.list_inbox({"status": "all"})["items"]}
            self.assertTrue(rows["only-id"]["filtered"])
            self.assertEqual((rows["pruned"]["summary"], rows["pruned"]["status"]), ("Run tests", "accepted"))

    def test_detail_repairs_filters_and_reconciles_only_explicit_pending_lists(self):
        secret = "sk-live-detail-secret"
        detail = {"id": "t/1", "pending_approvals": [
            {"request_id": "s", "title": secret}, {"approval_id": "live", "title": "Check"},
            {"request_id": "busy", "title": "Build"},
        ]}
        node = Mock(side_effect=lambda *args: reply(detail))
        with self.hub(node) as hub:
            path = AGENT + "/threads/t%2F1"
            result = self.api("GET", path)
            self.assertNotIn(secret, json.dumps(result))
            rows = {r["request_id"]: r for r in hub.list_inbox({})["items"]}
            self.assertEqual(set(rows), {"s", "live", "busy"})
            self.assertTrue(rows["s"]["filtered"])
            self.assertEqual([rows["s"][k] for k in ("node_id", "adapter_id", "thread_id", "epoch")],
                             ["local", "codex", "t/1", 1])
            self.api("POST", path + "/approve", {"request_id": "s", "decision": "accept"}, 403)
            self.api("POST", path + "/approve", {"request_id": "missing", "decision": "accept"}, 404)
            self.assertTrue(all(call.args[0] == "GET" for call in node.call_args_list))
            del detail["pending_approvals"]
            self.api("GET", path)
            self.assertEqual(hub.list_inbox({})["pending_count"], 3)
            with hub.store.transaction() as db:
                inbox.claim_resolving(db, rows["busy"]["id"])
            cursor = hub.log.cursor()
            detail["pending_approvals"] = [{"approval_id": "live"}]
            self.api("GET", path)
            event, = read_events(self.port, f"/api/events?since={cursor}", 1)
            self.assertEqual((event["type"], event["payload"]["pending_count"]), ("inbox.updated", 1))
            detail["pending_approvals"] = []
            self.api("GET", path)
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)
            with hub.store.transaction() as db:
                self.assertEqual(inbox.get_item(db, rows["busy"]["id"])["status"], "resolving")
                self.assertEqual(inbox.get_item(db, rows["live"]["id"])["status"], "cancelled")

    def test_unbound_turn_end_leaves_detail_only_approvals_for_reconciliation(self):
        node = Mock(return_value=reply({"turn_id": "T2", "pending_approvals": [
            {"request_id": "new", "turn_id": "T2", "summary": "Check"},
        ]}))
        with self.hub(node) as hub:
            path = AGENT + "/threads/t1"
            self.api("GET", path)
            for kind in ("turn.completed", "turn.failed", "turn.stopped"):
                hub._publish(dict(approval_event(), type=kind, payload={"turn_id": "T1"}), demo=False)
                self.assertEqual(hub.list_inbox({})["pending_count"], 1)
            node.return_value = reply({"pending_approvals": []})
            self.api("GET", path)
            item, = hub.list_inbox({"status": "cancelled"})["items"]
            self.assertEqual(item["reason"], "resolved_upstream")

    def test_native_steer_accepts_newer_sequence_but_not_stale_or_foreign_detail(self):
        node = Mock()
        with self.hub(node) as hub:
            turn = {"turn_id": "T", "node_instance_id": "node", "turn_seq": 5}
            # A logical updated_at tick (+1 us) can exceed a same-tick Windows wall clock read.
            with hub.store.transaction() as db, patch.object(tasks, "time", return_value=time() - 1):
                tasks.start(db, ("local", "codex", "t1"), turn, explicit=True)
            path = AGENT + "/threads/t1"
            detail = dict(turn, turn_seq=6, pending_approvals=[{"request_id": "r", "title": "Check"}])
            node.return_value = reply(detail)
            self.api("GET", path)
            for mismatch in ({"turn_seq": 4}, {"node_instance_id": "old"}, {"turn_id": "other"}):
                node.return_value = reply(dict(detail, pending_approvals=[], **mismatch))
                self.api("GET", path)
                item, = hub.list_inbox({})["items"]
                self.assertEqual((item["request_id"], item["epoch"]), ("r", 1))
            node.return_value = reply(dict(detail, pending_approvals=[]))
            self.api("GET", path)
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)

    def test_finished_local_run_allows_new_authoritative_turn_without_reopening(self):
        node = Mock()
        with self.hub(node) as hub:
            for state, end in (("DONE", "turn.completed"), ("ABORTED", "turn.failed")):
                key = ("local", "codex", state)
                turn = {"turn_id": "T1", "node_instance_id": "node", "turn_seq": 5}
                with hub.store.transaction() as db:
                    tasks.start(db, key, turn, explicit=True)
                hub._publish(dict(approval_event(thread_id=state), type=end, payload=turn), demo=False)
                path = AGENT + "/threads/" + state
                req = {"request_id": "new", "decision": "accept"}
                detail = {"node_instance_id": "node", "pending_approvals": []}
                if state == "DONE":
                    detail["turn_seq"] = 6
                else:
                    detail["turn_id"] = "T2"
                node.reset_mock(side_effect=True)
                node.return_value = reply(detail)
                self.api("POST", path + "/approve", req, 404)
                node.assert_called_once()
                detail["pending_approvals"] = [{"request_id": "secret", "title": "Enter your password"}]
                node.return_value = reply(detail)
                blocked = self.api("POST", path + "/approve", dict(req, request_id="secret"), 403)
                self.assertEqual(blocked["error"], "filtered_decision_blocked")
                detail["pending_approvals"].append({"request_id": "new", "summary": "Build"})
                node.side_effect = [reply(detail), reply({"ok": True}), reply(detail)]
                self.api("POST", path + "/approve", req)
                self.api("GET", path)
                self.assertTrue(self.api("POST", path + "/approve", req)["already_settled"])
                self.assertEqual([c.args[0] for c in node.call_args_list], ["GET", "GET", "GET", "POST", "GET"])
                with hub.store.transaction() as db:
                    self.assertEqual(inbox.find_adapter_item(db, *key, "secret")["epoch"], 2)
                    item = inbox.find_adapter_item(db, *key, "new")
                    self.assertEqual((item["epoch"], item["status"]), (3, "accepted"))
                    self.assertEqual(next(t for t in tasks.list_tasks(db) if t["thread_id"] == state)["state"], state)

    def test_turn_end_and_stale_detail_cannot_cancel_a_new_turn(self):
        node = Mock()
        with self.hub(node) as hub:
            for kind in ("turn.completed", "turn.failed", "turn.stopped"):
                key = ("local", "codex", kind)
                hub._publish(approval_event("old", thread_id=kind, turn_id="first"), demo=False)
                def advance(*_):
                    with hub.store.transaction() as db:
                        tasks.start(db, key, {"turn_id": "second"}, explicit=True)
                    hub._publish(approval_event("new", thread_id=kind, turn_id="second"), demo=False)
                    return reply({"pending_approvals": []})

                node.side_effect = advance
                self.api("GET", AGENT + "/threads/" + kind)
                end = dict(approval_event(thread_id=kind), type=kind, payload={"turn_id": "first"})
                hub._publish(end, demo=False)
                node.side_effect = None
                node.return_value = reply({"pending_approvals": [{"request_id": "old", "turn_id": "first"}]})
                self.api("GET", AGENT + "/threads/" + kind)
                with hub.store.transaction() as db:
                    current = inbox.find_adapter_item(db, *key, "new")
                    self.assertEqual((current["status"], current["epoch"]), ("pending", 2))
                cursor = hub.log.cursor()
                hub._publish(dict(end, payload={"turn_id": "second"}), demo=False)
                self.assertEqual(hub.log.cursor(), cursor + 2)
                with hub.store.transaction() as db:
                    for rid in ("old", "new"):
                        item = inbox.find_adapter_item(db, *key, rid)
                        self.assertEqual((item["status"], item["reason"]), ("cancelled", kind))

    def test_acp_plain_accept_requires_allow_once_before_claim(self):
        node = Mock(return_value=reply({"ok": True}))
        options = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "no", "kind": "reject_session"}]
        with self.hub(node) as hub:
            hub._publish(approval_event("acp", adapter_id="agy-acp", options=options), demo=False)
            item, = hub.list_inbox({})["items"]
            path = f"/api/inbox/{item['id']}/resolve"
            thread = "/api/nodes/local/agents/agy-acp/threads/t1/approve"
            with patch.object(inbox, "claim_resolving", wraps=inbox.claim_resolving) as claim:
                for url, payload in ((path, {"decision": "accept"}),
                                     (thread, {"request_id": "acp", "decision": "accept"}),
                                     (thread, {"request_id": "acp", "decision": {"approved": True}})):
                    self.assertEqual(self.api("POST", url, payload, 403)["error"], "permanent_approval_forbidden")
                claim.assert_not_called()
            node.assert_not_called()
            result = self.api("POST", path, {"decision": "answer", "answer": {"optionId": "no"}})
            self.assertEqual(result["status"], "declined")
            hub._publish(approval_event("once", adapter_id="agy-acp",
                                        options=options + [{"optionId": "yes", "kind": "allow_once"}]), demo=False)
            self.api("POST", thread, {"request_id": "once", "decision": "accept"})
            self.assertEqual(node.call_count, 2)

    def test_acp_option_kind_is_authoritative_on_both_routes(self):
        node = Mock(return_value=reply({"ok": True}))
        kinds = ("allow_once", "allow", "reject_once", "reject_always", "deny", "reject",
                 "allow_always", "allow_forever", "always")
        options = [{"optionId": f"opt-{i}", "kind": kind} for i, kind in enumerate(kinds)]
        with self.hub(node) as hub:
            for legacy in (True, False):
                for i, kind in enumerate(kinds[:6]):
                    rid = f"acp-{legacy}-{i}"
                    hub._publish(approval_event(rid, adapter_id="agy-acp", options=options), demo=False)
                    item, = hub.list_inbox({})["items"]
                    path = ("/api/nodes/local/agents/agy-acp/threads/t1/approve" if legacy
                            else f"/api/inbox/{item['id']}/resolve")

                    def choose(choice, status):
                        option = {"optionId": choice, "kind": "allow_once"}
                        payload = ({"request_id": rid, "decision": option} if legacy
                                   else {"decision": "answer", "answer": option})
                        return self.api("POST", path, payload, status)

                    node.reset_mock()
                    if i == 0:
                        self.assertEqual(choose("unknown", 400)["error"], "invalid_request")
                        for opt in options[6:]:
                            self.assertEqual(choose(opt["optionId"], 403)["error"], "permanent_approval_forbidden")
                        if not legacy:
                            for decision, answer in (("accept", {"optionId": "opt-6"}), ("answer", "opt-6")):
                                self.api("POST", path, {"decision": decision, "answer": answer}, 403)
                        node.assert_not_called()
                    choose(options[i]["optionId"], 200)
                    node.assert_called_once()
                    with hub.store.transaction() as db:
                        self.assertEqual(inbox.get_item(db, item["id"])["status"],
                                         "accepted" if kind.startswith("allow") else "declined")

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
            hub._publish(approval_event("interrupted", thread_id="t2"), demo=False)
            with hub.store.transaction() as db:
                interrupted = inbox.find_adapter_item(db, "local", "codex", "t2", "interrupted")
                inbox.claim_resolving(db, interrupted["id"])
            self.assertEqual(self.api("GET", "/api/inbox")["pending_count"], 2)

        with self.hub(lambda *_: reply({"ok": True})) as hub:
            listing = self.api("GET", "/api/inbox")
            self.assertEqual(listing["pending_count"], 1)
            self.assertEqual(listing["items"][0]["request_id"], "adp-1")
            with hub.store.transaction() as db:
                row = inbox.get_item(db, mcp_item["id"])
                self.assertEqual((row["status"], row["reason"]), ("cancelled", "hub_restarted"))
                row = inbox.get_item(db, interrupted["id"])
                self.assertEqual((row["status"], row["reason"]), ("needs_reconcile", "hub_restarted"))

    def test_external_respond_rebuilds_missing_mirror_or_fails_closed(self):
        prompt = {"title": "Review", "summary": "Enter your password", "risk_level": "high"}
        with self.hub() as hub:
            with patch("hyperade_hub_gateway.inbox_service.sync_external_approval", return_value=({}, True)):
                aid = self.api("POST", EXTERNAL, prompt, 201)["id"]
                path = f"{EXTERNAL}/{aid}/respond"
                self.assertEqual(hub.list_inbox({})["pending_count"], 0)
                with patch.object(hub.approvals, "respond") as respond:
                    self.assertEqual(self.api("POST", path, {"decision": "deny"}, 503)["error"], "inbox_unavailable")
                    respond.assert_not_called()
            self.assertEqual(self.api("POST", path, {"decision": "approve"}, 403)["error"], "filtered_decision_blocked")
            self.assertEqual(hub.approvals.get(aid)["status"], "pending")
            item, = hub.list_inbox({})["items"]
            self.assertTrue(item["filtered"])
            with patch.object(hub.approvals, "_emit"):
                hub.approvals.cancel(aid)
            self.assertEqual(self.api("POST", path, {"decision": "approve"}, 409)["error"], "approval_already_resolved")
            self.assertEqual(hub.list_inbox({"status": "cancelled"})["items"][0]["id"], item["id"])
            self.assertNotIn(item["id"], hub._decision_handlers)

    def test_authoritative_cancel_wins_over_inflight_client_rejection(self):
        entered, release = Event(), Event()

        def reject(*_):
            entered.set()
            release.wait(5)
            raise AdapterError(409, "conflict", "not applied")

        with self.hub() as hub, ThreadPoolExecutor(max_workers=1) as pool:
            aid = hub.approvals.create({"title": "Check", "summary": "Deploy", "risk_level": "high"})["id"]
            item, = hub.list_inbox({})["items"]
            path = f"/api/inbox/{item['id']}/resolve"
            with patch.object(hub.approvals, "respond", side_effect=AdapterError(422, "invalid", "refused")):
                self.assertEqual(self.api("POST", path, {"decision": "accept"}, 422)["status"], "pending")
                self.assertIn(item["id"], hub._decision_handlers)
            with patch.object(hub.approvals, "respond", side_effect=reject):
                future = pool.submit(self.api, "POST", path, {"decision": "accept"}, 409)
                try:
                    self.assertTrue(entered.wait(3))
                    self.api("POST", f"{EXTERNAL}/{aid}/cancel", {})
                    with hub.store.transaction() as db:
                        self.assertEqual(inbox.get_item(db, item["id"])["status"], "cancelled")
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=5)["status"], "cancelled")
            self.assertNotIn(item["id"], hub._decision_handlers)
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)

    def test_mcp_rollback_checks_authority_even_before_cancel_callback(self):
        with self.hub() as hub:
            aid = hub.approvals.create({"title": "Check", "summary": "Test", "risk_level": "low"})["id"]
            item, = hub.list_inbox({})["items"]

            def reject(*_):
                with patch.object(hub.approvals, "_emit"):
                    hub.approvals.cancel(aid)
                raise AdapterError(409, "conflict", "not applied")

            with patch.object(hub.approvals, "respond", side_effect=reject):
                path = f"/api/inbox/{item['id']}/resolve"
                self.assertEqual(self.api("POST", path, {"decision": "accept"}, 409)["status"], "cancelled")
            self.assertNotIn(item["id"], hub._decision_handlers)
            self.assertEqual(hub.list_inbox({})["pending_count"], 0)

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
            self.assertTrue(cs["filtered"])
            self.assertNotIn(secret, json.dumps(cs))
            self.assertNotIn(secret, json.dumps(self.api("GET", EXTERNAL)))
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
            denied = self.api("POST", f"{EXTERNAL}/{sid}/respond", {"decision": "deny"})
            self.assertNotIn(secret, json.dumps(denied))
            settled = self.api("POST", f"/api/inbox/{inbox_s['id']}/resolve", {"decision": "accept"})
            self.assertEqual(settled, {"ok": True, "already_settled": True, "status": "declined"})
            self.assertEqual(self.api("POST", f"{EXTERNAL}/{sid}/respond", {"decision": "approve"}, 409)["error"],
                             "approval_already_resolved")
            cid = self.api("POST", EXTERNAL, {"title": "Cancel", "summary": secret, "risk_level": "low"}, 201)["id"]
            for _ in range(2):
                cancelled = self.api("POST", f"{EXTERNAL}/{cid}/cancel", {})
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertNotIn(secret, json.dumps(cancelled))


if __name__ == "__main__":
    unittest.main()
