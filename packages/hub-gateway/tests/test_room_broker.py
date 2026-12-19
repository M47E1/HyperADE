"""Room MCP through real loopback handlers, scoped tokens and an isolated SQLite store."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import monotonic, sleep, time
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_git_ops import worktree
from hyperade_hub_gateway import made_service
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_state_store import rooms
from test_hub_gateway import TOKEN, request, running

BASE = "/api/rooms/mcp/"
HEADER = "X-HyperADE-Room-Token"
ROOM = "room"
LOCAL = dict(node_id="local", adapter_id="codex", workspace_id="ws")


class RoomBrokerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.app = Mock(node_id="local", drop_enabled=True)
        self.app.name = "Embedded"
        self.app.health.return_value = {"adapters": {"codex": {}}}
        self.app.stream_events.return_value = ()
        self.app.list_workspaces.return_value = [{"id": "ws", "path": str(self.project)}]
        stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        self.hub = Gateway(data_dir=root, local_node=EmbeddedNode(self.app))
        self.server = stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        self.port = self.server.server_port
        self.broker = self.hub.room_broker
        with self.hub.store.transaction() as db:
            rooms.create_room(db, "Test", "divide", room_id=ROOM)
            self.seats = [rooms.add_seat(db, ROOM, **LOCAL)["id"] for _ in range(3)]
            self.task_id = rooms.create_task(db, ROOM, title="Deliver")["id"]
            self.user = rooms.append_message(db, ROOM, root_id="root", kind="user", body="Begin")["id"]
            rooms.create_room(db, "Other", "divide", room_id="other")
            self.outside = rooms.add_seat(db, "other", **LOCAL)["id"]
            self.foreign = rooms.append_message(db, "other", root_id="outside", kind="user", body="Private")["id"]
        self.tokens = [self.broker.issue_seat_scope(ROOM, sid, 1) for sid in self.seats]

    def post(self, i, op, **args):
        status, _, raw = request(self.port, "POST", BASE + op, args, {HEADER: self.tokens[i]}, auth=False)
        return status, json.loads(raw)

    def api(self, i, op, status=200, **args):
        actual, data = self.post(i, op, **args)
        self.assertEqual(actual, status, str(data)[:200])
        return data

    def ask(self, i, j, **args):
        return self.api(i, "send", to_seat_id=self.seats[j], message="Question", **args)["msg_id"]

    def answer(self, i, j, mid, text="Answer"):
        return self.api(i, "send", to_seat_id=self.seats[j], message=text, expect_reply=False, reply_to_msg_id=mid)

    def edges(self):
        with self.hub.store.transaction() as db:
            return [row[0] for row in db.execute("SELECT msg_id FROM room_wait_edges ORDER BY msg_id")]

    def await_edges(self, *ids):
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if self.edges() == sorted(ids):
                return
            sleep(0.01)
        self.assertEqual(self.edges(), sorted(ids))

    def test_only_local_room_credentials_and_closed_argument_sets(self):
        token = self.tokens[0]
        self.assertRegex(token, r"^rmtok-[0-9a-f]{64}$")
        route = BASE + "peers"
        for headers, status in (({}, 401), ({HEADER: token + "0"}, 401),
                                ({HEADER: token, "X-Forwarded-For": "127.0.0.1"}, 403),
                                ({HEADER: token, "Authorization": "Bearer x"}, 403)):
            self.assertEqual(request(self.port, "POST", route, {}, headers)[0], status)
        with running(self.server.tunnel_listener(0, "example.test", Mock())) as tunnel:
            headers = {"Host": "example.test", HEADER: token}
            self.assertEqual(request(tunnel.server_port, "POST", route, {}, headers)[0], 403)
        with patch.object(self.hub, "_primary", object()):
            self.api(0, "peers", 403)
        self.assertEqual(request(self.port, "GET", route, headers={HEADER: token})[0], 405)
        self.assertEqual(request(self.port, "POST", route + "?seat_id=b", {}, {HEADER: token})[0], 400)
        for key in ("room_id", "seat_id", "seat_epoch", "root_id", "room_epoch", "kind"):
            self.api(0, "send", 400, message="Forged", to_seat_id=self.seats[1], **{key: "other"})
        self.api(0, "send", 400, to_seat_id=self.seats[0], message="Self")
        self.api(0, "send", 404, to_seat_id=self.outside, message="Cross")
        self.api(0, "send", 404, to_seat_id=self.seats[1], message="Cross", reply_to_msg_id=self.foreign)
        self.api(0, "send", 400, to_seat_id=self.seats[1], message="Bool", expect_reply=1)
        with self.hub.store.transaction() as db:
            self.assertEqual(len(rooms.list_messages(db, ROOM)), 1)
            self.assertIsNone(db.execute("SELECT 1 FROM room_budgets").fetchone())
            rooms.create_room(db, "Empty", "divide", room_id="empty")
            a, b = [rooms.add_seat(db, "empty", **LOCAL)["id"] for _ in range(2)]
        self.tokens.append(self.broker.issue_seat_scope("empty", a, 1))
        self.assertEqual(self.api(3, "send", 409, message="Hello", to_seat_id=b)["error"], "no_active_root")

    def test_peers_projection_and_still_boundary(self):
        with self.hub.store.transaction() as db:
            for i, (status, last) in enumerate((("busy", 10), ("busy", 10.1), ("idle", 0))):
                rooms.seat_set_status(db, ROOM, self.seats[i], status, now=last)
            removed = rooms.add_seat(db, ROOM, **LOCAL)
            rooms.seat_remove(db, ROOM, removed["id"])
        with patch("hyperade_hub_gateway.room_broker.time", return_value=100):
            peers = self.api(0, "peers")["peers"]
        self.assertEqual([p["seat_id"] for p in peers], self.seats)
        self.assertEqual([p["still"] for p in peers], [True, False, False])
        self.assertEqual(set(peers[0]), {"seat_id", "nickname", "adapter_id", "node_id",
                                        "status", "permission_tier", "still"})
        self.api(0, "send", 404, to_seat_id=removed["id"], message="Removed")

    def test_atomic_budget_shared_across_seats_and_independent_roots(self):
        # A rejected append must roll back the charge too.
        with patch.object(rooms, "append_message", side_effect=rooms.StaleEpoch()):
            self.api(0, "send", 409, to_seat_id=self.seats[1], message="Rollback")
        first = self.ask(0, 1)
        self.answer(1, 0, first)
        for _ in range(18):
            self.ask(0, 2)
        gate = Barrier(8)

        def race(i):
            gate.wait(2)
            return self.post(i % 3, "send", to_seat_id=self.seats[(i + 1) % 3], message="Race")

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(race, range(8)))
        self.assertEqual(sum(code == 200 for code, _ in results), 1)
        self.assertEqual([(code, r["error"]) for code, r in results if code != 200],
                         [(429, "question_budget_exhausted")] * 7)
        self.ask(1, 2, expect_reply=False)
        with self.hub.store.transaction() as db:
            rooms.append_message(db, ROOM, root_id="next", kind="user", body="New turn")
        old_answer = self.answer(1, 0, first)
        self.ask(0, 1, reply_to_msg_id=first)
        for _ in range(19):
            self.ask(2, 0)
        self.api(0, "send", 429, to_seat_id=self.seats[1], message="Excess")
        with self.hub.store.transaction() as db:
            self.assertEqual(rooms.get_message(db, ROOM, old_answer["msg_id"])["root_id"], "root")
            self.assertEqual(dict(db.execute("SELECT root_id, used_count FROM room_budgets")), {"root": 20, "next": 20})
            self.assertEqual(db.execute("SELECT count(*) FROM room_messages WHERE kind='question'").fetchone()[0], 40)

    def test_unicode_delivery_exact_paging_and_payload_limit(self):
        body = "字😀甲" * 1500
        result = self.api(0, "send", to_seat_id=self.seats[1], message=body)
        mid = result["msg_id"]
        suffix = f"\n\n[truncated; call hyperade_room_read(msg_id={mid}) for full 4500 chars]"
        self.assertEqual(result, {"msg_id": mid, "truncated": True, "head_line": body[:200],
                                  "delivered_text": body[:200] + "\n" + body[:3799-len(suffix)] + suffix})
        self.assertEqual(len(result["delivered_text"]), 4000)
        text = ""
        while True:
            page = self.api(1, "read", msg_id=mid, offset=len(text), limit=733)
            self.assertEqual((page["total_chars"], page["offset"]), (4500, len(text)))
            text += page["text"]
            if not page["has_more"]:
                break
        self.assertEqual(text, body)
        self.api(1, "read", 400, msg_id=mid, offset=-1)
        self.assertEqual(self.api(1, "read", msg_id=mid, limit=0)["text"], body[:1])
        exact = "😀" * 65536
        large = self.api(1, "send", message=exact, to_seat_id=self.seats[0])
        self.assertEqual(len(self.api(0, "read", msg_id=large["msg_id"], limit=20000)["text"]), 16000)
        error = self.api(1, "send", 413, message=exact + "x", to_seat_id=self.seats[0])
        self.assertEqual(error["error"], "payload_too_large")
        clean = self.api(0, "send", to_seat_id=self.seats[1],
                         message="/api/nodes/local/artifacts/img/local_" + "a" * 32 + "\r\nok")
        self.assertEqual(clean["delivered_text"], "[attachment]\r\nok")
        self.assertEqual(clean["head_line"], "[attachment]")
        self.assertFalse(clean["truncated"])

    def test_blind_isolation_including_wait_previews(self):
        mid = self.ask(0, 1)
        self.answer(1, 0, mid)
        for key in (self.foreign, 999):
            self.api(0, "read", 403, msg_id=key)
        with self.hub.store.transaction() as db:
            db.execute("UPDATE rooms SET mode='independent', phase='blind_collect' WHERE id=?", (ROOM,))
        self.assertEqual(self.api(0, "read", msg_id=mid)["text"], "Question")
        self.assertEqual(self.api(1, "read", msg_id=self.user)["text"], "Begin")
        for i, op, args in ((1, "read", dict(msg_id=mid)), (0, "wait", dict(msg_ids=[mid])),
                            (0, "send", dict(to_seat_id=self.seats[1], message="Bypass", expect_reply=False))):
            self.assertEqual(self.api(i, op, 403, **args)["error"], "blind_phase_isolated")

    def test_wait_releases_both_locks_and_wakes_on_answer(self):
        mid = self.ask(0, 1)

        def write():
            with self.hub.write_scope(), self.hub.lock, self.hub.store.transaction() as db:
                rooms.append_message(db, ROOM, kind="system", body="Concurrent", root_id="root")

        with ThreadPoolExecutor(2) as pool:
            future = pool.submit(self.api, 0, "wait", msg_ids=[mid, mid])
            self.await_edges(mid)
            self.assertEqual(self.hub._active_writes, 0)
            pool.submit(write).result(timeout=1)
            self.assertFalse(future.done())
            answer = self.answer(1, 0, mid, "😀" * 4500)
            self.assertEqual(future.result(timeout=1), {
                "kind": "replied", "answers": [dict(answer, reply_to_msg_id=mid, from_seat_id=self.seats[1],
                                                     char_len=4500)]})
        self.assertEqual(self.edges(), [])

    def test_wait_validation_partial_timeout_and_shared_leases(self):
        a, b = self.ask(0, 1), self.ask(0, 2)
        peer = self.ask(0, 1, expect_reply=False)
        for bad in ([], [True], list(range(1, 66)), [a, "x"]):
            self.api(0, "wait", 400, msg_ids=bad)
        for i, mid in ((0, self.foreign), (0, self.user), (1, a), (0, peer)):
            self.api(i, "wait", 403, msg_ids=[mid])
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.api, 0, "wait", msg_ids=[a, b, b], timeout_s=0)
            self.await_edges(a, b)
            second = pool.submit(self.api, 0, "wait", msg_ids=[b], timeout_s=10)
            self.answer(1, 0, a)
            self.await_edges(b)
            self.assertEqual(first.result(timeout=2), {"kind": "timeout", "pending": [b]})
            self.assertEqual(self.edges(), [b])
            self.answer(2, 0, b)
            self.assertEqual(second.result(timeout=1)["kind"], "replied")
        self.assertEqual(self.edges(), [])
        self.assertEqual([m["reply_to_msg_id"] for m in self.api(0, "wait", msg_ids=[b, a])["answers"]], [b, a])

    def test_three_concurrent_waiters_get_incoming_questions(self):
        mids = [self.ask(i, (i + 1) % 3) for i in range(3)]
        gate = Barrier(3)

        def wait(i):
            gate.wait(2)
            return self.api(i, "wait", msg_ids=[mids[i]])

        with ThreadPoolExecutor(3) as pool:
            calls = [pool.submit(wait, i) for i in range(3)]
            for i, call in enumerate(calls):
                result = call.result(timeout=2)
                self.assertEqual(result["kind"], "incoming_question")
                self.assertEqual(result["question"]["msg_id"], mids[i - 1])
        self.assertEqual(self.edges(), [])

    def test_only_a_direct_answer_settles_both_sides(self):
        first = self.ask(0, 1)
        followup = self.ask(1, 0, reply_to_msg_id=first)
        self.answer(1, 2, first)
        self.answer(2, 0, first)
        with self.hub.store.transaction() as db:
            rooms.append_message(db, ROOM, root_id="root", kind="answer", body="Broadcast",
                                 from_seat_id=self.seats[1], reply_to_msg_id=first,
                                 expected_room_epoch=1, expected_seat_epoch=1)
        for i, mid, incoming in ((0, first, followup), (1, followup, first)):
            result = self.api(i, "wait", msg_ids=[mid], timeout_s=1)
            self.assertEqual(result["kind"], "incoming_question")
            self.assertEqual(result["question"]["msg_id"], incoming)
        answer = self.answer(1, 0, first)
        self.assertEqual(self.api(0, "wait", msg_ids=[first], timeout_s=1)["answers"][0]["msg_id"], answer["msg_id"])
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.api, 1, "wait", msg_ids=[followup], timeout_s=3)
            self.await_edges(followup)
            self.answer(0, 1, followup)
            self.assertEqual(future.result(timeout=1)["kind"], "replied")

    def test_removed_senders_do_not_interrupt_wait_or_lose_history(self):
        obsolete = self.ask(2, 0)
        mid = self.ask(0, 1)
        with self.hub.store.transaction() as db:
            rooms.seat_remove(db, ROOM, self.seats[2])
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.api, 0, "wait", msg_ids=[mid], timeout_s=3)
            self.await_edges(mid)
            self.answer(1, 0, mid)
            self.assertEqual(future.result(timeout=1)["kind"], "replied")
        self.assertEqual(self.api(0, "read", msg_id=obsolete)["text"], "Question")
        self.assertEqual(self.edges(), [])

    def test_multi_hop_dfs_and_expired_edges(self):
        # Normal questions interrupt even before DFS. Exercise the separate graph fallback
        # with two other live leases and no outstanding incoming message.
        mid = self.ask(0, 1)
        a, b, c = self.seats
        with self.hub.store.transaction() as db:
            db.executemany("INSERT INTO room_wait_edges VALUES (?,?,?,?,?)",
                           [(ROOM, b, c, 80, time()+20), (ROOM, c, a, 81, time()+20), (ROOM, b, a, 82, time()-1)])
        result = self.api(0, "wait", msg_ids=[mid])
        self.assertEqual(result["kind"], "incoming_question")
        self.assertEqual(result["cycle"], [a, b, c, a])
        self.assertEqual(self.edges(), [80, 81])
        incoming = self.ask(2, 0)
        result = self.api(0, "wait", msg_ids=[mid])
        self.assertEqual(result["cycle"], [a, b, c, a])
        self.assertEqual(result["question"]["msg_id"], incoming)
        self.assertEqual(self.edges(), [80, 81])

    def test_wait_interrupted_by_new_question_then_answered(self):
        mid = self.ask(0, 1)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.api, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            incoming = self.ask(2, 0)
            result = future.result(timeout=1)
            self.assertEqual((result["kind"], result["question"]["msg_id"]), ("incoming_question", incoming))
            self.assertEqual(self.edges(), [])
            self.answer(0, 2, incoming)
            future = pool.submit(self.api, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            self.answer(1, 0, mid)
            self.assertEqual(future.result(timeout=1)["kind"], "replied")

    def test_cancel_event_disconnect_token_expiry_and_revocation_clean_up(self):
        mid = self.ask(0, 1)
        with closing(HTTPConnection("127.0.0.1", self.port)) as client:
            client.request("POST", BASE + "wait", json.dumps({"msg_ids": [mid]}),
                           {HEADER: self.tokens[0], "Content-Type": "application/json"})
            self.await_edges(mid)
        self.await_edges()
        with ThreadPoolExecutor(1) as pool:
            event = Event()
            future = pool.submit(self.broker.call, self.tokens[0], "wait", {"msg_ids": [mid]}, cancel_event=event)
            self.await_edges(mid)
            event.set()
            with self.assertRaises(AdapterError) as caught:
                future.result(timeout=1)
            self.assertEqual(caught.exception.status, 499)
            self.assertEqual(self.edges(), [])
            future = pool.submit(self.post, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            self.assertTrue(self.broker.revoke_seat_scope(self.tokens[0]))
            self.assertEqual(future.result(timeout=1)[0], 401)
            self.assertEqual(self.edges(), [])
            self.tokens[0] = self.broker.issue_seat_scope(ROOM, self.seats[0], 1, ttl_s=0.3)
            self.api(0, "wait", 401, msg_ids=[mid])
        self.assertEqual(self.edges(), [])
        self.assertEqual(self.broker.revoke_room_scopes(ROOM), 2)
        self.api(1, "peers", 401)

    def test_rebind_removal_and_revocation_reject_all_tools(self):
        mid = self.ask(0, 1)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.post, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            with self.hub.store.transaction() as db:
                rooms.seat_rebind(db, ROOM, self.seats[0], **LOCAL)
                rooms.seat_remove(db, ROOM, self.seats[1])
            self.assertEqual(future.result(timeout=1), (409, {"error": "stale_epoch"}))
        self.assertEqual(self.edges(), [])
        self.broker.revoke_seat_scope(self.tokens[2])
        for op, args in (("peers", {}), ("read", {"msg_id": self.user}), ("wait", {"msg_ids": [mid]}),
                         ("send", {"to_seat_id": self.seats[2], "message": "Late"}),
                         ("work", {"task_id": self.task_id, "action": "claim"})):
            for i in (0, 1):
                self.assertEqual(self.api(i, op, 409, **args)["error"], "stale_epoch")
            self.api(2, op, 401, **args)

    def test_demo_and_close_wake_and_invalidate(self):
        mid = self.ask(0, 1)
        with ThreadPoolExecutor(2) as pool:
            future = pool.submit(self.post, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            pool.submit(self.hub.toggle_demo, True).result(timeout=2)
            self.assertEqual(future.result(timeout=1)[0], 409)
            self.assertEqual(self.edges(), [])
            self.api(0, "peers", 409)
            self.hub.toggle_demo(False)
            self.api(1, "peers", 401)
            self.tokens[0] = self.broker.issue_seat_scope(ROOM, self.seats[0], 1)
            future = pool.submit(self.post, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            pool.submit(self.hub.close).result(timeout=2)
            self.assertEqual(future.result(timeout=1)[0], 503)
        with closing(sqlite3.connect(self.hub.store.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM room_wait_edges").fetchone())

    def test_room_epoch_change_and_dormant_seat(self):
        mid = self.ask(0, 1)
        claimed = self.work("claim")["task"]
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.post, 0, "wait", msg_ids=[mid])
            self.await_edges(mid)
            with self.hub.store.transaction() as db:
                rooms.stop_seat(db, ROOM, self.seats[1])
                resumed = rooms.resume_room(db, ROOM)
            self.assertEqual(future.result(timeout=1), (409, {"error": "stale_epoch"}))
        self.assertEqual(self.edges(), [])
        self.assertEqual(self.work("done", 409, expected_task_epoch=claimed["epoch"])["error"], "stale_epoch")
        self.assertEqual(self.api(0, "send", 409, message="Late", to_seat_id=self.seats[1])["error"], "stale_epoch")
        self.assertEqual(self.api(0, "wait", 409, msg_ids=[mid], timeout_s=1)["error"], "stale_epoch")
        with self.assertRaises(rooms.StaleEpoch):
            self.broker.issue_seat_scope(ROOM, self.seats[0], 1, room_epoch=1)
        self.tokens[0] = self.broker.issue_seat_scope(ROOM, self.seats[0], 1, 60, room_epoch=resumed["epoch"])
        self.assertEqual(self.work("done", expected_task_epoch=claimed["epoch"])["task"]["status"], "done")
        with self.hub.store.transaction() as db:
            rooms.seat_dormant(db, ROOM, self.seats[0])
        self.api(0, "peers", 409)
        with self.hub.store.transaction() as db:
            rooms.room_archive(db, ROOM)
        self.api(2, "peers", 409)

    def work(self, action, status=200, i=0, **args):
        return self.api(i, "work", status, action=action, task_id=self.task_id, **args)

    def test_full_access_claim_needs_both_owner_and_room_token(self):
        owner = self.hub.room_permission_context("local", owner_on_loopback=True)
        with self.hub.store.transaction() as db:
            rooms.seat_set_permission(db, ROOM, self.seats[0], "full_access", **owner)
        self.assertEqual(self.work("claim", 403)["error"], "full_access_local_only")
        self.assertEqual(self.work("claim", 403, made_paths=["missing"])["error"], "full_access_local_only")
        self.app.list_workspaces.assert_not_called()
        args = {"task_id": self.task_id, "action": "claim"}
        self.assertEqual(request(self.port, "POST", BASE + "work", args)[0], 401)
        status, _, raw = request(self.port, "POST", BASE + "work", args, {HEADER: self.tokens[0]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["task"]["owner_seat_id"], self.seats[0])

    def test_work_epochs_owner_and_human_decline_do_not_abort_parent(self):
        self.work("cancelled", 400)
        claimed = self.work("claim")["task"]
        self.assertEqual((claimed["status"], claimed["owner_seat_id"]), ("doing", self.seats[0]))
        self.work("update", 409, i=1, expected_task_epoch=claimed["epoch"])
        handler = Mock(return_value={})
        item = self.hub.request_room_tool_decision(ROOM, self.seats[0], "AskUserQuestion", request_id="request",
                                                   expected_seat_epoch=1, expected_room_epoch=1, handler=handler)
        self.hub.resolve_decision(item["id"], "decline", reason="Not now")
        self.assertEqual(handler.call_args.args[1:], ("decline", "Not now", None))
        with self.hub.store.transaction() as db:
            self.assertEqual(rooms.get_task(db, ROOM, self.task_id), claimed)
        updated = self.work("update", expected_task_epoch=claimed["epoch"], summary="Progress")["task"]
        self.assertEqual(updated["result_summary"], "Progress")
        for action in ("update", "need", "done"):
            self.assertEqual(self.work(action, 409, expected_task_epoch=claimed["epoch"])["error"], "stale_epoch")
        need = self.work("need", expected_task_epoch=updated["epoch"])["task"]
        self.assertEqual(need["status"], "need")
        self.assertEqual(self.work("done", expected_task_epoch=need["epoch"])["task"]["status"], "done")

    def test_scope_local_leases_never_refresh_from_the_store(self):
        self.assertEqual(self.api(0, "work", 400, action="done")["error"], "task_id_required")
        claimed = self.api(0, "work", action="claim")["task"]
        self.assertEqual(claimed["id"], self.task_id)
        self.tokens.append(self.broker.issue_seat_scope(ROOM, self.seats[0], 1))
        for action in ("update", "need", "done"):
            self.assertEqual(self.work(action, 409, i=3)["error"], "task_epoch_required")
        updated = self.work("update", i=3, expected_task_epoch=claimed["epoch"])["task"]
        self.assertEqual(self.api(0, "work", 409, action="done", expected_task_epoch=updated["epoch"])["error"],
                         "stale_epoch")
        self.assertEqual(self.work("done", 409)["error"], "stale_epoch")
        self.assertEqual(self.api(3, "work", action="need")["task"]["epoch"], updated["epoch"] + 1)
        done = self.api(3, "work", action="done")["task"]
        self.assertEqual(done["status"], "done")
        self.assertEqual(self.work("update", i=3, expected_task_epoch=done["epoch"],
                                   summary="post")["task"]["status"], "done")
        self.assertEqual(self.work("update", 409, i=3)["error"], "task_epoch_required")
        self.assertEqual(self.api(3, "work", 400, action="update")["error"], "task_id_required")

    def test_auto_claim_skips_blocked_tasks_and_requires_unambiguous_writeback(self):
        with self.hub.store.transaction() as db:
            blocked = rooms.create_task(db, ROOM, title="Blocked", needs=[self.task_id])["id"]
            other = rooms.create_task(db, ROOM, title="Ready")["id"]
            rooms.admin_update_task(db, ROOM, self.task_id, result_summary="Edited later")
        self.assertEqual(self.api(0, "work", action="claim")["task"]["id"], self.task_id)
        self.assertEqual(self.api(0, "work", action="claim")["task"]["id"], other)
        self.assertEqual(self.api(1, "work", 404, action="claim")["error"], "no_open_task")
        self.assertEqual(self.api(0, "work", 400, action="update")["error"], "task_id_required")
        self.work("done")
        self.assertEqual(self.api(0, "work", action="done")["task"]["id"], other)
        self.assertEqual(self.api(1, "work", action="claim")["task"]["id"], blocked)
        self.assertEqual(self.api(1, "work", action="done")["task"]["status"], "done")

    def test_room_token_redacted_before_persistence(self):
        text = "Do not store " + self.tokens[0]
        sent = self.api(0, "send", to_seat_id=self.seats[1], message=text)
        self.assertEqual(sent["delivered_text"], "Do not store [redacted]")
        self.work("claim")
        self.work("update", summary=text)
        with self.hub.store.transaction() as db:
            self.assertEqual(rooms.get_message(db, ROOM, sent["msg_id"])["body"], sent["delivered_text"])
            self.assertEqual(rooms.get_task(db, ROOM, self.task_id)["result_summary"], sent["delivered_text"])

    def test_room_artifacts_verified_and_committed_with_task(self):
        data = b"room result"
        (self.project / "output.txt").write_bytes(data)
        for path in ("../output.txt", ".env", "missing", str(self.project / "output.txt")):
            self.work("claim", 400, made_paths=["output.txt", path])
        self.assertEqual(self.work("claim")["task"]["epoch"], 2)
        result = self.work("done", expected_task_epoch=2, made_paths=["output.txt"])
        self.assertEqual(result["task"]["status"], "done")
        item, = result["artifacts"]
        self.assertEqual((item["task_id"], item["scope"], item["rel_path"]), (self.task_id, "room_task", "output.txt"))
        self.assertEqual((item["sha256"], item["size_bytes"]), (sha256(data).hexdigest(), len(data)))
        self.assertNotIn("workspace_root_real", item)
        with self.hub.store.transaction() as db:
            row, = db.execute("SELECT * FROM task_artifacts").fetchall()
            self.assertEqual(row["artifact_id"], item["artifact_id"])
            self.assertEqual(row["scope"], "room_task")

    def test_claim_pins_epoch_across_unlocked_hash_and_reopen(self):
        (self.project / "output").write_bytes(b"original")
        fingerprint = made_service._fingerprints

        def race(root, paths):
            files = fingerprint(root, paths)
            self.assertEqual(self.hub._active_writes, 0)
            with self.hub.store.transaction() as db:
                rooms.claim_task(db, ROOM, self.task_id, self.seats[1], expected_room_epoch=1, expected_seat_epoch=1)
                rooms.seat_remove(db, ROOM, self.seats[1])
            return files

        with patch.object(made_service, "_fingerprints", side_effect=race):
            result = self.api(0, "work", 409, action="claim", made_paths=["output"])
        self.assertEqual(result["error"], "stale_epoch")
        self.assertEqual(self.work("update", 409)["error"], "task_epoch_required")
        with self.hub.store.transaction() as db:
            task = rooms.get_task(db, ROOM, self.task_id)
            self.assertEqual((task["status"], task["epoch"]), ("open", 3))
            self.assertIsNone(db.execute("SELECT 1 FROM task_artifacts").fetchone())

    def test_reclaim_replaces_only_incompatible_artifact_metadata(self):
        other = self.project.parent / "other"
        other.mkdir()
        (self.project / "old").write_bytes(b"previous")
        (other / "new").write_bytes(b"current")
        self.app.list_workspaces.return_value.append({"id": "other", "path": str(other)})
        self.work("claim", made_paths=["old"])
        with self.hub.store.transaction() as db:
            rooms.seat_remove(db, ROOM, self.seats[0])
            seat = rooms.seat_rebind(db, ROOM, self.seats[1], **(LOCAL | {"workspace_id": "other"}))
        self.tokens[1] = self.broker.issue_seat_scope(ROOM, self.seats[1], seat["epoch"])
        result = self.work("claim", i=1, made_paths=["new"])
        self.assertEqual(result["artifacts"][0]["sha256"], sha256(b"current").hexdigest())
        self.assertEqual((self.project / "old").read_bytes(), b"previous")
        with self.hub.store.transaction() as db:
            row, = db.execute("SELECT * FROM task_artifacts WHERE scope='room_task' AND task_id=?", (self.task_id,))
            self.assertEqual((row["rel_path"], Path(row["workspace_root_real"])), ("new", other))
            rooms.admin_update_task(db, ROOM, self.task_id, status="open")
        self.work("claim", i=1)  # No new paths: keep compatible metadata.
        self.app.list_workspaces.return_value = [{"id": "other", "path": str(self.project)}]
        self.work("update", 403, i=1, made_paths=["old"])  # Ordinary updates cannot replace a binding.
        with self.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT rel_path FROM task_artifacts").fetchone()[0], "new")
            rooms.seat_remove(db, ROOM, self.seats[1])
        self.app.list_workspaces.return_value = [{"id": "ws", "path": str(self.project)}]
        self.work("claim", i=2)
        self.work("done", i=2, made_paths=["old"])

    def test_incomplete_worktree_and_remote_artifacts_fail_before_reading(self):
        (self.project / "file").write_bytes(b"base")
        with self.hub.store.transaction() as db:
            remote = rooms.add_seat(db, ROOM, **(LOCAL | {"node_id": "peer"}))
        self.tokens.append(self.broker.issue_seat_scope(ROOM, remote["id"], 1))
        self.assertEqual(self.work("claim", 501, i=3, made_paths=["file"])["error"], "use_drop_v2_or_handoff")
        for job, branch in (("job", None), (None, "hyperade/job")):
            with self.hub.store.transaction() as db:
                rooms.seat_touch_activity(db, ROOM, self.seats[0], worktree_task_id=job, worktree_branch=branch)
            self.assertEqual(self.work("claim", 409, made_paths=["file"])["error"], "invalid_worktree_binding")
        self.app.list_workspaces.assert_not_called()

    def test_managed_worktree_only_checks_target_registration_and_identity(self):
        self.app.data_dir = self.project.parent / "node"
        tree = self.app.data_dir / "worktrees" / worktree._repo_hash(str(self.project)) / "job"
        tree.mkdir(parents=True)
        common = self.project / ".git"
        common.mkdir()
        (tree / ".git").write_bytes(b"gitdir: linked")
        (self.project / "file").write_bytes(b"base")
        (tree / "file").write_bytes(b"checkout")
        with self.hub.store.transaction() as db:
            rooms.seat_touch_activity(db, ROOM, self.seats[0], worktree_task_id="job", worktree_branch="hyperade/job")

        # Only Git's process output is synthetic. Exercise registration, identity and file checks.
        listing = (f"worktree {self.project}\0branch refs/heads/main\0\0"
                   f"worktree {tree.parent / 'sibling'}\0branch refs/heads/hyperade/sibling\0\0"
                   f"worktree {tree}\0branch refs/heads/hyperade/job\0\0").encode()
        with (patch.object(worktree, "Git") as run_git, patch.object(worktree, "_dirty") as dirty,
              patch.object(worktree, "_changed_includes") as includes):
            git = run_git.return_value
            git.run.side_effect = lambda command, *args: listing if command == "worktree" else str(common).encode()
            target = git.at.return_value
            target.run.return_value = f"{common}\n{tree}\nrefs/heads/hyperade/other".encode()
            self.work("claim", 403, made_paths=["file"])
            target.run.return_value = f"{common}\n{tree}\nrefs/heads/hyperade/job".encode()
            listing = listing.replace(b"hyperade/job", b"hyperade/wrong")
            self.work("claim", 403, made_paths=["file"])
            listing = listing.replace(b"hyperade/wrong", b"hyperade/job")
            result = self.work("claim", made_paths=["file"])
            self.assertTrue(git.at.called)
            self.assertTrue(all(call.args == (tree,) for call in git.at.call_args_list))
            dirty.assert_not_called()
            includes.assert_not_called()
        self.assertEqual(result["artifacts"][0]["sha256"], sha256(b"checkout").hexdigest())
        self.app.worktrees.assert_not_called()

    def test_recheck_binding_after_hashing_and_rollback_on_artifact_limit(self):
        names = [f"out-{n}" for n in range(13)]
        for name in names:
            (self.project / name).write_bytes(b"content")
        self.work("claim", made_paths=names[:12])
        result = self.work("done", 409, expected_task_epoch=2, made_paths=names[12:])
        self.assertEqual(result["error"], "artifact_limit_reached")
        with self.hub.store.transaction() as db:
            task = rooms.get_task(db, ROOM, self.task_id)
            self.assertEqual((task["epoch"], task["status"]), (2, "doing"))

        def change_binding(_):
            self.assertEqual(self.hub._active_writes, 0)
            with self.hub.store.transaction() as db:
                rooms.seat_touch_activity(db, ROOM, self.seats[0], worktree_task_id="changed")
            return [{"id": "ws", "path": str(self.project)}]

        self.app.list_workspaces.side_effect = change_binding
        self.work("done", 403, expected_task_epoch=2, made_paths=names[:1])
        with self.hub.store.transaction() as db:
            self.assertEqual(rooms.get_task(db, ROOM, self.task_id), task)
