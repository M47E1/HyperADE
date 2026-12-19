"""B5-05: real loopback Hub, ledger and node routes, with isolated agent receipts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import count
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, normalize_turn_request, utc_now
from hyperade_git_ops import create_worktree, delete_worktree, list_worktrees
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.room_runner import worktree_task_id
from hyperade_hub_gateway.server import GatewayServer
from hyperade_node_agent import NodeApp
from hyperade_state_store import made, rooms, search
from test_hub_gateway import TOKEN, request, running

BASE = "/api/rooms"
LOCAL = dict(node_id="local", adapter_id="codex", workspace_id="source")
READER = dict(LOCAL, permission_tier="read_only")
HEADER = "X-HyperADE-Room-Token"


def git(root, *args, data=b""):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=root, env=env,
                            capture_output=True, input=data, timeout=10, check=True)
    return result.stdout.decode().strip()


def repository(root):
    # Seed an isolated object database, never stage/commit the checkout under test.
    root.mkdir()
    git(root, "init", "--template=", "-b", "main")
    blob = git(root, "hash-object", "-w", "--stdin", data=b"base\n")
    tree = git(root, "mktree", data=f"100644 blob {blob}\tfile.txt\n".encode())
    stamp = "Test <test@example.invalid> 1700000000 +0000"
    obj = f"tree {tree}\nauthor {stamp}\ncommitter {stamp}\n\nfixture\n"
    head = git(root, "hash-object", "-t", "commit", "-w", "--stdin", data=obj.encode())
    git(root, "update-ref", "refs/heads/main", head)
    git(root, "read-tree", "-m", "-u", "HEAD")


class RoomRunnerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.repo = self.root / "source"
        self.catalog = {"source": str(self.repo)}
        self.calls = []
        self.serial = count(1)
        self.seq = count(1)
        self.tree_lock = Lock()
        # Exercise the production Node route parser, /turns validation and Git
        # operations, without starting an agent CLI or discovering user workspaces.
        app = self.app = Mock(node_id="local", instance_id="fixture")
        app.name = "Embedded"
        app.stream_events.return_value = ()
        app.health.return_value = {"adapters": {"codex": {}}}
        app.list_workspaces.side_effect = lambda _: [{"id": k, "path": v} for k, v in self.catalog.items()]
        app.worktrees.side_effect = self.worktrees
        app.start_turn.side_effect = self.start
        app.steer_or_stop.return_value = {"ok": True}
        app.get_thread.side_effect = lambda aid, tid: {"id": tid, "running": False, "messages": []}
        app.request.side_effect = self.node_request
        stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        self.hub = Gateway(data_dir=self.root / "hub", local_node=EmbeddedNode(app))
        self.runner = self.hub.room_runner
        self.server = stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        self.port = self.server.server_port

    def node_request(self, *args):
        self.assertFalse(self.hub.lock._is_owned())
        self.assertTrue(self.hub.store._lock.acquire(timeout=2), "Node request under SQLite transaction")
        self.hub.store._lock.release()
        return NodeApp.request(self.app, *args)

    def start(self, adapter, payload):
        req = normalize_turn_request(payload)
        i = next(self.serial)
        receipt = dict(thread_id=req.thread_id or f"thread-{i}", turn_id=f"turn-{i}", turn_seq=i,
                       node_instance_id=self.app.instance_id)
        self.calls.append((payload, receipt))
        return receipt

    def worktrees(self, adapter, workspace_id, action, **kwargs):
        self.assertEqual(workspace_id, "source")
        with self.tree_lock:
            if action == "list":
                return list_worktrees(self.repo, self.root)
            if action == "delete":
                self.assertIs(kwargs["force"], False)
                result = delete_worktree(self.repo, self.root, **kwargs)
                self.catalog.pop("ws-" + result["task_id"])
                return result
            self.assertEqual(action, "create")
            tree = create_worktree(self.repo, self.root, **kwargs)
            wid = "ws-" + tree["task_id"]
            self.catalog[wid] = tree["path"]
            return dict(tree, workspace_id=wid)

    def api(self, method, path="", data=None, status=200, *, headers=None, auth=True):
        result, _, raw = request(self.port, method, path if path.startswith("/api/") else BASE + path,
                                 data, headers, auth=auth)
        self.assertEqual(result, status, (path, raw[:300]))
        return json.loads(raw)

    def room(self, *seats, mode="divide", **fields):
        value = self.api("POST", data=dict(title="Room", mode=mode, seats=list(seats), **fields), status=201)
        self.assertEqual(set(value), {"room"})
        self.rid = value["room"]["id"]
        self.path = "/" + self.rid
        detail = self.api("GET", self.path)
        self.assertEqual(set(detail), {"room", "seats", "tasks", "active_snapshots"})
        self.assertEqual(value["room"], detail["room"])
        return detail["seats"]

    def send(self, body="Begin", status=200, **args):
        return self.api("POST", self.path + "/message", dict(body=body, **args), status)

    def seat_path(self, seat):
        return self.path + "/seats/" + seat["id"]

    def seat(self, seat, status=200, **changes):
        return self.api("POST", self.seat_path(seat), changes, status).get("seat")

    def state(self):
        return self.api("GET", self.path)

    def messages(self):
        return self.api("GET", self.path + "/messages")["messages"]

    def call_for(self, seat):
        tid = next(s["thread_id"] for s in self.state()["seats"] if s["id"] == seat["id"])
        return next(call for call in reversed(self.calls) if call[1]["thread_id"] == tid)

    def publish(self, call, kind="turn.completed", **fields):
        receipt = call[1]
        event = dict(type=kind, ts=utc_now(), node_id="local", adapter_id="codex", seq=next(self.seq),
                     thread_id=receipt["thread_id"], payload=dict(turn_id=receipt["turn_id"], **fields))
        self.hub._publish(event, demo=False)

    def drain(self):
        self.runner._callbacks.submit(lambda: None).result(timeout=8)

    def finish(self, call, text="ok", kind="turn.completed", **fields):
        self.publish(call, kind, text=text, **fields)
        self.drain()

    def mcp(self, seat, operation, status=200, **args):
        env = self.runner.mcp_env(self.rid, seat["id"], seat["epoch"])
        return self.api("POST", "/mcp/" + operation, args, status,
                        headers={HEADER: env["HYPERADE_ROOM_TOKEN"]}, auth=False)

    def test_slug_boundaries(self):
        self.assertEqual(worktree_task_id("R_O_OM.1", "..J&J...", 10), "rm-room1-j-j-e10")
        self.assertEqual(worktree_task_id("!", "🎒", 1), "rm-room-seat-e1")
        for epoch in (1, 2**63 - 1, 10**24, 10**90):
            task = worktree_task_id("aB_" * 250, "✦A_" * 150, epoch)
            self.assertRegex(task, r"^[a-z0-9][a-z0-9_-]{0,47}$")
            if epoch < 10**25:
                self.assertTrue(task.endswith(f"-e{epoch}"))
        self.assertNotEqual(worktree_task_id("room", "abc", 11), worktree_task_id("room", "abc", 12))

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_parallel_git_isolation_dirty_retirement_and_rebind(self):
        repository(self.repo)
        a, b = self.room(dict(LOCAL, is_starter=True), dict(LOCAL, is_starter=True))
        rendezvous = Barrier(2, timeout=4)

        def edit(adapter, payload):
            path = Path(self.catalog[payload["workspace_id"]])
            self.assertNotEqual(path, self.repo)
            rendezvous.wait()
            (path / "file.txt").write_bytes(path.name.encode())
            return self.start(adapter, payload)

        self.app.start_turn.side_effect = edit
        self.send()
        seats = self.state()["seats"]
        paths = [Path(self.catalog[self.call_for(s)[0]["workspace_id"]]) for s in seats]
        self.assertNotEqual(paths[0], paths[1])
        for s, path in zip(seats, paths):
            self.assertEqual(git(path, "branch", "--show-current"), "hyperade/" + path.name)
            self.assertEqual(s["worktree_branch"], "hyperade/" + path.name)
            self.assertEqual((path / "file.txt").read_text(), s["worktree_task_id"])
            self.finish(self.call_for(s))
        self.assertEqual((self.repo / "file.txt").read_bytes(), b"base\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.app.start_turn.side_effect = self.start
        for path in (self.seat_path(a), self.path):
            self.assertEqual(self.api("DELETE", path, status=409)["error"], "dirty_worktree")
        self.seat(a, 409, action="rebind", **LOCAL)
        self.assertEqual(self.state()["room"]["status"], "active")
        self.assertEqual(self.state()["seats"][0]["epoch"], 1)
        (paths[0] / "file.txt").write_bytes(b"base\n")
        self.api("DELETE", self.path, status=409)
        self.assertTrue(paths[0].exists(), "preflight all trees before deleting any")
        bound = self.seat(a, action="rebind", expected_seat_epoch=1, **LOCAL)
        self.assertEqual(bound["epoch"], 2)
        self.assertFalse(paths[0].exists())
        self.send("@atlas continue")
        task = self.state()["seats"][0]["worktree_task_id"]
        self.assertNotEqual(task, paths[0].name)
        self.assertTrue(task.endswith("-e2"))
        self.finish(self.calls[-1])
        self.send("@atlas again")
        self.assertEqual(self.calls[-1][0]["workspace_id"], "ws-" + task)
        self.finish(self.calls[-1])
        (paths[1] / "file.txt").write_bytes(b"base\n")
        self.assertTrue(self.api("DELETE", self.path)["ok"])
        self.assertEqual(set(self.catalog), {"source"})

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_epoch_race_rolls_back_only_fresh_checkout(self):
        repository(self.repo)
        (a,) = self.room(LOCAL)

        def race(*args, **kw):
            tree = self.worktrees(*args, **kw)
            if kw.get("action") == "create":
                with self.hub.store.transaction() as db:
                    rooms.seat_rebind(db, self.rid, a["id"], **dict(LOCAL, workspace_id="other"))
            return tree

        self.app.worktrees.side_effect = race
        self.assertEqual(self.send(status=409)["error"], "stale_epoch")
        seat = self.state()["seats"][0]
        self.assertEqual((seat["workspace_id"], seat["epoch"], seat["worktree_task_id"]), ("other", 2, None))
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.assertEqual(set(self.catalog), {"source"})
        self.assertFalse(self.calls)

    def test_remote_never_falls_back_to_source(self):
        node = Mock()
        self.hub.remote["peer"] = node
        self.addCleanup(self.hub.remote.pop, "peer")
        self.room(dict(LOCAL, node_id="peer"))
        node.request.return_value = reply({"error": "unsupported"}, 400)
        self.send(status=400)
        node.request.assert_called_once()
        self.assertTrue(node.request.call_args.args[1].endswith("/worktrees"))
        self.assertEqual(self.state()["seats"][0]["status"], "idle")

        def remote(method, target, headers, raw):
            body = json.loads(raw)
            if target.endswith("/worktrees"):
                task = body["task_id"]
                return reply({"task_id": task, "branch": "hyperade/" + task, "workspace_id": "isolated"}, 201)
            self.assertTrue(target.endswith("/turns"))
            self.assertEqual(body["workspace_id"], "isolated")
            return reply(self.start("codex", body))

        node.request.side_effect = remote
        self.send()
        self.assertTrue(self.state()["seats"][0]["worktree_task_id"])

    def test_starter_needs_atomic_review_and_idle(self):
        a, b = self.room(READER, dict(READER, is_starter=True))
        jobs = self.path + "/tasks"
        first = self.api("POST", jobs, {"title": "First"}, 201)["task"]
        second = self.api("POST", jobs, {"title": "Second", "needs": [first["id"]]}, 201)["task"]
        self.drain()
        self.assertEqual(self.calls, [])
        result = self.send()
        self.assertEqual(result["room"]["phase"], "running")
        self.assertEqual(set(result), {"message", "room"})
        self.assertEqual(self.call_for(b), self.calls[0])
        self.assertEqual(len(self.calls), 1)
        self.finish(self.calls[0])
        tasks = self.state()["tasks"]
        self.assertEqual([t["status"] for t in tasks], ["doing", "open"])
        self.assertEqual(tasks[0]["owner_seat_id"], a["id"])
        self.assertIn(first["id"], self.calls[-1][0]["prompt"])
        self.finish(self.calls[-1], "first result")
        tasks = self.state()["tasks"]
        self.assertEqual([t["status"] for t in tasks], ["done", "doing"])
        self.assertEqual(tasks[1]["owner_seat_id"], a["id"])
        self.assertIn(second["id"], self.calls[-1][0]["prompt"])
        self.assertIn("first result", self.calls[-1][0]["prompt"])
        self.finish(self.calls[-1], "second result")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.runner.advance_room, [self.rid] * 4))
        review, = (t for t in self.state()["tasks"] if t["kind"] == "review")
        self.assertEqual((review["status"], review["owner_seat_id"]), ("doing", b["id"]))
        self.assertEqual(review["needs"], [first["id"], second["id"]])
        self.assertEqual(self.call_for(b), self.calls[-1])
        self.finish(self.calls[-1], "approved")
        self.runner.advance_room(self.rid)
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.assertEqual([t["status"] for t in self.state()["tasks"]], ["done"] * 3)
        self.assertEqual(len(self.calls), 4)
        self.app.worktrees.assert_not_called()

    def test_mcp_task_update_advances_without_waiting_for_terminal(self):
        a, b = self.room(READER, READER)
        task = self.api("POST", self.path + "/tasks", {"title": "Work"}, 201)["task"]
        self.drain()
        self.send()
        claimed = self.mcp(a, "work", action="claim", task_id=task["id"])["task"]
        self.mcp(a, "work", action="done", task_id=task["id"], expected_task_epoch=claimed["epoch"])
        self.drain()
        review = self.state()["tasks"][-1]
        self.assertEqual((review["kind"], review["owner_seat_id"]), ("review", b["id"]))
        self.finish(self.call_for(b))
        self.finish(self.call_for(a))
        self.assertEqual(self.state()["room"]["phase"], "idle")

    def test_concurrent_review_creation_and_stopped_work_is_not_restarted(self):
        a, b = self.room(READER, READER)
        with self.hub.store.transaction() as db:
            job = rooms.create_task(db, self.rid, title="Work")
            guards = dict(expected_room_epoch=1, expected_seat_epoch=1)
            claimed = rooms.claim_task(db, self.rid, job["id"], a["id"], **guards)
            rooms.update_task(db, self.rid, job["id"], seat_id=a["id"], status="done",
                              expected_task_epoch=claimed["epoch"], **guards)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.runner.advance_room, [self.rid] * 4))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.call_for(b), self.calls[0])
        self.assertEqual([t["kind"] for t in self.state()["tasks"]], ["work", "review"])
        self.seat(b, action="stop", pause_room=False)
        self.finish(self.calls[0], "late")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.state()["tasks"][1]["status"], "open")
        self.assertEqual(self.state()["room"]["phase"], "idle")

    def test_blind_isolation_and_lead_synthesis(self):
        a, b, c = self.room(READER, READER, READER, mode="independent")
        self.seat(c, action="dormant")
        secret = "BlindCanaryB"
        with self.hub.store.transaction() as db:
            rooms.append_message(db, self.rid, root_id="older", from_seat_id=b["id"], body=secret, kind="answer",
                                 expected_room_epoch=1, expected_seat_epoch=1)
            task = rooms.create_task(db, self.rid, title=secret)
            binding = made.Binding(task["id"], "local", "codex", str(self.repo), scope="room_task")
            made.register(db, binding, {secret: (12, "a" * 64)})
        self.assertEqual(self.send("What is best?")["room"]["phase"], "blind_collect")
        self.assertEqual(len(self.calls), 2)
        left, right = self.call_for(a), self.call_for(b)
        self.assertEqual(left[0]["prompt"], right[0]["prompt"])
        self.assertIn("What is best?", left[0]["prompt"])
        self.assertNotIn(secret, left[0]["prompt"])
        self.assertNotIn("rmtok-", json.dumps(self.calls))
        self.publish(right, "turn.delta", delta=secret)
        snapshot, = self.state()["active_snapshots"]
        self.assertEqual((snapshot["seat_id"], snapshot["text_buf"], snapshot["meta"]), (b["id"], secret, {}))
        self.finish(right, secret + " password=fake-value\n" + "y" * 70000)
        peer = self.messages()[0]
        self.assertEqual(peer["from_seat_id"], b["id"])
        self.assertEqual(self.mcp(a, "read", 403, msg_id=peer["id"])["error"], "blind_phase_isolated")
        self.assertEqual(self.mcp(a, "send", 403, message="Hi", to_seat_id=b["id"])["error"], "blind_phase_isolated")
        with self.hub.store.transaction() as db:
            self.assertTrue(search.query(db, secret), "Canary must be present in the unfiltered turn index")
            task_id = db.execute("SELECT id FROM tasks WHERE thread_id=?", (right[1]["thread_id"],)).fetchone()[0]
        self.assertEqual(self.api("GET", "/api/search?q=" + secret), {"results": []})
        self.seat(b, action="afresh")
        self.assertEqual(self.api("GET", "/api/search?q=" + secret), {"results": []})
        self.api("GET", f"/api/tasks/{task['id']}/made", status=404)
        self.assertEqual(self.api("GET", f"/api/tasks/{task_id}/made", status=403)["error"], "blind_phase_isolated")
        self.api("POST", f"/api/tasks/{task_id}/made", {"paths": [secret]}, status=403)
        self.finish(left, "stale", room_epoch=0)
        self.finish(left, "stale", seat_epoch=0)
        self.assertEqual(self.state()["room"]["phase"], "blind_collect")
        self.assertEqual(len(self.calls), 2)
        self.publish(left, "turn.delta", delta="private thought", sessionUpdate="agent_thought_chunk")
        self.publish(left, "turn.delta", delta="Answer A")
        self.finish(left, "")
        self.assertEqual(self.state()["room"]["phase"], "synthesizing")
        self.assertEqual(len(self.calls), 3)
        summary = self.call_for(a)
        self.assertEqual(summary, self.calls[2])
        prompt = summary[0]["prompt"]
        for expected in ("Answer A", secret, "[REDACTED]"):
            self.assertIn(expected, prompt)
        for unexpected in ("stale", "fake-value", "private thought"):
            self.assertNotIn(unexpected, prompt)
        self.assertLess(len(prompt), 42000)
        self.finish(left, "late old answer")
        self.assertEqual(self.state()["room"]["phase"], "synthesizing")
        self.finish(summary, "Conclusion")
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.assertEqual(self.messages()[0]["body"], "Conclusion")
        self.assertEqual(len({m["root_id"] for m in self.messages()[:4]}), 1)
        self.assertTrue(self.api("GET", "/api/search?q=" + secret)["results"])
        self.send("请@beacon 解释")
        self.assertEqual(self.call_for(b), self.calls[-1])
        self.assertEqual(len(self.calls), 4)
        self.finish(self.calls[-1])
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.send("New question")
        self.assertTrue(all("thread_id" not in c[0] and secret not in c[0]["prompt"] for c in self.calls[-2:]))

    def test_stale_binding_and_lead_fallback(self):
        a, b, c = self.room(READER, READER, READER, mode="independent")
        self.send()
        old = self.call_for(a)
        self.seat(a, action="dormant")
        self.finish(old, "retired answer")
        self.finish(self.call_for(c), kind="turn.stopped")
        self.finish(self.call_for(b), kind="turn.failed")
        self.assertEqual(self.state()["room"]["phase"], "synthesizing")
        self.assertEqual(self.state()["room"]["lead_seat_id"], b["id"])
        self.assertNotIn("retired answer", self.calls[-1][0]["prompt"])
        self.finish(self.calls[-1])
        self.assertEqual(self.state()["room"]["phase"], "idle")

    def test_single_seat_self_review_and_budget_brake_on_synthesis(self):
        (seat,) = self.room(READER)
        self.api("POST", self.path + "/tasks", {"title": "Solo"}, 201)
        self.drain()
        self.send()
        self.finish(self.calls[-1])
        self.finish(self.calls[-1])
        review = self.state()["tasks"][-1]
        self.assertEqual((review["kind"], review["owner_seat_id"]), ("review", seat["id"]))
        self.assertIn("self-review", review["description"])
        self.finish(self.calls[-1])
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.room(READER, READER, mode="independent", max_turns=2)
        self.runner.dispatch(self.rid, "Independent", "scheduled")
        count_before = len(self.calls)
        for call in self.calls[-2:]:
            self.finish(call)
        state = self.state()
        self.assertEqual((state["room"]["status"], state["room"]["epoch"]), ("paused", 2))
        self.assertEqual(len(self.calls), count_before)
        self.assertEqual(self.messages()[0]["kind"], "system")
        self.assertIn("max_turns", self.messages()[0]["body"])

    def test_receipt_required_and_rejection_does_not_leave_seat_busy(self):
        self.room(READER)
        self.app.start_turn.side_effect = lambda *_: {"thread_id": "invalid", "accepted": False}
        with self.assertRaises(AdapterError) as caught:
            self.runner.dispatch(self.rid, "Question", "tick")
        self.assertEqual(caught.exception.code, "unconfirmed_receipt")
        self.assertEqual(self.state()["seats"][0]["status"], "idle")
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.assertFalse(self.hub.room_broker._tokens)

    def test_exact_page_boundary_and_clamping(self):
        self.room()
        with self.hub.store.transaction() as db:
            for n in range(101):
                rooms.append_message(db, self.rid, root_id="pages", kind="system", body=str(n))
        path = self.path + "/messages"
        self.assertEqual(len(self.api("GET", path + "?limit=-3")["messages"]), 1)
        first = self.api("GET", path + "?limit=999")
        self.assertEqual(len(first["messages"]), 100)
        self.assertTrue(first["has_more"])
        last = self.api("GET", path + "?limit=1&before_id=" + str(first["messages"][-1]["id"]))
        self.assertFalse(last["has_more"])
        self.assertEqual(last["messages"][0]["body"], "0")

    def test_fast_terminal_before_receipt_and_stop_stale_epoch(self):
        (a,) = self.room(READER)

        def fast(*args):
            receipt = self.start(*args)
            self.publish(self.calls[-1], text="early")
            return receipt

        self.app.start_turn.side_effect = fast
        self.send()
        self.drain()
        self.assertEqual(self.messages()[0]["body"], "early")
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.app.start_turn.side_effect = self.start
        self.send()
        old = self.calls[-1]
        self.seat(a, action="stop", pause_room=False)
        self.drain()
        self.send()
        self.finish(old, "must not land")
        self.assertEqual(self.state()["seats"][0]["status"], "busy")
        self.finish(self.calls[-1], "fresh")
        self.assertNotIn("must not land", [m["body"] for m in self.messages()])

    def test_dispatch_budget_no_owner_no_implicit_git_actions(self):
        (a,) = self.room(READER, max_turns=1)
        dispatch = self.runner.dispatch
        with self.assertRaises(rooms.RoomNotFound):
            dispatch("missing", "Question", "run")
        dispatch(self.rid, "Tick", "automation1")
        self.finish(self.calls[-1])
        self.assertEqual(self.state()["room"]["unassisted_turns"], 1)
        self.assertEqual(self.messages()[-1]["kind"], "system")
        self.assertIn("automation1", self.messages()[-1]["root_id"])
        with self.assertRaises(rooms.RoomPaused):
            dispatch(self.rid, "Tick", "automation2")
        room = self.state()["room"]
        self.assertEqual((room["status"], room["epoch"]), ("paused", 2))
        with self.assertRaises(rooms.RoomPaused):
            dispatch(self.rid, "Tick", "automation3")
        self.assertEqual(len(self.calls), 1)
        self.api("POST", self.path + "/resume", {"reset_turns": False})
        self.send("Human input")
        self.finish(self.calls[-1])
        self.assertEqual(self.state()["room"]["unassisted_turns"], 1)
        self.seat(a, permission_tier="full_access")
        with self.assertRaises(rooms.FullAccessLocalOnly):
            dispatch(self.rid, "Tick", "automation4")
        self.assertTrue(all(call.args[1].endswith("/turns") for call in self.app.request.call_args_list))
        self.api("POST", self.path + "/archive", {})
        with self.assertRaises(rooms.RoomArchived):
            dispatch(self.rid, "Tick", "automation5")
        self.api("DELETE", self.path)
        with self.assertRaises(rooms.RoomDeleted):
            dispatch(self.rid, "Tick", "automation6")

    def test_automation_brake_while_busy_and_native_thread_alias(self):
        self.room(READER, max_turns=1)
        self.runner.dispatch(self.rid, "Tick", "first")
        with self.assertRaises(rooms.RoomPaused):
            self.runner.dispatch(self.rid, "Tick", "second")
        self.assertEqual(self.state()["room"]["status"], "paused")
        self.app.steer_or_stop.assert_called_once()
        self.api("POST", self.path + "/resume", {})
        self.send()
        body, receipt = self.calls[-1]
        self.finish((body, dict(receipt, thread_id="native")), "Final", initial_thread_id=receipt["thread_id"])
        self.assertEqual(self.state()["seats"][0]["thread_id"], "native")
        self.assertEqual(self.messages()[0]["body"], "Final")

    def test_http_contract_pagination_epochs_and_tombstones(self):
        self.room()
        self.assertEqual(self.api("GET", "?status=active&limit=0")["rooms"][0]["id"], self.rid)
        self.assertIsNone(self.state()["room"]["lead_seat_id"])
        a, b = [self.api("POST", self.path + "/seats", READER, 201)["seat"] for _ in range(2)]
        self.assertIs(a["is_starter"], False)
        self.assertEqual(self.state()["room"]["lead_seat_id"], a["id"])
        self.assertEqual(self.seat(b, action="dormant")["status"], "dormant")
        self.assertEqual(self.seat(b, action="wake")["status"], "idle")
        self.assertEqual(self.seat(b, permission_tier="plan")["permission_tier"], "plan")
        self.assertEqual(self.seat(b, action="rebind", workspace_id="new")["workspace_id"], "new")
        self.assertIsNone(self.seat(b, action="afresh")["thread_id"])
        self.seat(b, 409, action="stop", expected_seat_epoch=1)
        self.send("hello")
        self.finish(self.calls[-1])
        self.send("next")
        self.finish(self.calls[-1])
        page = self.api("GET", self.path + "/messages?limit=2")
        self.assertTrue(page["has_more"])
        last = page["messages"][-1]["id"]
        tail = self.api("GET", self.path + f"/messages?before_id={last}&limit=2")
        self.assertFalse(tail["has_more"])
        self.assertEqual(page["messages"] + tail["messages"], self.messages())
        self.assertEqual([m["body"] for m in self.messages()], ["ok", "next", "ok", "hello"])
        self.api("POST", self.path + "/pause", {"expected_room_epoch": 2}, 409)
        paused = self.api("POST", self.path + "/pause", {"expected_room_epoch": 1})["room"]
        self.assertEqual((paused["epoch"], paused["status"]), (2, "paused"))
        self.send(status=409)
        room = self.api("POST", self.path + "/resume", {"expected_room_epoch": 2})["room"]
        self.assertEqual((room["epoch"], room["unassisted_turns"]), (3, 0))
        self.send(status=409, expected_room_epoch=2)
        self.assertEqual(self.seat(b, action="stop", expected_room_epoch=3)["status"], "idle")
        self.api("POST", self.path + "/resume", {})
        path = self.path + "/tasks"
        task = self.api("POST", path, {"title": "Check", "kind": "review"}, 201)["task"]
        self.assertEqual(self.api("GET", path), {"tasks": [task]})
        self.api("POST", path, {"title": "Again", "kind": "review"}, 409)
        self.assertEqual(self.api("DELETE", self.seat_path(a))["seat"]["status"], "removed")
        self.assertEqual(self.state()["room"]["lead_seat_id"], b["id"])
        self.api("DELETE", self.seat_path(a), status=404)
        token = self.hub.room_broker.issue_seat_scope(self.rid, b["id"], self.state()["seats"][1]["epoch"])
        self.assertEqual(self.api("POST", self.path + "/archive", {})["room"]["status"], "archived")
        self.api("POST", "/mcp/peers", {}, 401, headers={HEADER: token}, auth=False)
        self.assertEqual(self.api("GET", "?status=archived&limit=101")["rooms"][0]["id"], self.rid)
        self.send(status=409)
        deleted = self.api("DELETE", self.path)
        self.assertIs(deleted["ok"], True)
        self.assertEqual(deleted["room"]["status"], "deleted")
        for method in ("GET", "DELETE"):
            self.api(method, self.path, status=410)
        self.api("GET", "/missing", status=404)

    def test_http_security_and_demo_revocation(self):
        (a,) = self.room(READER)
        for method in ("GET", "POST", "DELETE"):
            path = self.path if method != "POST" else self.path + "/archive"
            for headers in ({"Authorization": "Bearer scoped"}, {"User-Agent": "Mobile"}, {HEADER: "not-owner"}):
                self.api(method, path, status=403, headers=headers)
            self.api(method, path, status=401, auth=False)
        self.api("PATCH", self.seat_path(a), {}, 405)
        for path in (self.path, self.seat_path(a)):
            self.api("DELETE", path, {"fake": True}, 400)
            self.api("DELETE", path + "?force=1", status=400)
        for query in ("?limit=9&limit=8", "?status=paused", "?limit=NaN", "?bogus=x"):
            self.api("GET", query, status=400)
        for path in ("/../rooms", "/%2e%2e", "/abc%2Ftasks", self.path + "?force=1",
                     self.path + "/tasks?limit=8", self.path + "/messages?before_id=0"):
            self.api("GET", path, status=400)
        self.api("POST", self.path + "/archive?x=y", {}, 400)
        self.api("POST", self.path + "/message", {"body": "hi", "owner_on_loopback": True}, 400)
        self.seat(a, 400, action="unknown")
        self.seat(a, 400, action="permission", permission_tier="ask")
        full = dict(LOCAL, permission_tier="full_access")
        remote = dict(full, node_id="peer")
        self.api("POST", data={"title": "Rollback", "mode": "divide", "seats": [READER, remote]}, status=403)
        self.assertEqual(len(self.api("GET")["rooms"]), 1)
        self.api("POST", self.path + "/seats", remote, 403)
        self.seat(a, 403, action="rebind", **remote)
        self.api("POST", self.path + "/seats", full, 403, headers={"X-Forwarded-For": "127.0.0.1"})
        with running(self.server.tunnel_listener(0, "example.test", Mock())) as tunnel:
            for method, path, data in (("POST", self.path + "/archive", {}), ("DELETE", self.path, None)):
                self.assertEqual(request(tunnel.server_port, method, BASE + path, data,
                                         headers={"Host": "example.test"})[0], 403)
        self.send()
        self.assertEqual(len(self.mcp(a, "peers")["peers"]), 1)
        self.hub.toggle_demo(True)
        for method, path, body in (("GET", "", None), ("POST", "", {}), ("DELETE", self.path, None)):
            self.api(method, path, body, 403)
        self.api("POST", "/mcp/peers", {}, 409)
        self.hub.toggle_demo(False)
        self.assertEqual(self.state()["room"]["status"], "paused")
        self.assertEqual(self.state()["seats"][0]["status"], "idle")
        self.finish(self.calls[-1], "late")
        self.assertNotIn("late", [m["body"] for m in self.messages()])


if __name__ == "__main__":
    unittest.main()
