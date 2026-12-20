"""B5-05: real loopback Hub, ledger and node routes, with isolated agent receipts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from hashlib import sha256
from itertools import count
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, TurnRequest, normalize_turn_request, utc_now
from hyperade_adapter_claude_code import ClaudeCodeAdapter
from hyperade_git_ops import create_worktree, delete_worktree, list_worktrees
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.remote import RemoteNode, reply
from hyperade_hub_gateway.room_runner import worktree_task_id
from hyperade_hub_gateway.server import GatewayServer
from hyperade_node_agent import NodeApp
from hyperade_state_store import StateStore, events, inbox, made, rooms, search, tasks
from test_hub_gateway import TOKEN, request, running

BASE = "/api/rooms"
LOCAL = dict(node_id="local", adapter_id="codex", workspace_id="source")
READER = dict(LOCAL, permission_tier="read_only")
SECOND = dict(READER, workspace_id="second")
THIRD = dict(READER, workspace_id="third")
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
        self.catalog = {name: str(self.root / name) for name in ("source", "second", "third")}
        self.calls = []
        self.launches = {}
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

    def node_request(self, *args, room_mcp=None, allow_full_access=False):
        self.assertFalse(self.hub.lock._is_owned())
        self.assertTrue(self.hub.store._lock.acquire(timeout=2), "Node request under SQLite transaction")
        self.hub.store._lock.release()
        if room_mcp is not None:
            self.assertNotIn(b"room_mcp", args[3])
            self.assertNotIn(b"rmtok-", args[3])
            return NodeApp.request(self, *args, room_mcp=room_mcp, allow_full_access=allow_full_access)
        return NodeApp.request(self.app, *args)

    def start_turn(self, adapter, payload, *, room_mcp, allow_full_access=False):
        self.assertEqual(allow_full_access, payload.get("execution_policy") == "full_access")
        req = normalize_turn_request(payload, room_mcp=room_mcp)
        self.launches[req.request_id] = req.room_mcp
        return self.app.start_turn(adapter, payload)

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

    def test_read_only_seat_policy_dispatch_and_audit(self):
        self.app.health.return_value["adapters"]["codex"]["policy_support"] = {"read_only": "enforced"}
        seat, = self.room(READER)
        self.assertEqual((seat["execution_policy"], seat["policy_enforcement"]), ("read_only", "enforced"))
        self.send()
        call = self.call_for(seat)
        self.assertEqual(call[0]["execution_policy"], "read_only")
        self.finish(call)
        updated = self.seat(seat, permission_tier="plan")
        self.assertEqual((updated["execution_policy"], updated["policy_enforcement"]), ("read_only", "enforced"))

    def test_auto_edit_never_runs_as_default_outside_git(self):
        self.repo.mkdir()
        self.app.health.return_value["adapters"]["codex"]["policy_support"] = {"workspace_auto": "enforced"}
        self.room(dict(LOCAL, permission_tier="auto_edit"))
        self.assertEqual(self.send(status=400)["error"], "worktree_required_for_auto")
        self.assertFalse(self.calls)
        self.assertIsNone(self.state()["seats"][0]["thread_id"])

    def test_remote_non_git_auto_edit_rejected_before_turn(self):
        node = self.hub.remote["peer"] = Mock()
        self.addCleanup(self.hub.remote.pop, "peer")
        self.room(dict(LOCAL, node_id="peer", permission_tier="auto_edit"))
        node.request.return_value = reply({"error": "not_git_repository"}, 400)
        self.assertEqual(self.send(status=400)["error"], "worktree_required_for_auto")
        node.request.assert_called_once()
        self.assertTrue(node.request.call_args.args[1].endswith("/worktrees"))

    def test_explicitly_unsupported_room_policy_is_never_downgraded(self):
        meta = self.app.health.return_value["adapters"]["codex"]
        meta["policy_support"] = {"full_access": "unsupported"}
        data = dict(title="Denied", mode="divide", seats=[dict(LOCAL, permission_tier="full_access")])
        self.assertEqual(self.api("POST", data=data, status=400)["error"], "unsupported_policy")
        seat, = self.room(READER)
        self.seat(seat, 400, permission_tier="full_access")
        meta["policy_support"]["read_only"] = "unsupported"
        self.assertEqual(self.send(status=400)["error"], "unsupported_policy")
        self.assertFalse(self.calls)
        self.assertEqual(self.state()["seats"][0]["status"], "idle")

    def test_dispatch_refreshes_upgraded_seat_policy(self):
        seat, = self.room(READER)
        with self.hub.store.transaction() as db:
            db.execute("UPDATE room_seats SET execution_policy='default', policy_enforcement='prompt_only' WHERE id=?",
                       (seat["id"],))
        self.app.health.return_value["adapters"]["codex"]["policy_support"] = {"read_only": "enforced"}
        self.send()
        updated, = self.state()["seats"]
        self.assertEqual((updated["execution_policy"], updated["policy_enforcement"]), ("read_only", "enforced"))
        self.assertEqual(self.calls[0][0]["execution_policy"], updated["execution_policy"])

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_unsupported_reader_change_preserves_checkout_and_thread(self):
        repository(self.repo)
        self.room(LOCAL)
        self.send()
        self.finish(self.calls[-1])
        before, = self.state()["seats"]
        path = Path(self.catalog[before["worktree_workspace_id"]])
        fields = ("thread_id", "worktree_task_id", "worktree_branch")
        self.assertTrue(all(before[k] for k in fields))
        adapters = self.app.health.return_value["adapters"]
        for change in ({}, {"action": "rebind", "adapter_id": "agy-acp"}):
            aid = change.get("adapter_id", before["adapter_id"])
            for policy in ("default", "read_only"):
                meta = {"policy_support": {policy: "unsupported"}}
                with self.subTest(change=change, policy=policy), patch.dict(adapters, {aid: meta}):
                    error = self.api("POST", self.seat_path(before), dict(change, permission_tier="read_only"), 400)
                    self.assertEqual(error["error"], "unsupported_policy")
                    self.assertTrue(path.is_dir())
                    after, = self.state()["seats"]
                    self.assertEqual([after[k] for k in fields], [before[k] for k in fields])

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_direct_read_only_workspace_blocks_prune_and_delete(self):
        repository(self.repo)
        tree = self.worktrees("codex", "source", "create", task_id="selected")
        seat, = self.room(dict(READER, workspace_id=tree["workspace_id"]))
        self.assertIsNone(seat["worktree_task_id"])
        route = "/api/nodes/local/agents/codex/worktrees"
        nested = Path(tree["path"]) / "empty"
        nested.mkdir()
        self.catalog["child"] = str(nested)
        self.assertFalse(git(Path(tree["path"]), "status", "--porcelain"))
        for wid in (tree["workspace_id"], tree["path"] + "/", "child", str(nested)):
            if wid != seat["workspace_id"]:
                self.seat(seat, action="rebind", workspace_id=wid, permission_tier="read_only")
            self.assertEqual(self.api("POST", route + "/prune", {"workspace_id": "source"}, 409)["error"],
                             "worktree_in_use_by_room")
            self.assertEqual(self.api("DELETE", route + "/selected?workspace_id=source", status=409)["error"],
                             "worktree_in_use_by_room")
        self.worktrees("codex", "source", "create", task_id="unrelated")
        self.assertTrue(self.api("DELETE", route + "/unrelated?workspace_id=source")["ok"])
        self.assertTrue(Path(tree["path"]).is_dir())
        self.assertIn(tree["workspace_id"], self.catalog)

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_auto_edit_and_full_access_are_scoped_to_the_seat(self):
        repository(self.repo)
        self.app.data_dir = self.root
        self.app.health.return_value["adapters"]["codex"]["policy_support"] = {
            "workspace_auto": "enforced", "full_access": "enforced"}
        self.app.worktrees.side_effect = lambda aid, workspace_id, action, **kw: (
            list_worktrees(Path(self.catalog[workspace_id]), self.root) if action == "list"
            else self.worktrees(aid, workspace_id, action, **kw))
        seat, = self.room(dict(LOCAL, permission_tier="auto_edit"))
        self.send()
        first = self.call_for(seat)
        self.assertNotEqual(first[0]["workspace_id"], "source")
        self.assertEqual(first[0]["execution_policy"], "workspace_auto")
        self.finish(first)
        seat = self.seat(seat, permission_tier="full_access")
        self.assertEqual(seat["execution_policy"], "full_access")
        self.send()
        self.assertEqual(self.call_for(seat)[0]["execution_policy"], "full_access")

    def test_room_local_capability_lifetime_epoch_and_wire_isolation(self):
        a, b = self.room(READER, SECOND, mode="independent")
        self.send("user " + "rmtok-" + "a" * 64)
        first, second = self.call_for(a), self.call_for(b)
        paths = []
        for seat, (body, receipt) in ((a, first), (b, second)):
            launch = self.launches[body["request_id"]]
            self.assertEqual((launch.hub_host, launch.hub_port), ("127.0.0.1", self.port))
            self.assertEqual((launch.seat_epoch, launch.room_epoch), (seat["epoch"], 1))
            self.assertNotIn("rmtok-", repr((body, receipt, launch.mcp_args(), self.messages())))
            self.assertEqual(set(body), {"workspace_id", "prompt", "request_id"})
            path = Path(launch.token_file)
            paths.append(path)
            self.assertEqual(path.suffix, ".token")
            self.assertTrue(path.is_relative_to(self.hub.data))
            raw = read_private(path, max_bytes=128)
            self.assertRegex(raw, rb"^rmtok-[0-9a-f]{64}\n$")
            self.assertIn(raw.decode().strip(), self.hub.room_broker._tokens)
            self.assertNotIn(path.name, repr((body, receipt, launch)))
        self.assertNotEqual(*paths)
        with self.hub.store.transaction() as db:
            dump = "\n".join(db.iterdump())
            for marker in ("rmtok-", "room_mcp", *(p.name for p in paths)):
                self.assertNotIn(marker, dump)
        self.publish(first, seat_epoch=a["epoch"] + 1)
        self.assertTrue(paths[0].exists())
        self.finish(first)
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[1].exists())
        self.api("POST", self.path + "/pause", {})
        self.assertFalse(self.runner._files or self.hub.room_broker._tokens or paths[1].exists())

    def test_room_revoke_before_progress_and_retry_locked_file(self):
        self.room(READER)
        self.send()
        path = Path(next(iter(self.launches.values())).token_file)
        original = Path.unlink
        def deny(file, **options):
            if file == path:
                raise PermissionError()
            return original(file, **options)
        with patch.object(self.runner, "_submit") as submit, patch.object(Path, "unlink", deny), \
                self.assertLogs("hyperade_hub_gateway.room_runner", "WARNING") as logs:
            self.publish(self.calls[0], text="answer")
            submit.assert_called_once()
            self.assertFalse(self.hub.room_broker._tokens)
            self.assertTrue(path.exists())
        self.assertNotIn(path.name, repr(logs.output))
        self.runner.close()
        self.assertFalse(path.exists() or self.runner._files)

    def test_room_mcp_projects_private_paths_before_delivery_paging_and_commit(self):
        a, b = self.room(READER, SECOND)
        self.send(f"@{a['nickname']} @{b['nickname']} begin")
        path, peer = [Path(self.launches[self.call_for(s)[0]["request_id"]].token_file) for s in (a, b)]
        with self.hub.store.transaction() as db:
            task = rooms.create_task(db, self.rid, title="Work")
        self.mcp(a, "work", action="claim", task_id=task["id"])
        plain = "user https://example.org/user?next=/answer/ src/report.token"
        secrets = [str(path), peer.as_posix().swapcase(), path.name, str(peer)[:-8],
                   str(path.parent), ".hyperade-private/room/" + "b" * 32 + ".token"]
        body = " ".join([*secrets, plain])
        expected = "[redacted] " * len(secrets) + plain
        sent = self.mcp(a, "send", to_seat_id=b["id"], message=body)
        self.assertEqual(sent["delivered_text"], expected)
        self.assertEqual(sent["head_line"], expected[:200])
        page = self.mcp(b, "read", msg_id=sent["msg_id"], offset=3)
        self.assertEqual((page["total_chars"], page["text"]), (len(expected), expected[3:]))
        update = self.mcp(a, "work", action="update", task_id=task["id"], summary=body)
        self.assertEqual(update["task"]["result_summary"], expected)
        with self.hub.store.transaction() as db:
            self.assertEqual(rooms.get_message(db, self.rid, sent["msg_id"])["body"], expected)
            self.assertEqual(rooms.get_task(db, self.rid, task["id"])["result_summary"], expected)
            dump = "\n".join(db.iterdump()).casefold()
            for value in (path.name, peer.name, ".hyperade-private"):
                self.assertNotIn(value.casefold(), dump)

    def test_room_epoch_headers_and_demo_stop_the_original_turn(self):
        self.room(READER)
        self.send()
        launch, = self.launches.values()
        path = Path(launch.token_file)
        headers = {HEADER: read_private(path, max_bytes=128).decode().strip(),
                   "X-HyperADE-Seat-Epoch": str(launch.seat_epoch),
                   "X-HyperADE-Room-Epoch": str(launch.room_epoch)}
        self.api("POST", "/mcp/peers", {}, headers=headers, auth=False)
        for key in ("X-HyperADE-Seat-Epoch", "X-HyperADE-Room-Epoch"):
            self.api("POST", "/mcp/peers", {}, 409, headers=headers | {key: "42"}, auth=False)
        self.hub.toggle_demo(True)
        self.assertFalse(path.exists() or self.hub.room_broker._tokens)
        self.app.steer_or_stop.assert_called_once_with("codex", self.calls[0][1]["thread_id"], "stop", "",
                                                       expected_turn_seq=self.calls[0][1]["turn_seq"])

    def test_room_no_listener_or_dispatch_error_fails_closed(self):
        self.room(READER)
        with patch.object(self.hub, "_primary", None):
            with self.assertRaises(AdapterError) as err:
                self.runner.message(self.rid, "user")
            self.assertEqual(err.exception.code, "room_mcp_unavailable")
        self.assertFalse(self.hub.room_broker._tokens or self.calls)
        self.app.start_turn.side_effect = AdapterError(400, "invalid_request", "Error")
        self.send(status=400)
        self.assertFalse(self.hub.room_broker._tokens or self.runner._files)
        self.assertFalse(Path(next(iter(self.launches.values())).token_file).exists())

    def test_shutdown_wins_between_route_and_send(self):
        self.room(READER)
        self.send()
        turn, = self.runner._running.values()
        send = self.runner._send_stop
        routed, release = Event(), Event()

        def delayed(*args):
            routed.set()
            self.assertTrue(release.wait(3))
            send(*args)

        with patch.object(self.runner, "_send_stop", delayed), ThreadPoolExecutor(1) as pool:
            worker = pool.submit(self.runner._stop, [turn])
            try:
                self.assertTrue(routed.wait(2))
                self.runner.close()
            finally:
                release.set()
            worker.result(3)
        self.app.steer_or_stop.assert_not_called()
        self.assertFalse(self.runner._files)

    def test_shutdown_serializes_with_actual_stop_and_busy_retry(self):
        self.room(READER)
        self.send()
        turn, = self.runner._running.values()
        stopping, release, sealing = Event(), Event(), Event()
        def stop(*args, **kwargs):
            if self.app.steer_or_stop.call_count == 1:
                raise AdapterError(409, "thread_busy", "busy")
            stopping.set()
            self.assertTrue(release.wait(4))
            return {"ok": True}
        def seal():
            sealing.set()
            self.runner.seal()
        self.app.steer_or_stop.side_effect = stop
        with self.assertLogs("hyperade_hub_gateway.room_runner", "WARNING"):
            self.runner._stop([turn])
        with ThreadPoolExecutor(1) as pool:
            try:
                self.assertTrue(stopping.wait(3))
                sealed = pool.submit(seal)
                self.assertTrue(sealing.wait(2))
                self.assertFalse(self.runner._sealed.wait(0.1))
            finally:
                release.set()
            sealed.result(3)
        self.runner._stop([turn])
        self.assertEqual(self.app.steer_or_stop.call_count, 2)
        for call in self.app.steer_or_stop.call_args_list:
            self.assertEqual(call.kwargs["expected_turn_seq"], turn.receipt["turn_seq"])

    def test_gateway_close_is_bounded_while_remote_stop_is_in_flight(self):
        self.room(READER)
        self.send()
        turn, = self.runner._running.values()
        token = turn.token_file
        entered, release = Event(), Event()
        remote = Mock(spec=RemoteNode)

        def blocked(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return reply({"ok": True})

        remote.request.side_effect = blocked
        with ThreadPoolExecutor(2) as pool:
            stop = pool.submit(self.runner._send_stop, turn, remote, "/stop")
            try:
                self.assertTrue(entered.wait(2))
                close = pool.submit(self.hub.close, timeout=0.1)
                close.result(timeout=1)
                self.assertTrue(self.hub.closed.is_set())
                self.assertFalse(token.exists() or self.hub.room_broker._tokens)
                self.runner._send_stop(turn, remote, "/stop")
                remote.request.assert_called_once()
                self.assertFalse(stop.done())
            finally:
                release.set()
            stop.result(timeout=2)
        self.assertTrue(self.runner._sealed.is_set())

    def test_gateway_close_does_not_wait_for_claude_stop_owner(self):
        cli = self.root / "fixture.exe"
        cli.touch()
        cli.chmod(0o700)
        adapter = ClaudeCodeAdapter(cli_path=str(cli), projects_dir=self.root / "projects", default_cwd=self.root)
        app = NodeApp(data_dir=self.root / "node", adapters={adapter.id: adapter}, auto_probe=False,
                      embedded=True, drop_enabled=False)
        self.addCleanup(app.close)
        self.hub.local = EmbeddedNode(app)
        entered, release = Event(), Event()

        def terminate(*args):
            entered.set()
            return release.wait(5)

        with patch("hyperade_adapter_claude_code.launch_turn"), patch.object(adapter, "_read"), \
                patch("hyperade_adapter_claude_code.terminate_process", side_effect=terminate) as kill, \
                ThreadPoolExecutor(2) as pool:
            tid = adapter.start_turn(TurnRequest("go"))["thread_id"]
            run = adapter._active[tid]
            stop = pool.submit(adapter.steer_or_stop, tid, "stop")
            try:
                self.assertTrue(entered.wait(2))
                pool.submit(self.hub.close, timeout=0.1).result(timeout=0.8)
                self.assertTrue(app._closed.is_set() and adapter._closed)
                self.assertFalse(run.done.is_set() or stop.done())
            finally:
                release.set()
            self.assertTrue(stop.result(timeout=2)["ok"])
            kill.assert_called_once()
            self.assertTrue(run.done.is_set())
            self.assertFalse(adapter._active)
            self.assertTrue(adapter._hub._closed.is_set())

    def test_gateway_close_revokes_scope_during_blocked_private_write(self):
        self.room(READER)
        entered, release = Event(), Event()
        paths = []

        def delayed(path, data):
            paths.append(path)
            entered.set()
            self.assertTrue(release.wait(5))
            write_private(path, data)

        with patch("hyperade_hub_gateway.room_runner.write_private", side_effect=delayed), ThreadPoolExecutor(2) as pool:
            start = pool.submit(self.runner.message, self.rid, "go")
            try:
                self.assertTrue(entered.wait(2))
                pool.submit(self.hub.close, timeout=0.1).result(timeout=0.8)
                self.assertFalse(self.hub.room_broker._tokens)
                self.assertFalse(start.done())
            finally:
                release.set()
            with self.assertRaises(AdapterError) as caught:
                start.result(timeout=2)
            self.assertEqual(caught.exception.code, "hub_closing")
        self.assertFalse(self.calls or self.runner._files or paths[0].exists())

    def test_gateway_close_seals_during_sqlite_scope_validation(self):
        from hyperade_hub_gateway import room_broker

        self.room(READER)
        entered, release = Event(), Event()
        broker, live = self.hub.room_broker, room_broker._live
        held = []

        def blocked(db, *args):
            held.append(broker._cv._is_owned())
            entered.set()
            self.assertTrue(release.wait(5))
            return live(db, *args)

        with patch.object(room_broker, "_live", blocked), ThreadPoolExecutor(2) as pool:
            start = pool.submit(self.runner.message, self.rid, "go")
            try:
                self.assertTrue(entered.wait(2))
                pool.submit(self.hub.close, timeout=0.1).result(timeout=0.8)
                self.assertFalse(start.done() or broker._tokens or self.hub._instance_lock.closed)
                self.assertTrue(broker._closed)
                self.assertEqual(held, [False])
            finally:
                release.set()
            with self.assertRaises(AdapterError) as error:
                start.result(timeout=2)
            self.assertEqual(error.exception.code, "hub_closing")
        self.assertTrue(self.hub._instance_lock.closed)
        self.assertFalse(self.calls or self.runner._files or broker._tokens)

    def test_gateway_close_seals_before_waiting_for_file_registry(self):
        self.room(READER)
        self.send()
        turn, = self.runner._running.values()
        path = turn.token_file
        with ThreadPoolExecutor(1) as pool:
            with self.runner._file_lock:
                pool.submit(self.hub.close, timeout=0.1).result(timeout=0.8)
                self.assertFalse(self.hub.room_broker._tokens)
                self.assertTrue(self.runner._sealing.is_set())
        self.runner._file_cleanup.join(timeout=2)
        self.assertFalse(path.exists() or self.runner._files or self.runner._running)

    def test_busy_stop_retries_have_a_finite_budget(self):
        self.room(READER)
        self.send()
        turn, = self.runner._running.values()
        with patch.object(self.runner, "_stop", return_value=False) as busy, ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.runner._retry_stop, turn)
            try:
                future.result(timeout=3)
            finally:
                self.runner.seal()
        self.assertGreater(busy.call_count, 0)
        self.assertLessEqual(busy.call_count, 20)

    def test_forged_launch_rejected_before_node_forward(self):
        path = "/api/nodes/local/agents/codex/turns"
        for query, body, headers in (
                ("", {"prompt": "user", "room_mcp": None}, {}),
                ("?X-HyperADE-Room-MCP=", {"prompt": "user"}, {}),
                ("", {"prompt": "user"}, {"X-HyperADE-Room-MCP": "bad"})):
            result = self.api("POST", path + query, body, 400, headers=headers)
            self.assertEqual(result["error"], "invalid_request")
        self.app.request.assert_not_called()

    def test_slug_boundaries(self):
        self.assertEqual(worktree_task_id("R_O_OM.1", "..J&J...", 10), "rm-room1-j-j-e10")
        self.assertEqual(worktree_task_id("!", "🎒", 1), "rm-room-seat-e1")
        for epoch in (1, 2**63 - 1, 10**24, 10**90):
            task = worktree_task_id("aB_" * 250, "✦A_" * 150, epoch)
            self.assertRegex(task, r"^[a-z0-9][a-z0-9_-]{0,47}$")
            if epoch < 10**25:
                self.assertTrue(task.endswith(f"-e{epoch}"))
        self.assertNotEqual(worktree_task_id("room", "abc", 11), worktree_task_id("room", "abc", 12))
        for epoch in (2**63 - 1, 10**90):
            retry = worktree_task_id("room" * 20, "x" * 32, epoch, seat_id="seat-id", attempt=1)
            self.assertRegex(retry, r"^[a-z0-9][a-z0-9_-]{0,47}$")
            self.assertRegex(retry, r"-[0-9a-f]{6}$")

    def test_room_callbacks_outside_locks_and_epoch_scoped_cancellation(self):
        results = []

        def finished(*args):
            unlocked = self.hub.store._lock.acquire(timeout=1)
            if unlocked:
                self.hub.store._lock.release()
            results.append((args, unlocked, self.hub.lock._is_owned()))

        self.runner.on_run_finished = finished
        self.room(READER, SECOND, mode="independent")
        receipt = self.runner.dispatch(self.rid, "@nobody", "blind", mentions=frozenset())
        self.assertEqual(receipt, {"async": True, "room_id": self.rid, "root_id": "run-blind",
                                   "room_epoch": 1, "worktree_task_ids": []})
        self.assertEqual(len(self.calls), 2)
        for call in self.calls[:]:
            self.finish(call)
        self.assertFalse(results)
        self.finish(self.calls[-1])
        self.finish(self.calls[-1])
        self.runner.dispatch(self.rid, "@atlas", "timed", mentions={"BEACON"})
        self.assertEqual(self.calls[-1][0]["workspace_id"], "second")
        self.runner.cancel_run(self.rid, "blind", 1)
        self.assertEqual(self.state()["room"]["status"], "active")
        self.runner.cancel_run(self.rid, "timed", 1)
        self.app.steer_or_stop.assert_called_once()
        self.api("POST", self.path + "/resume", {})
        self.runner.dispatch(self.rid, "@atlas", "next")
        self.runner.cancel_run(self.rid, "timed", 1)
        self.app.steer_or_stop.assert_called_once()
        self.finish(self.calls[-1], "private", kind="turn.failed")
        self.runner.dispatch(self.rid, "@atlas", "demo")
        self.hub.toggle_demo(True)
        self.assertEqual(results, [((rid, status, None), True, False) for rid, status in
                                   (("blind", "ok"), ("timed", "failed"), ("next", "failed"), ("demo", "failed"))])

    def test_room_transactions_never_expire_ephemeral_nodes(self):
        self.room(dict(READER, node_id="peer"))
        with patch.object(self.hub.ephemeral, "get", side_effect=AssertionError("expiry in preview")):
            with self.assertRaises(AdapterError) as missing:
                self.runner.dispatch(self.rid, "Check", "missing")
            self.assertEqual(missing.exception.code, "node_unavailable")
        peer = self.hub.remote["peer"] = Mock(allowlist=None, snapshot_instance_id="pin")
        peer.request.side_effect = [reply([dict(id="source", path="/work")]),
                                    reply(dict(thread_id="t", turn_id="turn", node_instance_id="pin"))]
        self.send()
        self.hub.remote.pop("peer")
        turn, = self.runner._running.values()
        with patch.object(self.hub.ephemeral, "get", side_effect=AssertionError("expiry in live check")):
            with self.hub.lock, self.hub.store.transaction() as db, self.assertRaises(rooms.StaleEpoch):
                self.runner._live(db, turn)
            with self.assertRaises(rooms.StaleEpoch):
                self.hub.request_room_tool_decision(*turn.key, "ExitPlanMode", turn=turn,
                                                    request_id="plan", **turn.guards)

    def test_same_room_roots_settle_and_timeout_without_interrupting_peers(self):
        for mode in ("divide", "independent"):
            with self.subTest(mode=mode):
                a, b, c = self.room(READER, SECOND, THIRD, mode=mode)
                done = self.runner.on_run_finished = Mock()
                self.runner.dispatch(self.rid, "@atlas", "first")
                self.runner.dispatch(self.rid, "@beacon", "peer")
                self.send("@" + c["nickname"])
                first, peer, human = self.calls[-3:]
                self.finish(first)
                done.assert_called_once_with("first", "ok", None)
                self.runner.cancel_run(self.rid, "first", 1)
                self.runner.dispatch(self.rid, "@atlas", "timeout")
                timeout = self.calls[-1]
                for call, title in ((peer, "Keep"), (timeout, "Cancel")):
                    self.publish(call, "turn.approval_required", request_id=title, title=title)
                self.assertEqual(len(self.hub.list_inbox({})["items"]), 2)
                with patch.object(self.hub, "_publish_room_event", side_effect=sqlite3.OperationalError()):
                    self.runner.cancel_run(self.rid, "timeout", 1)
                self.app.steer_or_stop.assert_called_once_with("codex", timeout[1]["thread_id"], "stop", "",
                                                              expected_turn_seq=timeout[1]["turn_seq"])
                self.app.steer_or_stop.reset_mock()
                self.assertEqual([item["title"] for item in self.hub.list_inbox({})["items"]], ["Keep"])
                view = self.state()
                self.assertEqual((view["room"]["status"], view["room"]["epoch"]), ("active", 1))
                self.assertEqual([s["status"] for s in view["seats"]], ["idle", "busy", "busy"])
                self.assertEqual(self.call_for(b), peer)
                self.app.answer_approval.return_value = {"ok": True}
                item, = self.hub.list_inbox({})["items"]
                self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"})
                self.finish(peer)
                self.assertEqual([c.args for c in done.call_args_list],
                                 [("first", "ok", None), ("timeout", "failed", None), ("peer", "ok", None)])
                self.finish(human)
                self.assertEqual(self.state()["room"]["phase"], "idle")

    def test_shared_work_does_not_inherit_an_arbitrary_concurrent_root(self):
        a, b, c = self.room(READER, SECOND, THIRD)
        done = self.runner.on_run_finished = Mock()
        self.runner.dispatch(self.rid, "@atlas", "a")
        self.runner.dispatch(self.rid, "@beacon", "b")
        self.api("POST", self.path + "/tasks", {"title": "Shared work"}, 201)
        self.drain()
        work = self.call_for(c)
        self.finish(self.call_for(a))
        done.assert_called_once_with("a", "ok", None)
        self.assertEqual(self.send("@atlas", 409)["error"], "room_busy")
        self.runner.cancel_run(self.rid, "b", 1)
        self.assertEqual(self.call_for(c), work)
        self.assertEqual(self.state()["seats"][2]["status"], "busy")
        self.assertEqual([call.args for call in done.call_args_list], [("a", "ok", None), ("b", "failed", None)])

    def test_synthesis_finishing_during_peer_retirement_settles_once(self):
        a, b = self.room(READER, SECOND, mode="independent")
        done = self.runner.on_run_finished = Mock()
        first = self.runner.dispatch(self.rid, "Compare", "blind")
        release = Event()
        for call in self.calls[:]:
            self.finish(call)
        synthesis = self.call_for(a)
        self.assertEqual(self.state()["room"]["phase"], "synthesizing")

        def retire(_):
            self.finish(synthesis)
            self.assertEqual(self.state()["room"]["phase"], "idle")
            self.assertIn(self.rid, self.runner._pending_advance)
            self.runner._callbacks.submit(release.wait, 8)  # Hold any queued recovery behind the next dispatch.
            return []

        try:
            with patch.object(self.runner, "_preflight", side_effect=retire):
                self.api("DELETE", self.seat_path(b))
            done.assert_called_once_with("blind", "ok", None)
            self.assertFalse(self.runner._runs)
            second = self.runner.dispatch(self.rid, "Compare again", "next")
            self.assertEqual(first["room_epoch"], second["room_epoch"])
            self.assertEqual(self.state()["room"]["phase"], "blind_collect")
        finally:
            release.set()
        self.drain()
        done.assert_called_once_with("blind", "ok", None)
        self.finish(self.calls[-1])
        self.finish(self.calls[-1])
        self.assertEqual([c.args for c in done.call_args_list], [("blind", "ok", None), ("next", "ok", None)])
        self.assertFalse(self.runner._runs)

    def test_pause_before_receipt_keeps_isolation_through_demo_unless_refused(self):
        for rejected in (False, True):
            with self.subTest(rejected=rejected):
                self.room(READER, mode="independent")
                entered, release = Event(), Event()
                canary = "HiddenBeforePause" + str(int(rejected))

                def delayed(*args):
                    self.start(*args)
                    self.publish(self.calls[-1], "turn.delta", delta=canary + " ")
                    entered.set()
                    self.assertTrue(release.wait(5))
                    if rejected:
                        raise AdapterError(409, "thread_busy", "Rejected")
                    raise TimeoutError

                self.app.start_turn.side_effect = delayed
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(self.runner.dispatch, self.rid, "Question", "blind")
                    try:
                        self.assertTrue(entered.wait(3))
                        self.api("POST", self.path + "/pause", {})
                        with self.hub.store.transaction() as db:
                            self.assertTrue(search.query(db, canary))
                        self.assertFalse(self.api("GET", "/api/search?q=" + canary)["results"])
                    finally:
                        release.set()
                    with self.assertRaises(AdapterError if rejected else TimeoutError):
                        future.result(timeout=5)
                if not rejected:
                    self.hub.toggle_demo(True)
                    self.hub.toggle_demo(False)
                    self.publish(self.calls[-1], "turn.delta", delta=" " + canary)
                    with self.hub.store.transaction() as db:
                        self.assertTrue(search.query(db, canary))
                    self.assertFalse(self.api("GET", "/api/search?q=" + canary)["results"])
                    self.api("POST", self.path + "/resume", {})
                self.assertTrue(self.api("GET", "/api/search?q=" + canary)["results"])

    def test_unconfirmed_blind_turn_blocks_late_prompts_but_not_other_threads(self):
        self.room(READER, mode="independent")
        old = ({}, dict(thread_id="existing", turn_id="other"))
        prompt = dict(request_id="p", title="Check plan")
        base = "/api/nodes/local/agents/codex"
        prior = base + "/threads/previously-read"
        self.api("GET", prior)
        self.app.get_thread.side_effect = lambda aid, tid: dict(
            id=tid, messages=[], running=True, pending_approvals=[] if tid == "existing" else [prompt])
        self.publish(old, "turn.started")
        self.app.start_turn.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.runner.dispatch(self.rid, "Question", "blind")
        self.assertEqual(self.state()["room"]["status"], "paused")
        self.hub.toggle_demo(True)
        self.hub.toggle_demo(False)
        late = ({}, dict(thread_id="late", turn_id="lost"))
        self.publish(late, "turn.delta", delta="LateAfterDemo")
        with self.hub.store.transaction() as db:
            self.assertTrue(search.query(db, "LateAfterDemo"))
        self.assertFalse(self.api("GET", "/api/search?q=LateAfterDemo")["results"])
        self.publish(late, "turn.approval_required", **prompt)
        for tid in ("late", "detail-only"):
            path = base + "/threads/" + tid
            self.api("GET", path)
            response = self.api("POST", path + "/approve", dict(request_id="p", decision="accept"), 409)
            self.assertEqual(response["error"], "unconfirmed_receipt")
        self.assertFalse(self.hub.list_inbox({"status": "all"})["items"])
        self.app.answer_approval.assert_not_called()
        self.api("GET", prior)
        self.app.answer_approval.return_value = {"ok": True}
        self.api("POST", prior + "/approve", dict(request_id="p", decision="accept"))
        self.app.answer_approval.assert_called_once()
        self.app.start_turn.side_effect = self.start
        self.api("POST", base + "/turns", dict(workspace_id="second", prompt="Other"))
        self.publish(self.calls[-1], "turn.approval_required", **prompt)
        self.publish(old, "turn.approval_required", **prompt)
        self.assertCountEqual([(item["source"], item["thread_id"]) for item in self.hub.list_inbox({})["items"]],
                              [("adapter", "existing"), ("adapter", self.calls[-1][1]["thread_id"])])

    def test_list_only_thread_is_not_a_candidate_for_unconfirmed_new_room_turn(self):
        self.room(READER, mode="independent")
        base = "/api/nodes/local/agents/codex/threads"
        self.app.list_threads.return_value = {"threads": [{"id": "listed", "title": "Existing"}]}
        self.api("GET", base)
        with self.hub.store.transaction() as db:
            metadata, read = db.execute("""SELECT metadata_version, read_version FROM search_threads
                                           WHERE thread_id='listed'""").fetchone()
            self.assertGreaterEqual(metadata, 0)
            self.assertEqual(read, -1)
        self.app.start_turn.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.runner.dispatch(self.rid, "Question", "blind")
        self.api("GET", base)  # A newer list version must not erase the pre-dispatch identity.
        self.app.get_thread.side_effect = lambda aid, tid: dict(
            id=tid, messages=[], running=True, pending_approvals=[dict(request_id="p", title="Confirm")])
        self.api("GET", base + "/listed")
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["source"], item["thread_id"]), ("adapter", "listed"))
        self.app.answer_approval.return_value = {"ok": True}
        self.api("POST", base + "/listed/approve", dict(request_id="p", decision="accept"))
        self.app.answer_approval.assert_called_once_with("codex", "listed", "p", "accept")

    def test_unconfirmed_resume_of_known_thread_blocks_only_that_thread_until_retirement(self):
        seat, = self.room(READER)
        base = "/api/nodes/local/agents/codex/threads/"
        with self.hub.store.transaction() as db:
            rooms.seat_touch_activity(db, self.rid, seat["id"], thread_id="old")
        self.app.start_turn.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.runner.dispatch(self.rid, "@atlas", "resume")
        self.app.get_thread.side_effect = lambda aid, tid: dict(
            id=tid, messages=[], pending_approvals=[dict(request_id="plan", title="Check plan")])
        for thread in ("old", "elsewhere"):
            self.api("GET", base + thread)
        result = self.api("POST", base + "old/approve", dict(request_id="plan", decision="accept"), 409)
        self.assertEqual(result["error"], "unconfirmed_receipt")
        self.assertEqual([i["thread_id"] for i in self.hub.list_inbox({})["items"]], ["elsewhere"])
        self.api("DELETE", self.seat_path(seat))
        self.assertFalse(self.runner._isolated)

    def test_blind_uncertain_delivery_keeps_late_sse_isolated_until_owner_resume(self):
        for status in (408, 500, 504, None, "unconfirmed_receipt", 409):
            with self.subTest(status=status):
                (seat,) = self.room(READER, mode="independent")
                done = self.runner.on_run_finished = Mock()

                def lost(*args):
                    self.start(*args)
                    if status is None:
                        raise TimeoutError
                    if status == 409:
                        raise AdapterError(status, "unconfirmed_receipt", "No confirmation")
                    if isinstance(status, int):
                        raise AdapterError(status, "node_error", "Lost receipt")
                    return {"status": status}

                self.app.start_turn.side_effect = lost
                with self.assertRaises((AdapterError, TimeoutError)):
                    self.runner.dispatch(self.rid, "Blind", "lost")
                done.assert_called_once_with("lost", "failed", None)
                self.assertIn((self.rid, seat["id"]), self.runner._running)
                self.assertIn(("local", "codex", "source"), self.runner._blind[self.rid].pending)
                self.assertEqual(self.state()["room"]["status"], "paused")
                canary = "LateBlind" + str(len(self.calls))
                self.publish(self.calls[-1], "turn.delta", delta=canary)
                with self.hub.store.transaction() as db:
                    self.assertTrue(search.query(db, canary))
                self.assertFalse(self.api("GET", "/api/search?q=" + canary)["results"])
                self.api("POST", self.path + "/resume", {})
                self.assertTrue(self.api("GET", "/api/search?q=" + canary)["results"])

    def test_blind_explicit_refusal_is_not_ambiguous_delivery(self):
        for result in ({"accepted": False}, {"status": "cancelled"}, AdapterError(403, "denied", "Rejected")):
            with self.subTest(result=result):
                self.room(READER, mode="independent")
                self.app.start_turn.side_effect = [result]
                done = self.runner.on_run_finished = Mock()
                with self.assertRaises(AdapterError):
                    self.runner.dispatch(self.rid, "Blind", "refused")
                self.drain()
                self.assertNotIn(self.rid, self.runner._blind)
                self.assertEqual(self.state()["room"]["status"], "active")
                done.assert_called_once_with("refused", "failed", None)

    def test_reconnect_reconciliation_without_terminal_frame_fails_closed(self):
        for status in ("completed", "failed"):
            with self.subTest(status=status):
                peer = "peer-" + status
                self.addCleanup(self.hub.remote.pop, peer, None)
                self.hub._mesh_generations[peer] = "registration"
                node = self.hub.remote[peer] = Mock(snapshot_instance_id="same", allowlist=None)
                node.request.side_effect = [reply([dict(id="source", path="/work")]),
                                            reply(dict(thread_id="t", turn_id="turn", turn_seq=3,
                                                       node_instance_id="same"))]
                self.room(dict(READER, node_id=peer))
                done = self.runner.on_run_finished = Mock()
                self.runner.dispatch(self.rid, "Do work", status)
                fresh = self.hub.remote[peer] = Mock(snapshot_instance_id="same", allowlist=None)
                self.hub._mesh_changed()
                self.drain()
                self.assertEqual(self.state()["seats"][0]["status"], "busy")
                detail = dict(id="t", messages=[], turn_id="turn", turn_seq=3, node_instance_id="same")
                fresh.request.side_effect = [reply(dict(detail, pending_approvals=[dict(request_id="ask",
                                                                                       title="Check")])),
                                             reply(dict(detail, status=status, running=False))]
                self.api("GET", f"/api/nodes/{peer}/agents/codex/threads/t")
                self.assertEqual(self.hub.list_inbox({})["items"][0]["source"], "room")
                with self.hub.store.transaction() as db:
                    task, = tasks.pending(db, peer)
                notify = self.runner.reconciled

                def committed(request_id):
                    self.assertFalse(self.hub.lock._is_owned())
                    self.assertTrue(self.hub.store._lock.acquire(timeout=1))
                    self.hub.store._lock.release()
                    notify(request_id)

                with patch.object(self.runner, "reconciled", side_effect=committed):
                    self.assertTrue(self.hub._reconcile_task(task))
                self.drain()
                self.assertEqual(self.state()["room"]["status"], "paused")
                self.assertEqual(self.state()["seats"][0]["status"], "idle")
                self.assertFalse(self.hub.list_inbox({})["items"])
                self.assertFalse([m for m in self.messages() if m["kind"] == "answer"])
                done.assert_called_once_with(status, "failed", None)

    def test_remote_turn_error_redaction_distinguishes_session_loss_and_uncertain_delivery(self):
        node = self.hub.remote["peer"] = Mock(allowlist=None)
        self.addCleanup(self.hub.remote.pop, "peer")
        seat = dict(READER, node_id="peer")
        (bound,) = self.room(seat)

        def remote_error(status, error, message):
            raw = json.dumps(dict(error=error, message=message)).encode()
            response = Mock(status=status, length=len(raw))
            response.headers.get_content_type.return_value = "application/json"
            response.read.return_value = raw
            node._signed.return_value = nullcontext(response)
            result = RemoteNode.request(node, "POST", "/node/v1/agents/codex/turns", {}, b"{}")
            node.request.side_effect = [reply([dict(id="source", path="/work")]), result]
            return json.loads(result[2])

        missing_messages = ("Unknown ACP session", "thread not found", "  ThReAd NoT FoUnD  ")
        for message in (None, "", "Unknown route", "Claude Code workspace not found", *missing_messages):
            with self.hub.store.transaction() as db:
                rooms.seat_touch_activity(db, self.rid, bound["id"], thread_id="old")
            missing = message in missing_messages
            error = remote_error(404, "not_found", message)
            self.assertEqual(error, {"error": "not_found", **({"session_missing": True} if missing else {})})
            self.send(status=404)
            self.assertEqual(self.state()["seats"][0]["thread_id"], None if missing else "old")
        for code in ("session_unavailable", "owner_loopback_required", "worktree_required_for_auto",
                     "unsupported_policy", "request_policy_conflict"):
            self.assertEqual(remote_error(409, code, "private diagnostic"), {"error": code})
        for code in ("unconfirmed_receipt", "internal_unknown", "node_request_failed"):
            self.room(seat, mode="independent")
            public = "unconfirmed_receipt" if code == "unconfirmed_receipt" else "node_request_failed"
            self.assertEqual(remote_error(409, code, "private diagnostic"), {"error": public})
            self.send(status=409)
            self.assertEqual(self.state()["room"]["status"], "paused")
            self.assertTrue(self.runner._blind[self.rid].pending)
            self.api("POST", self.path + "/resume", {})

    def test_reconnected_client_must_match_authenticated_instance_generation_and_receipt(self):
        for i, change in enumerate(("same", "instance", "generation", "receipt", "revoke")):
            with self.subTest(change=change):
                peer = "ssh-" + str(i)
                client = Mock(snapshot_instance_id="pinned", allowlist=None)
                self.hub.remote[peer] = client
                self.addCleanup(self.hub.remote.pop, peer, None)
                self.hub._mesh_generations[peer] = "registered"
                client.request.side_effect = [reply([{"id": "source", "path": "/work"}]),
                                              reply(dict(thread_id="t", turn_id="turn", turn_seq=7,
                                                         node_instance_id="pinned"))]
                self.room(dict(READER, node_id=peer))
                done = self.runner.on_run_finished = Mock()
                self.runner.dispatch(self.rid, "Task", change)
                self.hub.remote.pop(peer)
                self.hub._mesh_changed()
                self.drain()
                self.assertEqual(self.state()["seats"][0]["status"], "busy")
                if change == "revoke":
                    with self.hub.lock:
                        self.hub.ssh_nodes._purge_revoked(peer, "registered")
                else:
                    if change == "receipt":
                        with self.hub.store.transaction() as db:
                            db.execute("UPDATE task_receipts SET request_id='other'")
                    if change == "generation":
                        self.hub._mesh_generations[peer] = "replacement"
                    fresh = Mock(peer={"id": peer, "registration_id": "registered"},
                                 snapshot_instance_id="different" if change == "instance" else "pinned")
                    self.hub.remote[peer] = fresh
                    if change == "same":
                        thread = dict(node_id=peer, adapter_id="codex", thread_id="native")
                        self.hub._publish(dict(thread, type="thread.updated",
                                               payload=dict(turn_id="turn", initial_thread_id="t")), demo=False)
                        self.hub._publish(dict(thread, type="turn.completed",
                                               payload=dict(turn_id="turn", text="after reconnect")), demo=False)
                    else:
                        self.hub._mesh_changed()
                    fresh.request.assert_not_called()
                self.drain()
                room = self.state()
                self.assertEqual(room["room"]["status"], "active" if change == "same" else "paused")
                self.assertNotEqual(room["seats"][0]["status"], "busy")
                done.assert_called_once_with(change, "ok" if change == "same" else "failed", None)

    def test_embedded_codex_thread_not_found_only_clears_the_session(self):
        self.room(READER)
        self.send()
        self.finish(self.calls[-1])
        for message in ("", "Unknown route", "Claude Code workspace not found", "thread not found"):
            self.app.start_turn.side_effect = AdapterError(404, "not_found", message)
            self.send(status=404)
            seat, = self.state()["seats"]
            self.assertEqual(seat["thread_id"], None if message == "thread not found" else "thread-1")
            self.assertEqual(seat["epoch"], 1)
        self.app.start_turn.side_effect = self.start
        self.send()
        payload, receipt = self.calls[-1]
        self.assertNotIn("thread_id", payload)
        self.assertEqual(receipt["thread_id"], "thread-2")
        self.assertEqual(self.state()["seats"][0]["thread_id"], receipt["thread_id"])
        self.finish(self.calls[-1])

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_checkout_http_only_projection_delete_guard_and_afresh_keep_dirty_tree(self):
        repository(self.repo)
        (seat,) = self.room(LOCAL)
        result = self.runner.dispatch(self.rid, "Start", "git")
        payload = self.calls[-1][0]
        self.assertIn("Task Handoff (verify patch_sha256) and Drop v2", payload["prompt"])
        self.assertNotRegex(payload["prompt"], r"\bB\d+-\d+\b")
        self.finish(self.calls[-1])
        bound, = self.state()["seats"]
        task = bound["worktree_task_id"]
        self.assertEqual(result["worktree_task_ids"], [task])
        wid = payload["workspace_id"]
        self.assertEqual(bound["worktree_workspace_id"], wid)
        with self.hub.store.transaction() as db:
            self.assertNotIn("worktree_workspace_id", rooms.get_seat(db, self.rid, seat["id"]))
        route = "/api/nodes/local/agents/codex/worktrees/" + task + "?workspace_id=source&force=1"
        self.assertEqual(self.api("DELETE", route, status=409), {"error": "worktree_in_use_by_room"})
        self.assertEqual(self.api("POST", "/api/nodes/local/agents/codex/worktrees/prune",
                                  {"workspace_id": "source"}, 409), {"error": "worktree_in_use_by_room"})
        self.catalog["ambiguous"] = self.catalog[wid]
        self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
        del self.catalog["ambiguous"]
        dirty = Path(self.catalog[wid]) / "file.txt"
        dirty.write_bytes(b"keep")
        for code, message in (("route_not_found", "not found"), ("not_found", "Unknown route"),
                              ("not_found", "Claude Code workspace not found"), ("not_found", "Workspace not found"),
                              ("not_found", "Unknown ACP session")):
            self.app.start_turn.side_effect = AdapterError(404, code, message)
            self.send(status=404)
            current, = self.state()["seats"]
            self.assertEqual(current["thread_id"], None if message == "Unknown ACP session" else bound["thread_id"])
            self.assertEqual((current["epoch"], current["worktree_task_id"]), (1, task))
        self.app.start_turn.side_effect = self.start
        self.send()
        self.assertNotIn("thread_id", self.calls[-1][0])
        self.finish(self.calls[-1])
        fresh = self.seat(seat, action="afresh")
        self.assertEqual((fresh["thread_id"], fresh["epoch"], fresh["worktree_workspace_id"]), (None, 1, wid))
        self.assertEqual(dirty.read_bytes(), b"keep")

    def test_embedded_projection_checks_adapter_before_cache_hit_and_refresh_commit(self):
        seat, = self.room(LOCAL)
        with self.hub.store.transaction() as db:
            bound = rooms.seat_touch_activity(db, self.rid, seat["id"], worktree_task_id="rm-x",
                                              worktree_branch="hyperade/rm-x")
        path = self.catalog["checkout"] = str(self.root / "checkout")
        node = self.hub.local
        online, registered = {"codex": {"online": True}}, {"codex": object()}
        with (patch.object(self.app, "health", side_effect=AssertionError("No synchronous probes")),
              patch.object(self.runner, "_queue_checkout") as refresh):
            for health, adapters, retired in (({"codex": {"online": False}}, registered, set()),
                                              (online, registered, {"codex"}),
                                              (online, {}, set()), ({}, registered, set())):
                self.app._health, self.app._adapters, self.app._retired = online, registered, set()
                key = self.runner._checkout_key(bound, node)
                self.runner._cache_checkout(key, path, "checkout")
                self.assertEqual(self.runner.seat_view(bound)["worktree_workspace_id"], "checkout")
                self.app._health, self.app._adapters, self.app._retired = health, adapters, retired
                self.assertIsNone(self.runner.seat_view(bound)["worktree_workspace_id"])
                self.runner._checkouts.clear()
                with patch.object(self.runner, "_request", return_value=[dict(id="checkout", path=path)]):
                    self.runner._refresh_checkout(bound, node, key, path=path)
                self.assertNotIn(key, self.runner._checkouts)
                self.assertIsNone(self.runner.seat_view(bound)["worktree_workspace_id"])
            refresh.assert_not_called()

    def test_remote_projection_is_nonblocking_and_revoke_releases_tree_without_deleting_it(self):
        node = self.hub.remote["peer"] = Mock(allowlist=None, connected=True, snapshot_instance_id="first",
                                             adapters={"codex": {}})
        self.addCleanup(self.hub.remote.pop, "peer", None)
        (seat,) = self.room(dict(LOCAL, node_id="peer"))
        with self.hub.store.transaction() as db:
            rooms.seat_touch_activity(db, self.rid, seat["id"], worktree_task_id="rm-x",
                                      worktree_branch="hyperade/rm-x")
        started, resume, refreshed = Event(), Event(), Event()
        self.addCleanup(resume.set)

        def lookup(method, target, *_):
            self.assertEqual(method, "GET")
            self.assertFalse(self.hub.lock._is_owned())
            if "/worktrees?" in target:
                started.set()
                self.assertTrue(resume.wait(5))
                return reply([dict(is_hyperade=True, task_id="rm-x", branch="hyperade/rm-x", path="/checkout")])
            return reply([dict(id="checkout", path="/checkout")])

        node.request.side_effect = lookup
        with patch.object(self.hub, "_publish_room_event", side_effect=lambda _: refreshed.set()):
            self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
            self.assertTrue(started.wait(2))
            self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
            resume.set()
            self.assertTrue(refreshed.wait(3))
        self.assertEqual(self.state()["seats"][0]["worktree_workspace_id"], "checkout")
        with patch.object(self.runner, "_queue_checkout") as refresh:
            node.connected = False
            self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
            node.connected, node.adapters = True, {}
            self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
            refresh.assert_not_called()
            node.adapters, node.snapshot_instance_id = {"codex": {}}, "replacement"
            self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
            node.snapshot_instance_id = "first"
            self.hub._mesh_generations["peer"] = "new-registration"
            self.assertIsNone(self.state()["seats"][0]["worktree_workspace_id"])
            self.assertEqual(refresh.call_count, 2)
            # The snapshot can change again while an asynchronous refresh is in flight.
            bound, client, key = refresh.call_args.args
            node.snapshot_instance_id = "another"
            with patch.object(self.runner, "_request", return_value=[dict(id="checkout", path="/checkout")]):
                self.runner._refresh_checkout(bound, client, key, path="/checkout")
            self.assertNotIn(key, self.runner._checkouts)
        with self.hub.lock:
            self.hub.remote.pop("peer")
            self.hub._purge_mesh_db(["peer"])
        self.assertIsNone(self.state()["seats"][0]["worktree_task_id"])
        self.assertTrue(self.api("DELETE", self.path)["ok"])
        self.assertEqual(node.request.call_count, 2)

    def test_room_prompt_event_detail_and_both_settlement_routes_share_one_claim(self):
        self.room(READER)
        self.send()
        call = self.calls[-1]
        tid = call[1]["thread_id"]
        path = "/api/nodes/local/agents/codex/threads/" + tid
        self.app.answer_approval.return_value = {"ok": True}
        plan = dict(request_id="plan", tool_name="ExitPlanMode", summary="Review plan")
        question = dict(request_id="ask", tool_call={"title": "AskUserQuestion"},
                        questions=[{"id": "q", "question": "Which?"}])
        self.publish(call, "turn.approval_required", **plan)
        self.publish(call, "turn.approval_required", request_id="bad", title="Old", seat_epoch=0)
        self.app.get_thread.side_effect = lambda *_: dict(id=tid, turn_id=call[1]["turn_id"], messages=[],
                                                         pending_approvals=[plan, question])
        self.api("GET", path)
        self.api("GET", path)
        items = self.hub.list_inbox({"status": "all"})["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual({row["source"] for row in items}, {"room"})
        by_name = {row["title"]: row for row in items}
        self.app.answer_approval.assert_not_called()
        self.api("POST", path + "/approve", {"request_id": "plan", "decision": "accept"})
        self.app.answer_approval.assert_called_once_with("codex", tid, "plan", "accept")

        def resolve(item):
            return "/api/inbox/" + item["id"] + "/resolve"

        self.assertTrue(self.api("POST", resolve(by_name["ExitPlanMode"]), {"decision": "decline"})["already_settled"])
        self.api("POST", resolve(by_name["AskUserQuestion"]), {"decision": "answer", "answer": "yes"})
        self.app.answer_approval.assert_called_with("codex", tid, "ask", {"q": {"answers": ["yes"]}})
        self.publish(call, "turn.approval_required", request_id="other", title="Other tool")
        pending, = self.hub.list_inbox({})["items"]
        self.assertEqual(pending["source"], "room")
        self.api("POST", self.path + "/pause", {})
        cancelled = self.api("POST", resolve(pending), {"decision": "accept"}, 409)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled["already_settled"])
        self.api("POST", path + "/approve", {"request_id": "other", "decision": "accept"}, 409)
        self.api("GET", path)
        self.assertFalse(self.hub.list_inbox({})["items"])
        self.assertEqual(self.app.answer_approval.call_count, 2)

    def test_room_approval_receipt_distinguishes_negative_from_failed_local_projection(self):
        self.room(READER)
        self.send()
        call = self.calls[-1]
        for rid, ok in (("negative", False), ("applied", True)):
            self.publish(call, "turn.approval_required", request_id=rid, title="ExitPlanMode")
            item, = self.hub.list_inbox({})["items"]
            path = f"/api/inbox/{item['id']}/resolve"
            self.app.answer_approval.return_value = {"ok": ok}
            with patch.object(self.hub.log, "project", side_effect=sqlite3.OperationalError("busy")) as project:
                result = self.api("POST", path, {"decision": "accept"}, 503)
                self.assertEqual(project.call_count, int(ok))
            self.assertEqual((result["error"], result["status"]), ("needs_reconcile", "needs_reconcile"))
            self.assertIs(result["action_completed"], True if ok else None)
            self.assertFalse(result["ok"] or result["projection_confirmed"])
            self.assertTrue(self.api("POST", path, {"decision": "accept"})["already_settled"])
        self.assertEqual(self.app.answer_approval.call_count, 2)

    def test_early_detail_replays_only_positive_matches_of_the_confirmed_turn(self):
        self.room(READER)

        def early(*args):
            receipt = self.start(*args)
            tid = receipt["thread_id"]
            path = "/api/nodes/local/agents/codex/threads/" + tid
            for changes, name in (({}, "Valid"), ({"turn_id": "other"}, "Wrong turn"),
                                  ({"turn_seq": 50}, "Wrong sequence"), ({"node_instance_id": "old"}, "Wrong node"),
                                  ({}, "Wrong nested sequence")):
                item = dict(request_id=name, title=name)
                if name == "Wrong nested sequence":
                    item["turn_seq"] = 51
                detail = dict(receipt | changes, id=tid, messages=[], pending_approvals=[item])
                if changes:
                    detail["pending_approvals"].append(dict(request_id="Valid", title="Stale overwrite", filtered=True))
                if name == "Wrong nested sequence":
                    detail["pending_approvals"].append(dict(request_id="Valid", turn_seq=51))  # ID-only, blocked
                self.app.get_thread.side_effect = lambda *_, d=detail: d
                self.api("GET", path)
            self.assertFalse(self.hub.list_inbox({})["items"])
            return receipt

        self.app.start_turn.side_effect = early
        self.send()
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["source"], item["title"]), ("room", "Valid"))
        self.assertFalse(item["filtered"])
        self.app.answer_approval.return_value = {"ok": True}
        self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"})
        self.app.answer_approval.assert_called_once_with("codex", self.calls[-1][1]["thread_id"], "Valid", "accept")

    def test_conflicting_early_evidence_cannot_filter_or_displace_a_valid_prompt(self):
        def conflicts(receipt):
            return (dict(epoch=2), dict(turn_count=2), dict(turn_count=True),
                    dict(room_epoch=2), dict(seat_epoch=2), dict(node_generation="old"),
                    dict(turn_id=receipt["turn_id"], turnId="other"))

        self._check_early_conflicts(conflicts)

    def test_wrong_typed_early_evidence_cannot_filter_a_valid_prompt(self):
        def conflicts(_receipt):
            return (dict(epoch=True), dict(epoch=1.0), dict(turn_id=False), dict(turnId=0),
                    dict(turn_id=123), dict(node_instance_id=False), dict(node_generation=0))

        self._check_early_conflicts(conflicts, epoch=1, node_generation="")

    @staticmethod
    def _null_evidence(receipt):
        fields = ("turn_id", "turnId", "node_instance_id", "node_generation", "epoch", "turn_seq",
                  "turn_count", "room_epoch", "seat_epoch")
        return tuple({key: None} for key in fields) + (
            dict(turn_id=None, turnId=receipt["turn_id"]), dict(turn_id=receipt["turn_id"], turnId=None))

    def test_null_early_evidence_is_not_missing_in_detail_or_prompt(self):
        for outer in (True, False):
            with self.subTest(outer=outer):
                self._check_early_conflicts(self._null_evidence, outer=outer, node_generation="")

    def _check_early_conflicts(self, conflicts, *, outer=False, **valid):
        self.app.answer_approval.return_value = {"ok": True}
        for stale_first in (False, True):
            with self.subTest(stale_first=stale_first):
                self.room(READER)
                self.app.answer_approval.reset_mock()

                def early(*args):
                    receipt = self.start(*args)
                    tid = receipt["thread_id"]
                    stale = dict(request_id="same", title="Stale", filtered=True)
                    entries = [(fields, stale) if outer else ({}, dict(stale, **fields))
                               for fields in conflicts(receipt)]
                    good = dict(request_id="same", title="Valid", **valid)
                    entries.insert(len(entries) if stale_first else 0, ({}, good))
                    for meta, entry in entries:
                        detail = dict(receipt | meta, id=tid, messages=[], pending_approvals=[entry])
                        self.app.get_thread.side_effect = lambda *_, d=detail: d
                        self.api("GET", "/api/nodes/local/agents/codex/threads/" + tid)
                    return receipt

                self.app.start_turn.side_effect = early
                self.send()
                item, = self.hub.list_inbox({})["items"]
                self.assertEqual((item["source"], item["title"], item["filtered"]), ("room", "Valid", False))
                self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"})
                tid = self.calls[-1][1]["thread_id"]
                self.app.answer_approval.assert_called_once_with("codex", tid, "same", "accept")
            self.api("POST", self.path + "/pause", {})

    def test_confirmed_approval_rejects_malformed_identity_fields(self):
        self.room(READER)
        self.send()
        receipt = self.calls[-1][1]
        tid = receipt["thread_id"]
        bad = (dict(epoch=True), dict(epoch=False), dict(epoch=1.0), dict(epoch="1"),
               dict(turn_id=False), dict(turnId=0), dict(turn_id=""), dict(turn_id=receipt["turn_id"], turnId="other"),
               dict(node_instance_id=0), dict(node_generation=False))
        for fields in self._null_evidence(receipt):
            stale = dict(request_id="ok", title="Invalid", filtered=True)
            detail = dict(receipt | fields, id=tid, messages=[], pending_approvals=[stale])
            self.app.get_thread.side_effect = lambda *_, d=detail: d
            self.api("GET", "/api/nodes/local/agents/codex/threads/" + tid)
            self.assertFalse(self.hub.list_inbox({})["items"], fields)
        entries = [dict(request_id=str(i), title="Invalid", **fields)
                   for i, fields in enumerate(bad + self._null_evidence(receipt))]
        entries.append(dict(request_id="ok", title="Valid", turnId=receipt["turn_id"], epoch=1, node_generation=""))
        self.app.get_thread.side_effect = lambda *_: dict(receipt, id=tid, messages=[], pending_approvals=entries)
        self.api("GET", "/api/nodes/local/agents/codex/threads/" + tid)
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["source"], item["title"], item["filtered"]), ("room", "Valid", False))

    def test_concurrent_starts_claim_filtered_prompt_by_confirmed_thread(self):
        self.room(READER, SECOND)
        entered = {"source": Event(), "second": Event()}
        release = {wid: Event() for wid in entered}

        def delayed(adapter, payload):
            receipt = self.start(adapter, payload)
            wid = payload["workspace_id"]
            entered[wid].set()
            self.assertTrue(release[wid].wait(8))
            return receipt

        self.app.start_turn.side_effect = delayed
        with ThreadPoolExecutor(2) as pool:
            try:
                first = pool.submit(self.runner.dispatch, self.rid, "@atlas", "a")
                self.assertTrue(entered["source"].wait(3))
                second = pool.submit(self.runner.dispatch, self.rid, "@beacon", "b")
                self.assertTrue(entered["second"].wait(3))
                a, b = self.calls
                prompt = dict(request_id="same", title="ExitPlanMode", summary="Never show this")
                self.publish(a, "turn.approval_required", filtered=True, **prompt)
                self.publish(b, "turn.approval_required", request_id="same", title="Peer")
                self.publish(({}, dict(b[1], thread_id="native-peer")), "thread.updated",
                             initial_thread_id=b[1]["thread_id"])
                self.publish(({}, dict(thread_id="unclaimed", turn_id="other")), "turn.approval_required", **prompt)
                self.assertFalse(self.hub.list_inbox({})["items"])
                release["source"].set()
                first.result(timeout=5)
                early, = self.hub.list_inbox({})["items"]
                self.assertTrue(early["filtered"])
                self.publish(a, "turn.approval_required", **prompt)
                item, = self.hub.list_inbox({})["items"]
                self.assertEqual(item["id"], early["id"])
                self.assertEqual((item["source"], item["filtered"], item["summary"], item["options"]),
                                 ("room", True, "[redacted]", []))
            finally:
                for event in release.values():
                    event.set()
            second.result(timeout=5)
        items = self.hub.list_inbox({})["items"]
        self.assertCountEqual([(i["source"], i["filtered"]) for i in items], [("room", True), ("room", False)])
        self.assertFalse(self.runner._early_prompts)
        self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 403)
        self.app.answer_approval.assert_not_called()
        peer, = (i for i in items if not i["filtered"])
        self.app.answer_approval.return_value = {"ok": True}
        self.api("POST", "/api/inbox/" + peer["id"] + "/resolve", {"decision": "accept"})
        self.app.answer_approval.assert_called_once_with("codex", "native-peer", "same", "accept")

    def test_early_filtered_event_cannot_be_downgraded_by_a_duplicate(self):
        self.room(READER)

        def early(*args):
            receipt = self.start(*args)
            for filtered in (True, False):
                self.publish(self.calls[-1], "turn.approval_required", request_id="same", filtered=filtered,
                             title="ExitPlanMode", summary="Never show this", options=[{"name": "Choice"}])
            return receipt

        self.app.start_turn.side_effect = early
        self.send()
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["source"], item["filtered"], item["summary"], item["options"]),
                         ("room", True, "[redacted]", []))
        self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 403)
        self.app.answer_approval.assert_not_called()

    def test_matching_early_filter_applies_across_verified_aliases_before_replay(self):
        self.room(READER)
        prompt = dict(request_id="same", title="ExitPlanMode", summary="Do not expose")

        def early(*args):
            receipt = self.start(*args)
            self.publish(self.calls[-1], "turn.approval_required", **prompt)
            native = ({}, dict(receipt, thread_id="native"))
            self.publish(native, "thread.updated", initial_thread_id=receipt["thread_id"])
            self.publish(native, "turn.approval_required", filtered=True, turn_seq=receipt["turn_seq"], **prompt)
            return receipt

        self.app.start_turn.side_effect = early
        with patch.object(self.hub, "request_room_tool_decision", wraps=self.hub.request_room_tool_decision) as record:
            self.send()
        self.assertTrue(record.call_args_list)
        self.assertTrue(all(call.kwargs["filtered"] for call in record.call_args_list))
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["filtered"], item["summary"]), (True, "[redacted]"))
        self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 403)

    def _fill_early_prompts(self, receipt, limit):
        tid = receipt["thread_id"]
        # Fill distinct buckets or distinct proofs for one request, none matching this receipt.
        entries = [dict(request_id=str(i) if limit == 256 else "late", title="Old", turn_seq=100 + i)
                   for i in range(limit)]
        self.app.get_thread.side_effect = lambda *_: dict(receipt, id=tid, messages=[], pending_approvals=entries)
        self.api("GET", "/api/nodes/local/agents/codex/threads/" + tid)
        self.assertEqual(sum(map(len, self.runner._early_prompts.values())), limit)

    def test_early_filter_overflow_blocks_unmarked_duplicate_at_both_limits(self):
        prompt = dict(request_id="late", title="ExitPlanMode", summary="Never show this")
        for limit in (256, 8):
            with self.subTest(limit=limit):
                self.room(READER)

                def early(*args):
                    receipt = self.start(*args)
                    self._fill_early_prompts(receipt, limit)
                    self.publish(self.calls[-1], "turn.approval_required", filtered=True, **prompt)
                    self.assertEqual(sum(map(len, self.runner._early_prompts.values())), limit)
                    return receipt

                self.app.start_turn.side_effect = early
                self.send()
                self.assertFalse(self.runner._early_prompts)
                self.publish(self.calls[-1], "turn.approval_required", **prompt)
                item, = self.hub.list_inbox({})["items"]
                self.assertEqual((item["source"], item["filtered"], item["summary"]), ("room", True, "[redacted]"))
                result = self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 403)
                self.assertEqual(result["error"], "filtered_decision_blocked")
                self.app.answer_approval.assert_not_called()
                self.api("POST", self.path + "/pause", {})

        self.app.start_turn.side_effect = self.start
        self.room(READER)
        self.send()
        self.publish(self.calls[-1], "turn.approval_required", **prompt)
        item, = self.hub.list_inbox({})["items"]
        self.assertFalse(item["filtered"])  # A later dispatch does not inherit the overflow fence.

    def test_early_filter_overflow_only_fences_possible_concurrent_claimants(self):
        self._check_overflow_claimants()

    def test_unmapped_overflow_follows_alias_before_and_after_receipt(self):
        for rename in ("before_receipt", "after_receipt"):
            self._check_overflow_claimants(rename)

    def test_mapped_overflow_does_not_fence_a_renamed_peer(self):
        self._check_overflow_claimants(rename_peer=True)
        self._check_overflow_claimants("before_overflow", rename_peer=True)

    def _concurrent_at_capacity(self, limit, a, b, tid, on_full):
        seats = self.room(READER, SECOND, THIRD)
        # Only the seats know these IDs. The third, new start cannot yet rule out A.
        with self.hub.store.transaction() as db:
            for seat, thread in zip(seats, (a, b)):
                rooms.seat_touch_activity(db, self.rid, seat["id"], thread_id=thread)
        ready = Barrier(3, timeout=5)

        def concurrent(adapter, payload):
            receipt = self.start(adapter, payload)
            ready.wait()
            if receipt["thread_id"] == a:
                candidate = dict(receipt, thread_id=tid)
                self._fill_early_prompts(candidate, limit)
                on_full((payload, candidate))
            ready.wait()
            return receipt

        self.app.answer_approval.reset_mock()
        self.app.answer_approval.return_value = {"ok": True}
        self.app.start_turn.side_effect = concurrent
        self.send(" ".join("@" + seat["nickname"] for seat in seats))
        return [self.call_for(seat) for seat in seats]

    def _check_overflow_claimants(self, rename=None, *, rename_peer=False):
        prompt = dict(request_id="late", title="ExitPlanMode", summary="Review")
        for limit in (256, 8):
            with self.subTest(limit=limit, rename=rename, rename_peer=rename_peer):
                a, b = f"a-{limit}-{rename}", f"b-{limit}-{rename}"
                x, y = "native-" + a, "native-" + b

                def overflow(candidate):
                    if rename == "before_overflow":
                        self.publish(candidate, "thread.updated", initial_thread_id=a)
                    self.publish(candidate, "turn.approval_required", filtered=True, **prompt)
                    if rename == "before_receipt":
                        self.publish(candidate, "thread.updated", initial_thread_id=a)

                calls = self._concurrent_at_capacity(limit, a, b, x if rename else a, overflow)
                c = calls[2][1]["thread_id"]
                if rename == "after_receipt":
                    native = dict(calls[0][1], thread_id=x)
                    self.publish(({}, native), "thread.updated", initial_thread_id=a)
                for call in calls:
                    if rename_peer and call[1]["thread_id"] == b:
                        call = call[0], dict(call[1], thread_id=y)
                        self.publish(call, "thread.updated", initial_thread_id=b)
                    # The unmarked copy can use the original ID even if the denial arrived on its alias.
                    self.publish(call, "turn.approval_required", **prompt)
                items = self.hub.list_inbox({})["items"]
                self.assertCountEqual([(i["thread_id"], i["filtered"]) for i in items],
                                      [(a, True), (b, False), (c, True)])
                for item in items:
                    self.assertEqual(item["source"], "room")
                    result = self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"},
                                      200 if item["thread_id"] == b else 403)
                    if item["thread_id"] != b:
                        self.assertEqual(item["summary"], "[redacted]")
                        self.assertEqual(result["error"], "filtered_decision_blocked")
                self.app.answer_approval.assert_called_once_with("codex", y if rename_peer else b, "late", "accept")
            self.api("POST", self.path + "/pause", {})

    def test_invalid_evidence_at_capacity_never_fences_a_start(self):
        for limit in (256, 8):
            with self.subTest(limit=limit):
                a, b, x = f"a-{limit}", f"b-{limit}", f"x-{limit}"
                flags = []

                def invalid(candidate):
                    receipt = candidate[1]
                    bad = self._null_evidence(receipt) + (dict(turn_count=True), dict(turn_seq=False),
                                                          dict(room_epoch=1.0), dict(seat_epoch="1"))
                    entries = [dict(request_id="late", title="Invalid", filtered=True, **fields) for fields in bad]
                    detail = dict(receipt, id=x, messages=[], pending_approvals=entries)
                    self.app.get_thread.side_effect = lambda *_: detail
                    self.api("GET", "/api/nodes/local/agents/codex/threads/" + x)
                    self.assertEqual(sum(map(len, self.runner._early_prompts.values())), limit)
                    flags.extend((t.prompt_overflow, t.alias_overflow) for t in self.runner._running.values())

                calls = self._concurrent_at_capacity(limit, a, b, x, invalid)
                self.assertEqual(flags, [(False, False)] * 3)
                self.publish(calls[2], "turn.approval_required", request_id="late", title="Valid")
                item, = self.hub.list_inbox({})["items"]
                self.assertFalse(item["filtered"])
                self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"})
                self.app.answer_approval.assert_called_once_with("codex", calls[2][1]["thread_id"], "late", "accept")
            self.api("POST", self.path + "/pause", {})

    def test_late_alias_redacts_existing_prompts_and_preserves_denials(self):
        for limit in (256, 8):
            for phase in ("pending", "sending", "structured", "retry"):
                with self.subTest(limit=limit, phase=phase):
                    self._check_late_alias(limit, phase)
                self.api("POST", self.path + "/pause", {})

    def _check_late_alias(self, limit, phase):
        a, b, x = (f"{name}-{limit}-{phase}" for name in "abx")
        prompt = dict(request_id="late", title="Edit", summary="Private plan", options=[{"name": "Choice"}])

        def overflow(call):
            self.publish(call, "turn.approval_required", filtered=True, **prompt)

        first, peer, _ = self._concurrent_at_capacity(limit, a, b, x, overflow)
        self.publish(first, "turn.approval_required", **prompt)
        self.publish(first, "turn.approval_required", **dict(prompt, request_id="other", title="ExitPlanMode"))
        self.publish(peer, "turn.approval_required", request_id="late", title="Peer")
        native = ({}, dict(first[1], thread_id=x))
        if phase == "structured":
            self.publish(native, "thread.updated", initial_thread_id=a, node_instance_id=None)
        before = {item["title"]: item for item in self.hub.list_inbox({})["items"]}
        self.assertFalse(any(item["filtered"] for item in before.values()))
        self.assertEqual(before["Edit"]["options"], prompt["options"])

        def resolve(title, decision, status=200, **extra):
            path = "/api/inbox/" + before[title]["id"] + "/resolve"
            return self.api("POST", path, dict(decision=decision, **extra), status)

        def rename():
            extra = {"resolved_approval_id": "old"} if phase == "structured" else {}
            self.publish(native, "thread.updated", initial_thread_id=a, **extra)

        cursor = self.hub.log.cursor()
        if phase == "pending":
            rename()
        elif phase == "retry":
            def busy(*_):
                rename()  # The decline is already in flight when the alias is claimed.
                raise AdapterError(409, "thread_busy", "Retry later")

            with patch.object(self.app, "answer_approval", side_effect=busy) as attempt:
                retry = resolve("Edit", "decline", 409)
            attempt.assert_called_once_with("codex", a, "late", "decline")
            self.assertEqual((retry["error"], retry["status"]), ("thread_busy", "pending"))
        else:
            # The row has already been claimed and the original handler popped. Rename before sending.
            route = self.runner._route

            def late(*args, **kwargs):
                result = route(*args, **kwargs)
                rename()
                return result

            with patch.object(self.runner, "_route", side_effect=late):
                if phase == "structured":
                    blocked = self.api("POST", f"/api/nodes/local/agents/codex/threads/{a}/approve",
                                       {"request_id": "late", "decision": {"approved": False}}, 403)
                else:
                    blocked = resolve("Edit", "accept", 403)
            self.assertEqual(blocked["error"], "filtered_decision_blocked")
        after = {item["id"]: item for item in self.hub.list_inbox({})["items"]}
        for title, expected in (("Edit", "Filtered approval"), ("ExitPlanMode", "ExitPlanMode")):
            item = after[before[title]["id"]]
            self.assertEqual((item["status"], item["filtered"], item["title"], item["summary"], item["options"]),
                             ("pending", True, expected, "[redacted]", []))
        self.assertEqual(after[before["Peer"]["id"]], before["Peer"])
        with self.hub.store.transaction() as db:
            row = db.execute("SELECT status, filtered, title, summary, options_json FROM decision_items WHERE id=?",
                             (before["Edit"]["id"],)).fetchone()
            self.assertEqual(tuple(row), ("pending", 1, "Filtered approval", "[redacted]", "[]"))
            updates = [json.loads(r["payload_json"])["payload"] for r in events.replay(db, cursor)
                       if r["type"] == "inbox.updated"]
        if phase == "retry":
            self.assertEqual([u["pending_count"] for u in updates], [2, 3])
        self.assertEqual(updates[-1], {"pending_count": 3})
        for decision, extra in (("accept", {}), ("answer", {"answer": "go"}), ("decline", {"answer": "go"}),
                                ("cancel", {"reason": "Bearer example"})):
            self.assertEqual(resolve("Edit", decision, 403, **extra)["error"], "filtered_decision_blocked")
        self.app.answer_approval.assert_not_called()
        self.assertEqual(resolve("Edit", "decline")["status"], "declined")
        self.assertEqual(resolve("ExitPlanMode", "cancel")["status"], "cancelled")
        self.assertEqual(resolve("Peer", "accept")["status"], "accepted")
        self.assertEqual([c.args for c in self.app.answer_approval.call_args_list],
                         [("codex", a, "late", "decline"), ("codex", a, "other", "cancel"),
                          ("codex", b, "late", "accept")])

    def test_approval_after_native_rename_uses_live_thread_for_dispatch_and_projection(self):
        self.room(READER)
        self.send()
        call, = self.calls
        self.publish(call, "turn.approval_required", request_id="plan", title="ExitPlanMode")
        item, = self.hub.list_inbox({})["items"]
        key = "local", "codex", "native/thread"
        self.publish(({}, dict(call[1], thread_id=key[2])), "thread.updated", initial_thread_id=call[1]["thread_id"])
        self.app.answer_approval.return_value = {"ok": True}
        with (patch.object(self.hub.log, "command", wraps=self.hub.log.command) as command,
              patch.object(tasks, "answer", wraps=tasks.answer) as answer):
            self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"})
        self.assertEqual(self.app.request.call_args.args[:2],
                         ("POST", "/node/v1/agents/codex/threads/native%2Fthread/approve"))
        self.app.answer_approval.assert_called_once_with("codex", key[2], "plan", "accept")
        command.assert_called_once_with((key, "plan"))
        self.assertEqual(answer.call_args.args[1:], (key, "plan"))
        with self.hub.store.transaction() as db:
            state, pending, resolved = db.execute("""SELECT state, approval_ids, resolved_ids FROM tasks
                JOIN task_runs ON task_id=tasks.id WHERE node_id=? AND adapter_id=? AND thread_id=?""", key).fetchone()
        self.assertEqual((state, json.loads(pending), json.loads(resolved)), ("RUNNING", [], ["plan"]))

    def test_timed_out_start_discards_candidates_but_keeps_routing_isolation(self):
        def lost(*args):
            self.start(*args)
            self.publish(self.calls[-1], "turn.approval_required", request_id="late", title="Review")
            self.assertTrue(self.runner._early_prompts)
            raise TimeoutError

        self.app.start_turn.side_effect = lost
        for mode in ("divide", "independent"):
            with self.subTest(mode=mode):
                self.room(READER, mode=mode)
                with self.assertRaises(TimeoutError):
                    self.runner.dispatch(self.rid, "Begin", mode)
                request, receipt = self.calls[-1]
                self.assertIn(request["request_id"], self.runner._isolated)
                self.assertFalse(self.runner._early_prompts)
                path = "/api/nodes/local/agents/codex/threads/" + receipt["thread_id"] + "/approve"
                result = self.api("POST", path, dict(request_id="late", decision="accept"), 409)
                self.assertEqual(result["error"], "unconfirmed_receipt")
                self.app.answer_approval.assert_not_called()
                self.api("DELETE", self.path)

    def test_early_approval_waits_for_verified_room_receipt(self):
        self.room(READER)
        self.app.answer_approval.return_value = {"ok": True}

        def early(*args):
            receipt = self.start(*args)
            self.publish(self.calls[-1], "turn.approval_required", request_id="early", title="ExitPlanMode")
            self.assertFalse(self.hub.list_inbox({})["items"])
            return receipt

        self.app.start_turn.side_effect = early
        for _ in range(2):  # A new thread, then a new turn reusing its native request ID.
            self.send()
            item, = self.hub.list_inbox({})["items"]
            self.assertEqual((item["source"], item["title"]), ("room", "ExitPlanMode"))
            self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"})
            self.finish(self.calls[-1])
        self.assertEqual(self.app.answer_approval.call_count, 2)

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_colliding_nicknames_and_room_prefixes_get_distinct_branches(self):
        repository(self.repo)
        _, b = self.room(dict(LOCAL, nickname="a", is_starter=True), dict(LOCAL, nickname="a-", is_starter=True))
        self.send()
        first, second = self.state()["seats"]
        primary = f"rm-{self.rid[:8]}-a-e1"
        self.assertEqual(first["worktree_task_id"], primary)

        def retry(rid, sid):
            digest = sha256("\0".join((rid, sid, "1", "1")).encode()).hexdigest()[:6]
            return primary + "-" + digest

        self.assertEqual(second["worktree_task_id"], retry(self.rid, b["id"]))
        other = self.rid[:8] + "another"
        with self.hub.store.transaction() as db:
            rooms.create_room(db, "Other", "divide", room_id=other)
            c = rooms.add_seat(db, other, **LOCAL, nickname="a")
        self.runner.dispatch(other, "Independent checkout", "different-room")
        self.assertEqual(self.calls[-1][0]["workspace_id"], "ws-" + retry(other, c["id"]))
        self.assertEqual(len({call[0]["workspace_id"] for call in self.calls}), 3)

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_retained_branches_without_checkouts_retry_hashed_names(self):
        repository(self.repo)
        _, b = self.room(dict(LOCAL, nickname="a"), dict(LOCAL, nickname="a-"))
        names = [worktree_task_id(self.rid, "a-", b["epoch"], seat_id=b["id"], attempt=i) for i in range(4)]
        for name in names[:-1]:
            git(self.repo, "branch", "hyperade/" + name)
        self.send("@a- start")
        self.assertEqual(self.state()["seats"][1]["worktree_task_id"], names[-1])
        branches = git(self.repo, "branch", "--format=%(refname:short)").splitlines()
        self.assertTrue(all("hyperade/" + name in branches for name in names))

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_late_dirty_delete_preserves_bindings_and_repairs_partial_retirement(self):
        repository(self.repo)
        a, b = self.room(dict(LOCAL, is_starter=True), dict(LOCAL, is_starter=True))
        self.send()
        for call in self.calls[:]:
            self.finish(call)
        original = self.state()["seats"]
        dirty = original[1]["worktree_task_id"]
        path = Path(self.catalog["ws-" + dirty]) / "file.txt"

        def race(*args, **kwargs):
            if kwargs["action"] == "delete" and kwargs["task_id"] == dirty:
                with self.assertRaises(AdapterError) as caught:
                    self.runner.dispatch(self.rid, "Blocked", "retirement")
                self.assertEqual(caught.exception.code, "room_retiring")
                path.write_bytes(b"late edit")
            return self.worktrees(*args, **kwargs)

        self.app.worktrees.side_effect = race
        self.seat(b, 403, action="rebind", node_id="remote", permission_tier="full_access")
        self.assertTrue(path.exists())
        for method, target, body in (("POST", self.seat_path(b), {"action": "rebind", "workspace_id": "other"}),
                                     ("DELETE", self.seat_path(b), None), ("DELETE", self.path, None)):
            path.write_bytes(b"base\n")
            self.assertEqual(self.api(method, target, body, 409)["error"], "dirty_worktree")
            state = self.state()
            self.assertFalse(self.runner._retiring)
            self.assertEqual(state["room"]["status"], "active")
            self.assertEqual(state["seats"][1], original[1])
            self.assertEqual(path.read_bytes(), b"late edit")
        repaired = state["seats"][0]
        self.assertEqual((repaired["id"], repaired["status"]), (a["id"], "idle"))
        self.assertIsNone(repaired["worktree_task_id"])
        self.assertIsNone(repaired["worktree_branch"])
        self.assertNotIn("ws-" + original[0]["worktree_task_id"], self.catalog)
        self.assertEqual(len(self.calls), 2)
        self.send("@atlas retry")
        self.assertNotEqual(self.state()["seats"][0]["worktree_task_id"], original[0]["worktree_task_id"])

    def test_last_terminal_during_retirement_replays_once_even_on_dirty_failure(self):
        for dirty in (True, False):
            with self.subTest(dirty=dirty):
                a, b = self.room(READER, SECOND)
                job = self.api("POST", self.path + "/tasks", {"title": "Next"}, 201)["task"]
                root = self.send()["message"]["root_id"]
                last, count_before = self.calls[-1], len(self.calls)

                def preflight(seats):
                    self.finish(last)
                    self.assertEqual(len(self.calls), count_before)
                    self.assertIn(self.rid, self.runner._pending_advance)
                    if dirty:
                        raise AdapterError(409, "dirty_worktree", "Late edit")
                    return []

                with patch.object(self.runner, "_preflight", side_effect=preflight):
                    self.api("DELETE", self.seat_path(b), status=409 if dirty else 200)
                self.drain()
                self.assertNotIn(self.rid, self.runner._pending_advance)
                self.assertEqual(len(self.calls), count_before + 1)
                turn = self.runner._running[self.rid, a["id"]]
                self.assertEqual((turn.task["id"], turn.root, turn.owner), (job["id"], root, True))
                self.api("POST", self.path + "/pause", {})

    def test_overlapping_batch_rejected_before_any_charge_or_turn(self):
        for mode, path in (("independent", self.repo), ("divide", self.repo / "child")):
            with self.subTest(mode=mode):
                self.catalog["second"] = str(path)
                self.room(dict(READER, is_starter=True), dict(SECOND, is_starter=True), mode=mode)
                with self.hub.store.transaction() as db:
                    rooms.reserve_unassisted_turn(db, self.rid, expected_room_epoch=1)
                with patch.object(rooms, "reserve_unassisted_turn", wraps=rooms.reserve_unassisted_turn) as charge:
                    self.assertEqual(self.send(status=409)["error"], "workspace_conflict")
                    if mode == "divide":
                        for title in ("First", "Second"):
                            self.api("POST", self.path + "/tasks", {"title": title}, 201)
                        with self.assertRaises(AdapterError) as caught:
                            self.runner.advance_room(self.rid)
                        self.assertEqual(caught.exception.code, "workspace_conflict")
                        self.assertEqual([t["status"] for t in self.state()["tasks"]], ["open", "open"])
                    charge.assert_not_called()
                current = self.state()["room"]
                self.assertEqual((current["unassisted_turns"], current["phase"]), (1, "idle"))
                self.assertFalse(self.messages())
                self.assertFalse(self.calls)
                self.assertFalse(self.runner._running)

    def test_cross_batch_single_and_multi_seat_conflicts_leave_no_charge_or_message(self):
        self.catalog["second"] = str(self.repo / "nested")
        a, b, c = self.room(READER, SECOND, THIRD)
        self.send("@atlas first")
        before, messages = self.state(), self.messages()
        with patch.object(rooms, "reserve_unassisted_turn", wraps=rooms.reserve_unassisted_turn) as charge:
            for body in (f"@{b['nickname']} next", f"@{c['nickname']} @{b['nickname']} together"):
                self.assertEqual(self.send(body, status=409)["error"], "workspace_conflict")
            charge.assert_not_called()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.messages(), messages)
        self.assertEqual(len(self.calls), 1)
        self.finish(self.calls[0])
        # A ledger-only busy seat also reserves its root, not every workspace on its node.
        with self.hub.store.transaction() as db:
            rooms.seat_set_status(db, self.rid, a["id"], "busy")
        self.assertEqual(self.send("@beacon nested", status=409)["error"], "workspace_conflict")
        self.send(f"@{c['nickname']} disjoint")
        self.assertEqual(len(self.calls), 2)

    def test_final_workspace_check_sees_starting_seat_before_its_receipt(self):
        self.catalog["second"] = str(self.repo)
        self.room(READER, SECOND)
        prepared, starting, release = Event(), Event(), Event()
        prepare = self.runner._prepare_batch

        def interleave(turns, *args):
            prepare(turns, *args)
            if turns[0].workspace_id == "second":
                prepared.set()
                self.assertTrue(starting.wait(3))

        def start(adapter, payload):
            if payload["workspace_id"] == "source":
                starting.set()
                self.assertTrue(release.wait(4))
            return self.start(adapter, payload)

        self.app.start_turn.side_effect = start
        with patch.object(self.runner, "_prepare_batch", side_effect=interleave), ThreadPoolExecutor(2) as pool:
            second = pool.submit(self.send, "@beacon second", 409)
            self.assertTrue(prepared.wait(3))
            first = pool.submit(self.send, "@atlas first")
            try:
                self.assertEqual(second.result(timeout=4)["error"], "workspace_conflict")
            finally:
                release.set()
            first.result(timeout=4)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.state()["room"]["unassisted_turns"], 1)
        self.assertEqual([m["body"] for m in self.messages()], ["@atlas first"])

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
        self.assertEqual(set(self.catalog), {"source", "second", "third"})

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
        self.assertEqual(set(self.catalog), {"source", "second", "third"})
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
            if method == "GET" and target.endswith("/workspaces"):
                return reply([{"id": "isolated", "path": "/remote/checkout"}])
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
        self.assertFalse(self.launches or self.runner._files)
        self.assertNotIn("room_mcp", node.request.call_args.kwargs)
        self.assertNotIn("rmtok-", repr(node.request.call_args))

    def test_failed_room_projection_does_not_strand_a_committed_reservation(self):
        self.room(READER)
        job = self.api("POST", self.path + "/tasks", {"title": "Next"}, 201)["task"]
        self.drain()
        done = self.runner.on_run_finished = Mock()
        self.runner.dispatch(self.rid, "Begin", "projection")
        with (self.assertLogs("hyperade_hub_gateway.room_runner", level="WARNING"),
              patch.object(self.hub, "_publish_room_event", side_effect=sqlite3.OperationalError) as publish):
            self.finish(self.calls[-1])
        publish.assert_called_once()
        self.assertEqual(len(self.calls), 2)
        self.assertIn(job["id"], self.calls[-1][0]["prompt"])
        self.assertEqual(self.state()["tasks"][0]["status"], "doing")
        self.finish(self.calls[-1])
        self.finish(self.calls[-1])  # review
        self.assertEqual(self.state()["room"]["phase"], "idle")
        done.assert_called_once_with("projection", "ok", None)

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
        a, b = self.room(READER, SECOND)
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

    def test_mcp_large_work_response_notifies_after_commit_before_encoding(self):
        (a,) = self.room(READER)
        self.send()
        with self.hub.store.transaction() as db:
            task = rooms.create_task(db, self.rid, title="Large", description="x" * (1 << 20))
        with patch.object(self.runner, "task_updated") as notified:
            result = self.mcp(a, "work", action="claim", task_id=task["id"])
            notified.assert_called_once_with(self.rid, self.hub.mode_epoch())
        self.assertGreater(len(json.dumps(result)), 1 << 20)
        self.assertEqual(result["task"]["status"], "doing")
        self.assertEqual(result["task"], self.state()["tasks"][0])

    def test_blind_mcp_work_rejected_and_released_summaries_cleared(self):
        a, b = self.room(READER, SECOND, mode="independent")
        with self.hub.store.transaction() as db:
            task = rooms.create_task(db, self.rid, title="Claimed")
            guards = dict(expected_room_epoch=1, expected_seat_epoch=1)
            claimed = rooms.claim_task(db, self.rid, task["id"], b["id"], **guards)
            rooms.update_task(db, self.rid, task["id"], seat_id=b["id"], expected_task_epoch=claimed["epoch"],
                              result_summary="NotForPeers", **guards)
        self.send()
        for action, seat in (("claim", a), ("update", b), ("done", b), ("need", b)):
            result = self.mcp(seat, "work", 403, action=action, task_id=task["id"], summary="BlindSecret")
            self.assertEqual(result, {"error": "blind_phase_isolated"})
        self.seat(b, action="rebind", **THIRD)
        released = self.state()["tasks"][0]
        self.assertEqual((released["status"], released["result_summary"]), ("open", ""))

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_blind_blocks_historical_tasks_by_registered_id_and_shared_checkout_root(self):
        repository(self.repo)
        a, b = self.room(SECOND, LOCAL, mode="independent")
        self.send("@beacon prepare")
        wid = self.calls[-1][0]["workspace_id"]
        self.finish(self.calls[-1])
        root = Path(self.catalog[wid])
        self.app.health.return_value["adapters"]["claude-code"] = {}
        self.catalog.update(historical=str(root), parent=str(root.parent), child=str(root / "reports"))
        routes = {}
        with self.hub.store.transaction() as db:
            for workspace in (wid, "historical", "source", "parent", "child"):
                adapter = "claude-code" if workspace == "historical" else "codex"
                old = tasks.start(db, ("local", adapter, "old-" + workspace), {"workspace_id": workspace})
                binding = made.Binding(str(old), "local", adapter, self.catalog[workspace])
                item, = made.register(db, binding, {"report.txt": (7, "a" * 64)})
                routes[workspace] = (f"/api/tasks/{old}/made", item["artifact_id"])
        # Only the OS-specific root safety primitive is stubbed; IDs, catalog and bindings are real.
        with patch("hyperade_hub_gateway.made_service._checked_root", side_effect=lambda path: path.resolve()):
            self.assertTrue(self.api("GET", routes["historical"][0])["items"])
            del self.catalog["historical"]  # The checkout must be unambiguous at dispatch.
            self.send()
            self.catalog["historical"] = str(root)
            self.assertEqual(self.call_for(b)[0]["workspace_id"], wid)
            self.finish(self.call_for(b), "BlindCanary")
            for workspace, (route, artifact) in routes.items():
                for method, path, body in (("GET", route, None), ("POST", route, {"paths": ["report.txt"]}),
                                           ("GET", route + "/" + artifact + "/download", None)):
                    error = self.api(method, path, body, 403)["error"]
                    self.assertEqual(error, "blind_phase_isolated")
            self.finish(self.call_for(a))
            self.assertTrue(self.api("GET", routes["historical"][0])["items"])

    def test_blind_start_mid_artifact_registration_rolls_back_whole_batch(self):
        self.room(READER, mode="independent")
        self.catalog["alias"] = str(self.repo / "reports")
        with self.hub.store.transaction() as db:
            old = tasks.start(db, ("local", "codex", "historical"), {"workspace_id": "alias"})

        def start_during_hash(root, paths):
            self.runner.dispatch(self.rid, "Concurrent question", "during-hash")
            return {"report.txt": (7, "a" * 64)}

        service = "hyperade_hub_gateway.made_service."
        with (patch(service + "_checked_root", side_effect=lambda path: path.resolve()),
              patch(service + "Directory"), patch(service + "_fingerprints", side_effect=start_during_hash)):
            result = self.api("POST", f"/api/tasks/{old}/made", {"paths": ["report.txt"]}, 403)
        self.assertEqual(result["error"], "workspace_unavailable")
        self.assertEqual(self.state()["room"]["phase"], "blind_collect")
        with self.hub.store.transaction() as db:
            self.assertFalse(made.list_items(db, made.Binding(str(old), "local", "codex", self.catalog["alias"])))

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

    def test_blind_stop_or_rebind_before_receipt_keeps_search_and_artifacts_hidden(self):
        for action in ("stop", "rebind"):
            with self.subTest(action=action):
                a, b = self.room(READER, SECOND, mode="independent")
                entered, release = Event(), Event()
                secret = "BlindRace" + action

                def delayed(adapter, payload):
                    receipt = self.start(adapter, payload)
                    if payload["workspace_id"] == "source" and "thread_id" not in payload:
                        self.publish((payload, receipt), "turn.delta", delta=secret)
                        entered.set()
                        self.assertTrue(release.wait(4))
                    return receipt

                self.app.start_turn.side_effect = delayed
                with ThreadPoolExecutor(max_workers=1) as pool:
                    request_future = pool.submit(self.send, "Question", 409)
                    try:
                        self.assertTrue(entered.wait(3))
                        group = self.runner._blind[self.rid]
                        self.assertIn(("local", "codex", "source"), group.pending)
                        changes = {"pause_room": False} if action == "stop" else {"workspace_id": "third"}
                        self.seat(a, action=action, **changes)
                        with self.hub.store.transaction() as db:
                            self.assertTrue(search.query(db, secret))
                        self.assertFalse(self.api("GET", "/api/search?q=" + secret)["results"])
                    finally:
                        release.set()
                    self.assertEqual(request_future.result(timeout=4)["error"], "stale_epoch")
                stale = next(call for call in self.calls[-2:] if call[0]["workspace_id"] == "source")
                tid = stale[1]["thread_id"]
                self.assertIn(("local", "codex", tid), group.threads)
                self.assertFalse(group.pending)
                self.assertIsNone(self.state()["seats"][0]["thread_id"])
                self.assertFalse(self.api("GET", "/api/search?q=" + secret)["results"])
                with self.hub.store.transaction() as db:
                    task_id = db.execute("SELECT id FROM tasks WHERE thread_id=?", (tid,)).fetchone()[0]
                self.assertEqual(self.api("GET", f"/api/tasks/{task_id}/made", status=403)["error"],
                                 "blind_phase_isolated")
                renamed = (stale[0], dict(stale[1], thread_id="late-" + action))
                self.publish(renamed, "thread.updated", initial_thread_id=tid)
                self.publish(renamed, text="RenamedRace" + action)
                self.assertIn(("local", "codex", "late-" + action), group.threads)
                with self.hub.store.transaction() as db:
                    self.assertTrue(search.query(db, "RenamedRace" + action))
                self.assertFalse(self.api("GET", "/api/search?q=RenamedRace" + action)["results"])
                self.finish(self.call_for(b))
                self.assertEqual(self.state()["room"]["lead_seat_id"], b["id"])
                self.assertEqual(self.call_for(b), self.calls[-1])
                self.finish(self.calls[-1])
                self.assertTrue(self.api("GET", "/api/search?q=RenamedRace" + action)["results"])

    def test_rename_event_before_or_after_receipt_then_native_only_terminal(self):
        for early in (False, True):
            with self.subTest(early=early):
                a, b = self.room(READER, SECOND, mode="independent")
                name = "native-" + str(early)

                def rename(receipt):
                    event = dict(type="thread.updated", ts=utc_now(), node_id="local", adapter_id="codex",
                                 seq=next(self.seq), thread_id=name, payload={"initial_thread_id": receipt["thread_id"]})
                    self.hub._publish(event, demo=False)
                    final = ({}, dict(receipt, thread_id=name))
                    self.publish(final, text="RenamedAnswer" + str(early))

                def start(adapter, payload):
                    receipt = self.start(adapter, payload)
                    if early and payload["workspace_id"] == "second":
                        rename(receipt)
                    return receipt

                self.app.start_turn.side_effect = start
                self.send()
                if not early:
                    turn = self.runner._running[self.rid, b["id"]]
                    receipt = self.call_for(b)[1]
                    wrong = dict(type="thread.updated", node_id="local", adapter_id="codex", thread_id="unrelated",
                                 payload={"initial_thread_id": receipt["thread_id"]})
                    with self.hub.lock:
                        self.runner.observe(wrong, "old-generation")
                        self.runner.observe(dict(wrong, adapter_id="other"), "")
                        self.runner.observe(dict(wrong, node_id="other"), "")
                        self.assertNotIn("unrelated", turn.aliases)
                    rename(receipt)
                self.drain()
                current = self.state()["seats"][1]
                self.assertEqual((current["thread_id"], current["status"]), (name, "idle"))
                self.assertIn(("local", "codex", name), self.runner._blind[self.rid].threads)
                self.assertFalse(self.api("GET", "/api/search?q=RenamedAnswer" + str(early))["results"])
                self.finish(self.call_for(a))
                self.assertIn("RenamedAnswer" + str(early), self.calls[-1][0]["prompt"])
                self.finish(self.calls[-1])
                self.assertEqual(self.state()["room"]["phase"], "idle")

    def test_automation_synthesis_rechecks_lead_permission_without_elevation(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                a, b = self.room(READER, SECOND, mode="independent")
                self.runner.dispatch(self.rid, "Independent", "automation")
                self.finish(self.call_for(a))
                self.seat(a, permission_tier="full_access")
                before = len(self.calls)
                self.finish(self.call_for(b), kind="turn.stopped" if stopped else "turn.completed")
                room = self.state()["room"]
                if stopped:
                    self.assertEqual((room["phase"], len(self.calls)), ("idle", before))
                    self.assertIn("No eligible participant", self.messages()[0]["body"])
                else:
                    self.assertEqual((room["phase"], room["lead_seat_id"]), ("synthesizing", b["id"]))
                    self.assertFalse(self.runner._running[self.rid, b["id"]].owner)
                    self.assertEqual(self.call_for(b), self.calls[-1])
                    self.finish(self.calls[-1])
                self.app.worktrees.assert_not_called()

    def test_only_eligible_original_participants_can_synthesize(self):
        a, b = self.room(READER, SECOND, mode="independent")

        def fail_lead(adapter, payload):
            if payload["workspace_id"] == "source":
                return {"accepted": False}
            return self.start(adapter, payload)

        self.app.start_turn.side_effect = fail_lead
        self.assertEqual(self.send(status=502)["error"], "invalid_turn_receipt")
        self.app.start_turn.side_effect = self.start
        self.assertIn(a["id"], self.runner._blind[self.rid].failed_start_seats)
        self.finish(self.call_for(b))
        self.assertEqual(self.state()["room"]["lead_seat_id"], b["id"])
        self.assertEqual(self.calls[-1], self.call_for(b))
        self.finish(self.calls[-1])

        a, b = self.room(READER, SECOND, mode="independent")
        self.send()
        self.finish(self.call_for(a), kind="turn.stopped")
        self.finish(self.call_for(b))
        self.assertEqual(self.state()["room"]["lead_seat_id"], b["id"])
        self.finish(self.calls[-1])

        a, b = self.room(READER, SECOND, mode="independent")
        self.send()
        before = len(self.calls)
        self.api("POST", self.path + "/seats", THIRD, 201)
        self.seat(a, action="stop", pause_room=False)
        self.assertIn(a["id"], self.runner._blind[self.rid].stopped_seats)
        self.seat(b, action="rebind", **SECOND)
        self.drain()
        self.assertEqual(len(self.calls), before)
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.assertEqual(self.messages()[0]["kind"], "system")
        self.assertIn("No eligible participant", self.messages()[0]["body"])

    def test_blind_isolation_and_lead_synthesis(self):
        a, b, c = self.room(READER, SECOND, THIRD, mode="independent")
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
        a, b, c = self.room(READER, SECOND, THIRD, mode="independent")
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
        self.room(READER, SECOND, mode="independent", max_turns=2)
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
        receipt = {"thread_id": "tid", "turn_id": "turn", "node_instance_id": "fixture"}
        invalid = [receipt | {"accepted": False}, {"turn_id": "missing-thread"}, {"thread_id": "valid"},
                   receipt | {"thread_id": "  "}, receipt | {"turn_id": []}, receipt | {"epoch": 2**63}]
        invalid.extend(receipt | {"turn_seq": value} for value in (2**63, 2**80, -1, True, 1.0))
        invalid.extend(receipt | {field: "bad\x85id"} for field in receipt)
        for i, bad in enumerate(invalid):
            self.app.start_turn.side_effect = lambda *_, result=bad: result
            with self.assertRaises(AdapterError) as caught:
                self.runner.dispatch(self.rid, "Question", f"tick-{i}")
            self.assertEqual((caught.exception.status, caught.exception.code), (502, "invalid_turn_receipt"))
            self.assertFalse(self.hub.log._projections)
            before = self.hub.log.cursor()
            self.assertTrue(self.hub.log.add({"type": "thread.updated", "ts": utc_now(), "node_id": "local",
                                              "adapter_id": "codex", "thread_id": "next", "payload": {}}))
            self.assertGreater(self.hub.log.cursor(), before)
        with self.hub.store.transaction() as db:
            self.assertFalse(db.execute("SELECT id FROM tasks").fetchall())
        self.assertEqual(self.state()["seats"][0]["status"], "idle")
        self.assertEqual(self.state()["room"]["phase"], "idle")
        self.assertFalse(self.hub.room_broker._tokens)
        self.app.start_turn.side_effect = lambda *_: receipt | {"turn_seq": 2**63 - 1}
        self.send()
        with self.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT turn_seq FROM task_receipts").fetchone()[0], 2**63 - 1)

    def test_exact_page_boundary_and_clamping(self):
        self.room()
        with self.hub.store.transaction() as db:
            for n in range(201):
                rooms.append_message(db, self.rid, root_id="pages", kind="system", body=str(n))
        path = self.path + "/messages"
        self.assertEqual(len(self.api("GET", path + "?limit=-3")["messages"]), 1)
        first = self.api("GET", path + "?limit=999")
        self.assertEqual(len(first["messages"]), 200)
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
        self.assertEqual({(c.args[0], c.args[1].rsplit("/", 1)[-1]) for c in self.app.request.call_args_list},
                         {("GET", "workspaces"), ("POST", "turns")})
        self.api("POST", self.path + "/archive", {})
        with self.assertRaises(rooms.RoomArchived):
            dispatch(self.rid, "Tick", "automation5")
        self.api("DELETE", self.path)
        with self.assertRaises(rooms.RoomDeleted):
            dispatch(self.rid, "Tick", "automation6")

    def test_automation_brake_while_busy_and_native_thread_alias(self):
        self.room(READER, max_turns=1)
        done = self.runner.on_run_finished = Mock()
        self.runner.dispatch(self.rid, "Tick", "first")
        with self.assertRaises(rooms.RoomPaused):
            self.runner.dispatch(self.rid, "Tick", "second")
        self.assertCountEqual([c.args for c in done.call_args_list], [("first", "failed", None),
                                                                      ("second", "failed", None)])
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

    def test_failed_demo_cancellation_rolls_back_without_forgetting_runs_or_tokens(self):
        a, _ = self.room(READER, SECOND, mode="independent")
        broker = self.hub.room_broker
        with patch.object(broker, "issue_seat_scope", wraps=broker.issue_seat_scope) as issue:
            self.send()
            self.assertEqual([c.kwargs["room_epoch"] for c in issue.call_args_list], [1, 1])
        group = self.runner._blind[self.rid]
        token = self.runner.mcp_env(self.rid, a["id"], a["epoch"])
        pending = self.hub.request_room_tool_decision(
            self.rid, a["id"], "ExitPlanMode", expected_room_epoch=1, expected_seat_epoch=a["epoch"],
            request_id="switch-rollback", handler=Mock())
        before = self.state()
        cursor, reset = self.hub.log.cursor(), events.reset

        def fail_reset(db, minimum):
            self.assertEqual(rooms.get_room(db, self.rid)["status"], "paused")
            self.assertEqual(inbox.get_item(db, pending["id"])["status"], "cancelled")
            reset(db, minimum)
            raise sqlite3.OperationalError("stream reset failed")

        for fault in (patch.object(rooms, "_pause", side_effect=sqlite3.OperationalError("busy")),
                      patch.object(events, "reset", side_effect=fail_reset)):
            with fault, self.assertRaises(sqlite3.OperationalError):
                self.hub.toggle_demo(True)
            self.assertFalse(self.hub.demo_mode)
            self.assertEqual(self.state(), before)
            self.assertIs(self.hub.log.store, self.hub.store)
            self.assertEqual(self.hub.log.cursor(), cursor)
            with self.hub.store.transaction() as db:
                self.assertEqual(events.cursor(db), cursor)
                self.assertEqual(inbox.get_item(db, pending["id"])["status"], "pending")
            self.assertIs(self.runner._blind[self.rid], group)
            self.assertIn(pending["id"], self.hub._decision_handlers)
            self.assertEqual(len(self.runner._running), 2)
            self.assertEqual(self.runner.mcp_env(self.rid, a["id"], a["epoch"]), token)
            self.assertEqual(len(self.mcp(a, "peers")["peers"]), 2)
        self.hub.toggle_demo(True)
        self.assertFalse(self.runner._running or self.runner._blind or broker._tokens)
        self.assertNotIn(pending["id"], self.hub._decision_handlers)
        self.hub.toggle_demo(False)
        room = self.state()["room"]
        self.assertEqual((room["status"], room["phase"], room["epoch"]), ("paused", "idle", 2))

    def test_close_retries_after_nonblocking_lock_miss(self):
        self.room(READER)
        self.send()
        passed = Event()
        early = self.runner.close

        def close():
            early()
            passed.set()

        with patch.object(self.runner, "close", side_effect=close), ThreadPoolExecutor(max_workers=1) as pool:
            with self.hub.lock:
                future = pool.submit(self.hub.close, timeout=4)
                self.assertTrue(passed.wait(2))
                self.assertTrue(self.runner._running)
            future.result(timeout=6)
        self.assertFalse(self.runner._running)
        store = StateStore(self.hub.data)
        self.addCleanup(store.close)
        with store.transaction() as db:
            room = rooms.get_room(db, self.rid)
            self.assertEqual((room["status"], room["phase"], room["epoch"]), ("paused", "idle", 2))
            self.assertEqual(rooms.list_seats(db, self.rid)[0]["status"], "idle")

    def test_cold_start_pauses_orphans_and_retries_failed_reconciliation(self):
        root = self.root / "cold"
        store = StateStore(root)
        try:
            with store.transaction() as db:
                for phase in ("running", "blind_collect", "synthesizing", "idle"):
                    mode = "divide" if phase == "running" else "independent"
                    rooms.create_room(db, phase, mode, room_id=phase)
                    if phase == "idle":
                        continue
                    seat = rooms.add_seat(db, phase, **READER)
                    task = rooms.create_task(db, phase, title="Interrupted")
                    rooms.claim_task(db, phase, task["id"], seat["id"], expected_room_epoch=1, expected_seat_epoch=1)
                    rooms.seat_set_status(db, phase, seat["id"], "busy")
                    db.execute("UPDATE rooms SET phase=? WHERE id=?", (phase, phase))
        finally:
            store.close()
        hub = Gateway(data_dir=root, demo=True, local_node=EmbeddedNode(self.app))
        self.addCleanup(hub.close)
        with patch.object(rooms, "_pause", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                hub.toggle_demo(False)
        self.assertTrue(hub.demo_mode)
        self.assertIsNone(hub.store)
        self.assertIsNone(hub.log.store)
        hub.toggle_demo(False)
        with hub.store.transaction() as db:
            for phase in ("running", "blind_collect", "synthesizing"):
                room = rooms.get_room(db, phase)
                self.assertEqual((room["status"], room["phase"], room["epoch"]), ("paused", "idle", 2))
                self.assertEqual(rooms.list_seats(db, phase)[0]["status"], "idle")
                task, = rooms.list_tasks(db, phase)
                self.assertEqual((task["status"], task["owner_seat_id"]), ("open", None))
            self.assertEqual(rooms.get_room(db, "idle")["status"], "active")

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
        for query in ("?limit=9&limit=8", "?status=deleted", "?limit=NaN", "?bogus=x"):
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

    def test_canonical_fence_and_evidence_positive_contract(self):
        self.room(READER)
        prompt = dict(request_id="canon", title="ExitPlanMode", summary="Sensitive detail")

        def early(*args):
            receipt = self.start(*args)
            call = self.calls[-1]
            self.publish(call, "turn.approval_required", filtered=True, **prompt)
            self.hub._publish(dict(
                type="turn.approval_required", ts=utc_now(), node_id="local", adapter_id="codex",
                seq=next(self.seq), thread_id=receipt["thread_id"],
                payload=dict(turnId=receipt["turn_id"], **prompt)), demo=False)
            bucket, = self.runner._early_prompts
            self.assertEqual(len(self.runner._early_prompts[bucket]), 1)
            entry, = self.runner._early_prompts[bucket].values()
            self.assertEqual(len(entry), 3)
            self.assertFalse(any(isinstance(part, dict) for part in entry))
            return receipt

        self.app.start_turn.side_effect = early
        self.send()
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["source"], item["filtered"], item["summary"]), ("room", True, "[redacted]"))
        self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 403)
        self.app.answer_approval.side_effect = [AdapterError(409, "thread_busy", "Retry"), {"ok": True}]
        retry = self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "decline"}, 409)
        self.assertEqual((retry["error"], retry["status"]), ("thread_busy", "pending"))
        done = self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "decline"})
        self.assertEqual(done["status"], "declined")
        self.assertEqual(self.app.answer_approval.call_count, 2)

    def test_fence_lattice_monotonicity_and_concurrent_release_safety(self):
        from hyperade_hub_gateway.inbox_service import turn_evidence
        from hyperade_hub_gateway.room_runner import _FENCE_ALIAS, _FENCE_ALL, _FENCE_NONE

        bad = (
            dict(epoch=True), dict(epoch=1.0), dict(epoch=None), dict(turn_seq=False),
            dict(room_epoch="1"), dict(seat_epoch=1.5), dict(turn_id=""), dict(turn_id="  "),
            dict(turn_id=False), dict(turn_id="a", turnId="b"), dict(turn_id="a", turnId=None),
            dict(node_instance_id=None), dict(node_generation=0), dict(node_generation=None),
        )
        for sample in bad:
            self.assertIsNone(turn_evidence(sample), sample)
        self.assertIsNone(turn_evidence({"epoch": 2}, turn_count=1))
        self.assertEqual(turn_evidence({"turn_id": "t1"}), turn_evidence({"turnId": "t1"}))

        a, b, x = "lat-a", "lat-b", "lat-x"
        prompt = dict(request_id="late", title="Edit", summary="Private", options=[{"name": "Choice"}])
        mid_fences = {}
        mapped_entries = [dict(request_id="mapped", title="Old", turn_seq=200 + i) for i in range(8)]

        def overflow(call):
            a_detail = dict(call[1], id=a, messages=[], pending_approvals=mapped_entries)
            self.app.get_thread.side_effect = lambda *_, d=a_detail: d
            self.api("GET", "/api/nodes/local/agents/codex/threads/" + a)
            self.publish((call[0], dict(call[1], thread_id=a)), "turn.approval_required",
                         filtered=True, request_id="mapped", title="Edit")
            mid_fences.update({(t.seat["thread_id"] or "new"): t._fence for t in self.runner._running.values()})
            # Second real unmapped overflow on x hits the alias-fence branch while a is already _FENCE_ALL.
            self.publish(call, "turn.approval_required", filtered=True, **prompt)

        _, peer, _ = self._concurrent_at_capacity(8, a, b, x, overflow)
        self.assertEqual(mid_fences, {a: _FENCE_ALL, b: _FENCE_NONE, "new": _FENCE_ALL})
        turn_a = next(t for t in self.runner._running.values() if a in t.aliases)
        turn = next(t for t in self.runner._running.values() if b in t.aliases)
        turn_c = next(t for t in self.runner._running.values() if t not in (turn_a, turn))
        self.assertEqual((turn_a._fence, turn_a.prompt_overflow, turn_a.alias_overflow), (_FENCE_ALL, True, False))
        self.assertEqual((turn_c._fence, turn_c.prompt_overflow, turn_c.alias_overflow), (_FENCE_ALL, True, False))
        self.assertEqual((turn._fence, turn.prompt_overflow, turn.alias_overflow), (_FENCE_ALIAS, False, True))
        turn.remember(b)
        self.assertEqual((turn._fence, turn.prompt_overflow, turn.alias_overflow), (_FENCE_ALIAS, False, True))
        with self.hub.store.transaction() as db:
            run = db.execute(
                """SELECT t.id AS task_id, c.turn_id, r.request_id AS dispatch_id FROM tasks t
                   JOIN task_runs c ON c.task_id=t.id LEFT JOIN task_receipts r ON r.task_id=t.id
                   WHERE t.thread_id=?""", (b,),
            ).fetchone()
        with self.hub.lock:
            for invalid in ({"turn_id": None}, {"turn_id": ""}):
                with self.assertRaises(rooms.StaleEpoch):
                    self.runner.decision_turn(("local", "codex", b), "", run, invalid)

        self.publish(peer, "turn.approval_required", **prompt)
        item, = (i for i in self.hub.list_inbox({})["items"] if i["thread_id"] == b)
        entered, release = Event(), Event()
        native = ({}, dict(peer[1], thread_id=x))

        def blocked_decline(*_):
            self.publish(native, "thread.updated", initial_thread_id=b)
            entered.set()
            self.assertTrue(release.wait(5))
            raise AdapterError(409, "thread_busy", "Retry later")

        with patch.object(self.app, "answer_approval", side_effect=blocked_decline) as attempt:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first_call = pool.submit(
                    self.api, "POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "decline"}, 409)
                try:
                    self.assertTrue(entered.wait(3))
                    second_call = self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 409)
                    self.assertEqual(
                        (second_call["error"], second_call["in_progress"], second_call["already_settled"], second_call["status"]),
                        ("approval_in_progress", True, False, "resolving"),
                    )
                finally:
                    release.set()
                retry = first_call.result(timeout=5)
            attempt.assert_called_once()
        self.assertEqual((retry["error"], retry["status"]), ("thread_busy", "pending"))
        self.assertEqual((turn._fence, turn.prompt_overflow, turn.alias_overflow), (_FENCE_ALL, True, False))
        self.assertNotEqual((turn.prompt_overflow, turn.alias_overflow), (True, True))
        blocked = self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "accept"}, 403)
        self.assertEqual(blocked["error"], "filtered_decision_blocked")
        self.app.answer_approval.return_value = {"ok": True}
        self.assertEqual(
            self.api("POST", "/api/inbox/" + item["id"] + "/resolve", {"decision": "decline"})["status"],
            "declined",
        )
        self.app.answer_approval.assert_called_once_with("codex", b, "late", "decline")

    def test_turn_two_completed_with_stale_inbox_epoch_one_finishes_room(self):
        self.room(READER)
        self.send("First")
        first = self.calls[-1]
        self.finish(first, "done-1")
        self.send("Second")
        second = self.calls[-1]
        self.assertEqual(second[1]["thread_id"], first[1]["thread_id"])
        turn, = self.runner._running.values()
        # Approval evidence on turn 2 must still reject mismatched inbox epoch=1.
        self.assertFalse(turn.matches_receipt({"turn_id": second[1]["turn_id"], "epoch": 1}))
        with self.hub.store.transaction() as db:
            run = db.execute(
                """SELECT t.id AS task_id, c.turn_id, r.request_id AS dispatch_id FROM tasks t
                   JOIN task_runs c ON c.task_id=t.id LEFT JOIN task_receipts r ON r.task_id=t.id
                   WHERE t.thread_id=?""", (second[1]["thread_id"],),
            ).fetchone()
        with self.hub.lock, self.assertRaises(rooms.StaleEpoch):
            self.runner.decision_turn(("local", "codex", second[1]["thread_id"]), "", run, {"epoch": 1})
        # Non-approval terminal event carrying legacy epoch=1 must still complete turn 2.
        self.finish(second, "done-2", epoch=1, turn_seq=second[1]["turn_seq"],
                    node_instance_id=second[1]["node_instance_id"])
        state = self.state()
        self.assertEqual((state["room"]["phase"], state["seats"][0]["status"]), ("idle", "idle"))
        self.assertEqual(self.messages()[0]["body"], "done-2")
        self.send("Third")
        self.assertEqual(len(self.calls), 3)
        # Live turn.approval_required carrying mismatched inbox epoch=1 is still dropped from inbox.
        self.publish(self.calls[-1], "turn.approval_required", request_id="stale-ep", title="Edit", epoch=1)
        self.assertFalse(self.hub.list_inbox({})["items"])

    def test_turn_two_delta_with_stale_inbox_epoch_one_preserves_answer(self):
        self.room(READER)
        self.send("First")
        first = self.calls[-1]
        self.finish(first, "done-1")
        self.send("Second")
        second = self.calls[-1]
        self.assertEqual(second[1]["thread_id"], first[1]["thread_id"])
        self.publish(second, "turn.delta", delta="SecondTurnAnswer", epoch=1,
                     turn_seq=second[1]["turn_seq"], node_instance_id=second[1]["node_instance_id"])
        self.publish(second, "turn.completed", epoch=1,
                     turn_seq=second[1]["turn_seq"], node_instance_id=second[1]["node_instance_id"])
        self.drain()
        state = self.state()
        self.assertEqual((state["room"]["phase"], state["seats"][0]["status"]), ("idle", "idle"))
        self.assertEqual(self.messages()[0]["body"], "SecondTurnAnswer")
        self.send("Third")
        self.assertEqual(len(self.calls), 3)

    def test_normal_prompt_and_alias_fidelity(self):
        self.room(READER)
        self.send()
        call, = self.calls
        summary = "Update auth module docs and check config keys"
        options = [{"optionId": "once", "kind": "allow_once", "name": "Run once"}]
        self.publish(call, "turn.approval_required", request_id="normal", title="Edit",
                     summary=summary, options=options, node_generation="", turn_seq=call[1]["turn_seq"])
        item, = self.hub.list_inbox({})["items"]
        self.assertEqual((item["filtered"], item["title"], item["summary"], item["options"]),
                         (False, "Edit", summary, options))
        alias = "project-alpha/feature-1"
        self.publish(({}, dict(call[1], thread_id=alias)), "thread.updated",
                     initial_thread_id=call[1]["thread_id"], node_generation="")
        self.app.answer_approval.return_value = {"ok": True}
        result = self.api("POST", "/api/inbox/" + item["id"] + "/resolve",
                          {"decision": "accept", "answer": {"optionId": "once"}})
        self.assertEqual(result["status"], "accepted")
        self.app.answer_approval.assert_called_once_with("codex", alias, "normal", {"optionId": "once"})


if __name__ == "__main__":
    unittest.main()
