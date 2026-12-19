"""External approval lifecycle, access boundaries and real Hub HTTP long polls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import http.client
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway.approvals import ExternalApprovalStore
from hyperade_hub_gateway.ephemeral import EphemeralNode
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer, Handler
from test_hub_gateway import TOKEN, request, running


ROOT = "/api/approvals/external"
PROMPT = {"title": "Review change", "summary": "Check files\nand tests", "risk_level": "high"}
TUNNEL_HOST = "phone.example.test"


class ExternalApprovalStoreTests(unittest.TestCase):
    def test_wait_timeout_returns_a_pending_snapshot_not_a_decision(self):
        store = ExternalApprovalStore()
        item = store.create(PROMPT)
        current = store.get(item["id"], wait=True, timeout=0.01)
        self.assertEqual(current, item)
        self.assertEqual(current["status"], "pending")
        current["status"] = "approved"
        store.list_pending()[0]["status"] = "denied"
        self.assertEqual(store.get(item["id"]), item)

    def test_history_evicts_oldest_resolved_not_oldest_pending(self):
        store = ExternalApprovalStore()
        pending = store.create(PROMPT)
        resolved = [store.cancel(store.create(PROMPT)["id"]) for _ in range(255)]
        self.assertEqual(store.get(resolved[0]["id"]), resolved[0])
        latest = store.create(PROMPT)
        with self.assertRaises(AdapterError) as caught:
            store.get(resolved[0]["id"])
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "not_found"))
        self.assertEqual([store.get(row["id"]) for row in resolved[1:]], resolved[1:])
        self.assertEqual(store.list_pending(), [pending, latest])

    def test_event_publish_order_is_fifo_even_when_create_is_preempted(self):
        seen = []
        store = ExternalApprovalStore(
            on_change=lambda snap, *, notify=False, epoch=None: seen.append((snap["id"], snap["status"], notify))
        )
        entered, release = Event(), Event()
        real_drain = store._drain

        def paused_once():
            if not entered.is_set():
                entered.set()
                release.wait(3)
            real_drain()

        with patch.object(store, "_drain", paused_once):
            creator = Thread(target=store.create, args=(PROMPT,))
            creator.start()
            self.assertTrue(entered.wait(3))
            aid = store.list_pending()[0]["id"]
            with patch.object(store, "_drain", real_drain):
                store.respond(aid, "approve")
            release.set()
            creator.join(timeout=3)
        self.assertEqual(seen, [(aid, "pending", False), (aid, "approved", False)])

    def test_pause_clears_unsent_outbox_events(self):
        seen = []
        store = ExternalApprovalStore(
            on_change=lambda snap, *, notify=False, epoch=None: seen.append((snap["status"], notify))
        )
        entered, release = Event(), Event()
        real_drain = store._drain

        def paused_drain():
            entered.set()
            release.wait(3)
            real_drain()

        with patch.object(store, "_drain", paused_drain):
            creator = Thread(target=store.create, args=(PROMPT,))
            creator.start()
            self.assertTrue(entered.wait(3))
            store.set_paused(True)
            store.set_paused(False)
            release.set()
            creator.join(timeout=3)
        self.assertEqual(seen, [])


class ExternalApprovalRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        self.transport = Mock()
        self.hub = Gateway(data_dir=root, local_node=UnavailableNode(), notify_transport=self.transport)
        self.stack.callback(self.hub.close)
        self.primary = self.start(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN))

    def start(self, server):
        server.daemon_threads = False  # Join all request handlers on server_close.
        return self.stack.enter_context(running(server))

    def tunnel(self):
        verifier = Mock(clock=lambda: 1, verify_exp=lambda jwt: 60 if jwt == "fixture" else None)
        return self.start(self.primary.tunnel_listener(0, TUNNEL_HOST, verifier))

    def api(self, method, suffix="", body=None, *, status=200, tunnel=None, auth=True, headers=None):
        server = tunnel or self.primary
        if tunnel:
            auth = False
            headers = {"Host": TUNNEL_HOST, "Cf-Access-Jwt-Assertion": "fixture"}
        code, _, raw = request(server.server_port, method, ROOT + suffix, body, headers, auth=auth)
        self.assertEqual(code, status, (method, suffix, raw[:256]))
        return json.loads(raw)

    def create(self):
        return self.api("POST", body=PROMPT, status=201)

    @contextmanager
    def waiting(self, path):
        # Signal under the store lock, immediately before Condition.wait releases it.
        # A response that merely read an already-resolved row cannot pass this test.
        ready = Event()
        cv = self.hub.approvals._cv
        wait = cv.wait

        def observed_wait(timeout):
            ready.set()
            return wait(timeout)

        with patch.object(cv, "wait", observed_wait), ThreadPoolExecutor(max_workers=1) as pool:
            poll = pool.submit(self.api, "GET", path + "?wait=1")
            try:
                self.assertTrue(ready.wait(3), "GET did not enter long poll")
                self.assertFalse(poll.done())
                yield poll
            finally:
                self.hub.approvals.cancel_all()

    def test_create_list_and_get_pending_only(self):
        item = self.api("POST", body=dict(PROMPT, title=" Review change ", command="check\tfiles\n"), status=201)
        self.assertRegex(item["id"], r"^ext-[0-9a-f]{24}$")
        self.assertEqual(item, dict(PROMPT, command="check\tfiles", id=item["id"],
                                    status="pending", created_at=item["created_at"]))
        other = self.create()
        self.assertEqual(self.api("GET"), {"approvals": [item, other]})
        path = "/" + item["id"]
        self.assertEqual(self.api("GET", path), item)
        self.assertEqual(self.api("GET", path + "?wait=0"), item)
        self.api("POST", path + "/cancel")
        self.assertEqual(self.api("GET"), {"approvals": [other]})

    def test_create_requires_authenticated_loopback_owner(self):
        self.api("POST", body=PROMPT, status=401, auth=False)
        self.api("GET", status=401, auth=False)
        denied = self.api("POST", body=PROMPT, status=403, tunnel=self.tunnel())
        self.assertEqual(denied["error"], "local_approvals_only")
        self.assertEqual(self.api("GET"), {"approvals": []})

    def test_scoped_compute_token_cannot_create_even_with_owner_credentials(self):
        manager = self.hub.ephemeral
        row = dict(label="worker", capabilities=["compute"], session_ttl_seconds=60, warning_before_s=0)
        node = EphemeralNode(manager, "worker", "fixture", row, manager.clock())
        manager.nodes[node.node_id] = node
        self.assertTrue(manager.accepts_compute_token(node.node_id, node.compute_token))
        headers = {"Authorization": "Bearer " + node.compute_token}
        for owner in (False, True):
            with self.subTest(owner=owner):
                self.api("POST", body=PROMPT, status=403, auth=owner, headers=headers)
                for method, path, body in (("GET", "/api/inbox", None),
                                           ("POST", "/api/inbox/abc/resolve", {"decision": "accept"})):
                    code, _, raw = request(self.primary.server_port, method, path, body, headers, auth=owner)
                    self.assertEqual((code, json.loads(raw)), (403, {"error": "forbidden"}))
        self.assertEqual(self.api("GET"), {"approvals": []})

    def test_invalid_fields_risk_lengths_and_control_characters(self):
        self.api("POST", body={"title": "missing fields"}, status=400)
        for key, value in (("status", "approved"), ("title", " "), ("title", "a\nb"),
                           ("title", "a" * 201), ("risk_level", "urgent"), ("risk_level", []),
                           ("summary", "\0hidden"), ("summary", "s" * 4001), ("summary", 1),
                           ("command", "x\x7fy"), ("command", "x" * 2001)):
            with self.subTest(key=key, value=str(value)[:20]):
                self.api("POST", body=dict(PROMPT, **{key: value}), status=400)
        self.assertEqual(self.api("GET"), {"approvals": []})

    def test_loopback_and_tunnel_decisions_are_terminal(self):
        tunnel = self.tunnel()
        for listener in (None, tunnel):
            for decision, expected in (("approve", "approved"), ("deny", "denied")):
                with self.subTest(tunnel=bool(listener), decision=decision):
                    item = self.create()
                    path = "/" + item["id"]
                    self.assertEqual(self.api("GET", path, tunnel=listener), item)
                    result = self.api("POST", path + "/respond", {"decision": decision}, tunnel=listener)
                    self.assertEqual(result, dict(item, status=expected, resolved_at=result["resolved_at"]))
                    for repeat in ("approve", "deny"):
                        error = self.api("POST", path + "/respond", {"decision": repeat},
                                         tunnel=listener, status=409)
                        self.assertEqual(error["error"], "approval_already_resolved")
                    self.assertEqual(self.api("POST", path + "/cancel"), result)
                    self.assertEqual(self.api("GET", path + "?wait=1"), result)
        self.assertEqual(self.api("GET"), {"approvals": []})

    def test_only_loopback_can_cancel_and_cancellation_is_idempotent(self):
        item = self.create()
        path = "/" + item["id"]
        self.api("POST", path + "/cancel", {}, tunnel=self.tunnel(), status=403)
        self.assertEqual(self.api("GET", path), item)
        cancelled = self.api("POST", path + "/cancel", {})
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.api("POST", path + "/cancel"), cancelled)
        error = self.api("POST", path + "/respond", {"decision": "approve"}, status=409)
        self.assertEqual(error["error"], "approval_already_resolved")
        self.assertEqual(self.api("GET", path), cancelled)

    def test_inbox_mcp_cancel_is_loopback_only_but_owner_can_respond_remotely(self):
        tunnel = self.tunnel()
        headers = {"Host": TUNNEL_HOST, "Cf-Access-Jwt-Assertion": "fixture"}
        for action, expected in (("accept", "approved"), ("decline", "denied"), ("cancel", "cancelled")):
            aid = self.create()["id"]
            code, _, raw = request(tunnel.server_port, "GET", "/api/inbox", headers=headers, auth=False)
            self.assertEqual(code, 200)
            item, = json.loads(raw)["items"]
            path = "/api/inbox/" + item["id"] + "/resolve"
            with patch("hyperade_state_store.inbox.claim_resolving") as claim:
                code, _, raw = request(tunnel.server_port, "POST", path, {"decision": "cancel"}, headers, auth=False)
                self.assertEqual((code, json.loads(raw)["error"]), (403, "local_approvals_only"))
                code, _, raw = request(self.primary.server_port, "POST", path, {"decision": "answer", "answer": "no"})
                self.assertEqual((code, json.loads(raw)["error"]), (400, "invalid_request"))
                claim.assert_not_called()
            self.assertEqual(self.hub.approvals.get(aid)["status"], "pending")
            self.assertIn(item["id"], self.hub._decision_handlers)
            if action == "cancel":
                code, _, raw = request(self.primary.server_port, "POST", path, {"decision": action})
            else:
                code, _, raw = request(tunnel.server_port, "POST", path, {"decision": action}, headers, auth=False)
            self.assertEqual(code, 200, raw)
            self.assertEqual(self.hub.approvals.get(aid)["status"], expected)
            self.assertNotIn(item["id"], self.hub._decision_handlers)

    def test_invalid_actions_and_queries_leave_request_pending(self):
        item = self.create()
        path = "/" + item["id"]
        for body in ({}, {"decision": "approved"}, {"decision": True}, {"decision": "approve", "other": 1}):
            with self.subTest(body=body):
                self.api("POST", path + "/respond", body, status=400)
        self.api("POST", path + "/cancel", {"decision": "deny"}, status=400)
        for suffix in ("?wait=1", path + "?wait=yes", path + "?wait=1&wait=0"):
            self.api("GET", suffix, status=400)
        self.assertEqual(self.api("GET", path), item)

    def test_malformed_paths_and_wrong_methods(self):
        item = self.create()
        path = "/" + item["id"]
        for suffix in ("/bad", "/ext-" + "G" * 24, path[:-1], "/", path + "/", "/" + path):
            with self.subTest(suffix=suffix):
                self.api("GET", suffix, status=404)
        for suffix in ("/", "//"):
            with self.subTest(create=suffix):
                self.api("POST", suffix, PROMPT, status=404)
        for suffix in ("/bad/respond", path + "/respond/", path + "//respond", path + "/unknown"):
            with self.subTest(suffix=suffix):
                self.api("POST", suffix, {"decision": "approve"}, status=404)
        for method, suffix in (("DELETE", ""), ("POST", path), ("GET", path + "/respond"), ("GET", path + "/cancel"),
                               ("PUT", ""), ("PATCH", ""), ("OPTIONS", ""), ("PUT", path), ("PATCH", path)):
            self.api(method, suffix, status=405)
        self.api("PUT", "", PROMPT, status=405)
        self.assertEqual(self.api("GET", path), item)

    def test_pending_limit_returns_429_and_resolution_frees_a_slot(self):
        for _ in range(63):
            self.hub.approvals.create(PROMPT)
        last = self.create()
        self.assertEqual(self.api("POST", body=PROMPT, status=429)["error"], "too_many_approvals")
        self.api("POST", "/" + last["id"] + "/cancel")
        self.create()
        self.assertEqual(len(self.api("GET")["approvals"]), 64)

    def test_notify_store_delivers_create_once_without_command(self):
        store = self.hub.notify_store
        store.update({"enabled": True, "min_interval": 0, "dedup_ttl": 0,
                      "channels": [{"type": "webhook", "url": "https://example.test/notify"}]})
        item = self.api("POST", body=dict(PROMPT, command="not-for-webhook"), status=201)
        self.assertTrue(store._state[1].flush(timeout=3))
        self.transport.assert_called_once()
        self.api("POST", "/" + item["id"] + "/respond", {"decision": "deny"})
        self.assertTrue(store._state[1].flush(timeout=3))
        self.transport.assert_called_once()
        raw = self.transport.call_args.args[0].body
        self.assertNotIn(b"not-for-webhook", raw)
        message = json.loads(raw)
        self.assertEqual(message["event_type"], "turn.approval_required")
        self.assertEqual(message["extra"]["request_id"], item["id"])
        self.assertEqual((message["title"], message["body"]), ("[HIGH] Review change", PROMPT["summary"]))

    def test_long_poll_wakes_on_tunnel_response_and_loopback_cancel(self):
        tunnel = self.tunnel()
        for action, expected in (("respond", "approved"), ("cancel", "cancelled")):
            with self.subTest(action=action):
                path = "/" + self.create()["id"]
                with self.waiting(path) as poll:
                    if action == "respond":
                        result = self.api("POST", path + "/respond", {"decision": "approve"}, tunnel=tunnel)
                    else:
                        result = self.api("POST", path + "/cancel")
                    self.assertEqual(result["status"], expected)
                    self.assertEqual(poll.result(timeout=3), result)

    def test_demo_transition_cancels_waiter_and_disables_routes(self):
        path = "/" + self.create()["id"]
        with self.waiting(path) as poll:
            self.hub.toggle_demo(True)
            self.assertEqual(poll.result(timeout=3)["status"], "cancelled")
        for method, suffix, body in (("GET", "", None), ("GET", path, None), ("POST", "", PROMPT),
                                     ("POST", path + "/respond", {"decision": "approve"}),
                                     ("POST", path + "/cancel", None)):
            with self.subTest(method=method, suffix=suffix):
                self.assertEqual(self.api(method, suffix, body, status=409)["error"], "approvals_disabled_in_demo")
        self.hub.toggle_demo(False)
        self.assertEqual(self.api("GET", path)["status"], "cancelled")
        self.assertEqual(self.create()["status"], "pending")

    def test_gateway_close_cancels_waiter_and_stops_new_approvals(self):
        item = self.create()
        with self.waiting("/" + item["id"]) as poll:
            self.hub.close()
            result = poll.result(timeout=3)
        self.assertEqual((result["id"], result["status"]), (item["id"], "cancelled"))
        with self.assertRaises(AdapterError) as caught:
            self.hub.approvals.create(PROMPT)
        self.assertEqual((caught.exception.status, caught.exception.code), (503, "closing"))

    def test_concurrent_demo_toggle_blocks_create_and_respond_without_side_effects(self):
        item = self.create()
        for _ in range(255):
            self.hub.approvals.cancel(self.hub.approvals.create(PROMPT)["id"])
        oldest_id = next(aid for aid, row in self.hub.approvals._items.items() if row["status"] == "cancelled")
        entered, release = Event(), Event()
        orig_stop = self.hub._stop_cloudflare

        def slow_stop():
            entered.set()
            release.wait(3)
            orig_stop()

        body_entered, body_release = Event(), Event()
        orig_body = Handler._body

        def slow_respond_body(handler, limit):
            if handler.path.endswith("/respond"):
                body_entered.set()
                body_release.wait(3)
            return orig_body(handler, limit)

        with patch.object(self.hub, "_stop_cloudflare", slow_stop), \
                patch.object(Handler, "_body", slow_respond_body), \
                patch.object(self.hub.approvals, "_emit") as emit, \
                ThreadPoolExecutor(max_workers=2) as pool:
            responder = pool.submit(self.api, "POST", "/" + item["id"] + "/respond",
                                    {"decision": "approve"}, status=409)
            self.assertTrue(body_entered.wait(3))
            toggler = pool.submit(self.hub.toggle_demo, True)
            self.assertTrue(entered.wait(3))
            body_release.set()
            self.assertEqual(responder.result(timeout=3)["error"], "approvals_disabled_in_demo")
            with self.assertRaises(AdapterError) as create_err:
                self.hub.approvals.create(PROMPT)
            self.assertEqual((create_err.exception.status, create_err.exception.code), (409, "approvals_disabled_in_demo"))
            self.assertEqual(self.hub.approvals.get(oldest_id)["status"], "cancelled")
            self.assertEqual(self.hub.approvals.get(item["id"])["status"], "cancelled")
            emit.assert_not_called()
            release.set()
            toggler.result(timeout=3)

    def test_gateway_started_in_demo_mode_pauses_approvals_store(self):
        with TemporaryDirectory() as tmp:
            demo_hub = Gateway(data_dir=Path(tmp).resolve(), local_node=UnavailableNode(), demo=True)
            try:
                with self.assertRaises(AdapterError) as caught:
                    demo_hub.approvals.create(PROMPT)
                self.assertEqual((caught.exception.status, caught.exception.code), (409, "approvals_disabled_in_demo"))
            finally:
                demo_hub.close()

    def test_client_supplied_id_and_duplicate_rejection(self):
        cid = "ext-" + "1" * 24
        self.api("POST", body=dict(PROMPT, id=cid), status=400)
        created = self.api("POST", body=dict(PROMPT, client_id=cid), status=201)
        self.assertRegex(created["id"], r"^ext-[0-9a-f]{24}$")
        self.assertNotEqual(created["id"], cid)
        self.assertNotIn("client_id", created)
        dup = self.api("POST", body=dict(PROMPT, client_id=cid), status=409)
        self.assertEqual(dup["error"], "duplicate_approval_id")
        for bad in ("bad", "ext-" + "G" * 24, None, 123):
            with self.subTest(bad=bad):
                self.api("POST", body=dict(PROMPT, client_id=bad), status=400)

    def test_evicted_client_id_cannot_reuse_server_id_for_respond(self):
        cid = "ext-" + "a" * 24
        first = self.api("POST", body=dict(PROMPT, client_id=cid), status=201)
        first_id = first["id"]
        self.assertNotEqual(first_id, cid)
        self.api("POST", f"/{first_id}/respond", {"decision": "approve"})
        for _ in range(256):
            self.hub.approvals.cancel(self.hub.approvals.create(PROMPT)["id"])
        self.api("GET", f"/{first_id}", status=404)
        second = self.api("POST", body=dict(PROMPT, client_id=cid), status=201)
        second_id = second["id"]
        self.assertNotIn(second_id, (first_id, cid))
        self.api("POST", f"/{first_id}/respond", {"decision": "deny"}, status=404)
        self.api("POST", f"/{cid}/respond", {"decision": "deny"}, status=404)
        self.assertEqual(self.api("GET", f"/{second_id}")["status"], "pending")
        cancelled = self.api("POST", f"/{cid}/cancel")
        self.assertEqual((cancelled["id"], cancelled["status"]), (second_id, "cancelled"))
        self.assertEqual(self.api("GET", f"/{second_id}")["status"], "cancelled")
        cid2 = "ext-" + "c" * 24
        third = self.api("POST", body=dict(PROMPT, client_id=cid2), status=201)
        approved = self.api("POST", f"/{third['id']}/respond", {"decision": "approve"})
        self.assertEqual(self.api("POST", f"/{cid2}/cancel"), approved)

    def test_toggle_demo_pauses_approvals_before_exposing_demo_mode(self):
        observed = []
        orig_set_paused = self.hub.approvals.set_paused

        def spy_set_paused(paused):
            observed.append((paused, self.hub.demo_mode))
            return orig_set_paused(paused)

        with patch.object(self.hub.approvals, "set_paused", spy_set_paused):
            self.hub.toggle_demo(True)
            self.assertTrue(self.hub.demo_mode)
            self.hub.toggle_demo(False)
            self.assertFalse(self.hub.demo_mode)
        self.assertEqual(observed, [(True, False), (False, False)])

    def test_stale_notification_suppressed_and_epoch_blocks_cross_demo_publish(self):
        # 1) Resolved approval suppresses stale notify=True even for the same epoch.
        item = self.create()
        epoch = self.hub.approvals._epoch
        self.api("POST", f"/{item['id']}/respond", {"decision": "deny"})
        with patch.object(self.hub.notify_store, "dispatch_event") as dispatch:
            self.hub._publish_approval(item, notify=True, epoch=epoch)
            dispatch.assert_not_called()

        # 2) Post-dequeue snapshot across demo toggle (epoch bump) is dropped before publish/notify.
        entered, release = Event(), Event()
        orig_emit = self.hub.approvals._emit

        def paused_emit(snapshot, *, notify=False, epoch=None):
            if not entered.is_set():
                entered.set()
                release.wait(3)
            return orig_emit(snapshot, notify=notify, epoch=epoch)

        with patch.object(self.hub.approvals, "_emit", paused_emit), \
                patch.object(self.hub, "_publish") as publish, \
                patch.object(self.hub.notify_store, "dispatch_event") as dispatch:
            creator = Thread(target=self.hub.approvals.create, args=(PROMPT,))
            creator.start()
            self.assertTrue(entered.wait(3))
            self.hub.toggle_demo(True)
            self.hub.toggle_demo(False)
            publish.reset_mock()
            release.set()
            creator.join(timeout=3)
            publish.assert_not_called()
            dispatch.assert_not_called()

        # 3) A resolution after dequeue wins without waiting for the slow callback.
        entered2, release2, dispatched = Event(), Event(), Event()
        seen_statuses = []
        orig_dispatch = self.hub.notify_store.dispatch_event

        def paused_emit2(snapshot, *, notify=False, epoch=None):
            if notify and not entered2.is_set():
                entered2.set()
                release2.wait(3)
            return orig_emit(snapshot, notify=notify, epoch=epoch)

        def spy_dispatch(notice):
            aid = notice["payload"]["approval_id"]
            seen_statuses.append(self.hub.approvals.get(aid)["status"])
            dispatched.set()
            return orig_dispatch(notice)

        with patch.object(self.hub.approvals, "_emit", paused_emit2), \
                patch.object(self.hub.notify_store, "dispatch_event", spy_dispatch):
            creator = Thread(target=self.hub.approvals.create, args=(PROMPT,))
            creator.start()
            self.assertTrue(entered2.wait(3))
            aid = self.hub.approvals.list_pending()[0]["id"]
            responder = Thread(target=self.hub.approvals.respond, args=(aid, "deny"))
            responder.start()
            try:
                responder.join(timeout=2)
                self.assertFalse(responder.is_alive())
                self.assertEqual(self.hub.approvals.get(aid)["status"], "denied")
            finally:
                release2.set()
                creator.join(timeout=3)
        self.assertFalse(dispatched.is_set())
        self.assertEqual(seen_statuses, [])
        self.assertEqual(self.hub.approvals.get(aid)["status"], "denied")

    def test_lost_201_response_cancels_created_approval(self):
        cid = "ext-" + "2" * 24
        orig_send = Handler._send

        def broken_send(handler, result):
            if result[0] == 201 and handler.path == ROOT:
                raise BrokenPipeError("peer gone")
            return orig_send(handler, result)

        with patch.object(Handler, "_send", broken_send):
            with self.assertRaises((OSError, http.client.HTTPException)):
                request(self.primary.server_port, "POST", ROOT, dict(PROMPT, client_id=cid), None, auth=True)
        self.assertEqual(self.hub.approvals.list_pending(), [])
        cancelled = self.hub.approvals.cancel(cid)
        self.assertNotEqual(cancelled["id"], cid)
        self.assertEqual(cancelled["status"], "cancelled")

    def test_bearer_rejection_drains_bounded_post_body(self):
        payload = json.dumps(dict(PROMPT, summary="x" * 3500)).encode()
        raw_req = (
            f"POST {ROOT} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.primary.server_port}\r\n"
            "Authorization: Bearer scoped-token\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + payload
        with closing(socket.create_connection(("127.0.0.1", self.primary.server_port), timeout=3)) as sock:
            sock.sendall(raw_req)
            chunks = []
            while part := sock.recv(4096):
                chunks.append(part)
        response = b"".join(chunks)
        head, _, body = response.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 403 "), head)
        self.assertEqual(json.loads(body), {"error": "forbidden"})
        self.assertEqual(self.api("GET"), {"approvals": []})

    def test_notify_store_redacts_artifact_links_in_title_and_summary(self):
        store = self.hub.notify_store
        store.update({"enabled": True, "min_interval": 0, "dedup_ttl": 0,
                      "channels": [{"type": "webhook", "url": "https://example.test/notify"}]})
        secret_a, secret_b = "n1_" + "a" * 32, "n1_" + "b" * 32
        self.api("POST", body={
            "title": f"Check https://example.test/api/nodes/n1/artifacts/a1/{secret_a}",
            "summary": f"See /api/nodes/n1/artifacts/a2/{secret_b}",
            "risk_level": "medium",
        }, status=201)
        self.assertTrue(store._state[1].flush(timeout=3))
        raw = self.transport.call_args.args[0].body
        self.assertNotIn(secret_a.encode(), raw)
        self.assertNotIn(secret_b.encode(), raw)
        self.assertNotIn(b"/artifacts/", raw)
        message = json.loads(raw)
        self.assertIn("[attachment]", message["title"])
        self.assertIn("[attachment]", message["body"])


if __name__ == "__main__":
    unittest.main()
