import json
import os
import sys
import tempfile
import unittest
from itertools import islice
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event, Thread
from unittest.mock import patch

from hyperade_adapter_base import AdapterContractMixin, AdapterError, TurnRequest
from hyperade_adapter_codex import CodexAdapter


def pipe():
    read, write = os.pipe()
    return os.fdopen(read, "rb"), os.fdopen(write, "wb")


class PipeProcess:
    def __init__(self, handler):
        source, self.stdin = pipe()
        self.stdout, output = pipe()
        self.stderr, stderr = pipe()
        self.done = Event()

        def run():
            with source, output, stderr:
                try:
                    handler(source, output, stderr)
                except OSError:
                    pass
                finally:
                    self.done.set()

        Thread(target=run, daemon=True).start()

    def poll(self):
        return 0 if self.done.is_set() else None

    def terminate(self):
        self.stdin.close()

    kill = terminate

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise TimeoutExpired("fake codex", timeout)
        return 0


class FakeCodex:
    def __init__(self, workspace):
        self.argv, self.received, self.threads = [], [], {}
        self.workspace = workspace
        self.hold = self.drop = self.reject_flags = False
        self.approvals = ()
        for tid in ("saved-1", "saved-2"):
            self.threads[tid] = self.thread(tid)

    def thread(self, tid):
        return {"id": tid, "cwd": self.workspace, "name": f"Chat {tid}",
                "updatedAt": 1700000000, "preview": "Example", "status": {"type": "idle"}}

    def spawn(self, argv, **kwargs):
        self.argv.append(argv)

        def handler(source, output, stderr):
            if self.reject_flags and "--enable" in argv:
                stderr.write(b"error: unexpected argument '--enable' found\n")
                stderr.flush()
                return

            def send(**message):
                output.write(json.dumps(message).encode() + b"\n")
                output.flush()

            for line in source:
                msg = json.loads(line)
                self.received.append(msg)
                method, p, request = msg.get("method"), msg.get("params", {}), msg.get("id")
                if method in ("initialized", None):
                    continue
                result = {}
                if method == "initialize":
                    result = {"userAgent": "fake"}
                elif method == "project/list":
                    result = {"projects": [{"id": "project", "path": self.workspace}]}
                elif method == "thread/list":
                    start = int(p.get("cursor") or 0)
                    end = start + p["limit"]
                    result = {"data": list(self.threads.values())[start:end],
                              "nextCursor": str(end) if end < len(self.threads) else None}
                elif method in ("thread/read", "thread/resume"):
                    if p["threadId"] not in self.threads:
                        send(id=request, error={"code": -32600, "message": "thread not found"})
                        continue
                    result = {"thread": self.threads[p["threadId"]]}
                elif method == "thread/turns/list":
                    result = {"data": [{"id": "saved-turn", "items": [
                        {"type": "userMessage", "content": [{"type": "text", "text": "Hello"}]},
                        {"type": "agentMessage", "text": "Hi"},
                    ]}], "nextCursor": None}
                elif method == "thread/start":
                    tid = f"thread-{len(self.threads)}"
                    self.threads[tid] = self.thread(tid)
                    result = {"thread": self.threads[tid]}
                elif method == "turn/start":
                    if self.drop:
                        self.drop = False
                        return  # Accepted frame with lost receipt.
                    tid = p["threadId"]
                    turn = {"id": f"turn-{request}", "status": "inProgress"}
                    send(method="turn/started", params={"threadId": tid, "turn": turn})
                    send(method="item/agentMessage/delta",
                         params={"threadId": tid, "turnId": turn["id"], "delta": "Hi"})
                    for i, (approval, wire_id) in enumerate(zip(self.approvals, (17, "18", 19))):
                        send(id=wire_id, method=approval, params={
                            "threadId": tid, "turnId": turn["id"], "itemId": str(i),
                            **({"questions": [{"id": "answer"}]} if i == 2 else {}),
                        })
                    if not self.hold:
                        send(method="turn/completed", params={
                            "threadId": tid, "turn": dict(turn, status="completed"),
                        })
                    result = {"turn": turn}
                elif method == "turn/steer":
                    result = {"turnId": p["expectedTurnId"]}
                elif method == "turn/interrupt":
                    send(method="turn/completed", params={"threadId": p["threadId"],
                         "turn": {"id": p["turnId"], "status": "interrupted"}})
                else:
                    send(id=request, error={"code": -32601, "message": "method not found"})
                    continue
                send(id=request, result=result)

        return PipeProcess(handler)


class CodexTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.fake = FakeCodex(str(self.home))
        (self.home / ".codex-global-state.json").write_text(
            json.dumps({"local-projects": [str(self.home)]}), encoding="utf-8")
        adapter = CodexAdapter(exe=sys.executable, codex_home=self.home, spawn=self.fake.spawn, timeout=2)
        self.addCleanup(adapter.close)
        return adapter

    def test_lazy_health_workspace_and_fallback(self):
        adapter = self.make_adapter()
        self.fake.reject_flags = True
        self.assertTrue(adapter.health()["online"])
        self.assertFalse(adapter.health()["connected"])
        self.assertEqual(self.fake.argv, [])
        name = ".codex-global-state.json"
        original_open, original_stat = Path.open, Path.lstat

        def only_config(fn):
            def checked(path, *args, **kwargs):
                self.assertEqual(path, self.home / name)
                return fn(path, *args, **kwargs)
            return checked

        with patch.object(Path, "open", only_config(original_open)), patch.object(
            Path, "lstat", only_config(original_stat)
        ):
            self.assertEqual(adapter.list_workspaces()[0]["path"], str(self.home))
        adapter.list_threads()
        self.assertTrue(adapter.health()["connected"])
        self.assertEqual(self.fake.argv[0][1:], ["app-server", "--enable",
                         "default_mode_request_user_input", "--disable",
                         "defer_async_user_messaging", "--listen", "stdio://"])
        self.assertEqual(self.fake.argv[1][1:], ["app-server", "--listen", "stdio://"])
        self.assertEqual(self.fake.received[0], {"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "hyperade", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        }})
        self.assertEqual(adapter.list_workspaces()[0]["id"], "project")

    def test_three_approvals_round_trip_steer_and_stop(self):
        adapter = self.make_adapter()
        self.fake.hold = True
        self.fake.approvals = ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                               "item/tool/requestUserInput")
        receipt = adapter.start_turn(TurnRequest("hello", thread_id="saved-1"))
        tid, turn = receipt["thread_id"], receipt["turn_id"]
        pending = adapter.get_thread(tid)["pending_approvals"]
        self.assertEqual(len(pending), 3)
        for item, decision in zip(pending, ("accept", "decline", {"answer": {"answers": ["yes"]}})):
            adapter.answer_approval(tid, item["request_id"], decision)
        with self.assertRaises(AdapterError) as error:
            adapter.answer_approval(tid, pending[0]["request_id"], "accept")
        self.assertEqual(error.exception.status, 404)
        adapter.steer_or_stop(tid, "steer", "focus")
        adapter.steer_or_stop(tid, "stop")
        answers = [(m["id"], m["result"]) for m in self.fake.received if "result" in m]
        self.assertEqual(answers, [(17, {"decision": "accept"}), ("18", {"decision": "decline"}),
                                   (19, {"answers": {"answer": {"answers": ["yes"]}}})])
        calls = {m["method"]: m["params"] for m in self.fake.received if "method" in m}
        self.assertEqual(calls["turn/steer"]["expectedTurnId"], turn)
        self.assertEqual(calls["turn/interrupt"], {"threadId": tid, "turnId": turn})
        self.assertFalse(adapter.get_thread(tid)["running"])
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        self.assertEqual(sum(e.type == "turn.started" for e in events), 1)
        self.assertEqual(sum(e.type == "turn.approval_required" for e in events), 3)

    def test_disconnect_never_replays_uncertain_write(self):
        adapter = self.make_adapter()
        self.fake.drop = True
        req = TurnRequest("send only once", request_id="retry-key")
        for _ in range(2):
            with self.assertRaises(AdapterError) as error:
                adapter.start_turn(req)
            self.assertEqual(error.exception.code, "disconnected")
        self.assertEqual(len(self.fake.argv), 1)
        adapter.list_threads()
        self.assertEqual(len(self.fake.argv), 2)
        self.assertEqual(sum(m.get("method") == "turn/start" for m in self.fake.received), 1)

    def test_stale_approval_cannot_answer_reused_wire_id(self):
        adapter = self.make_adapter()
        self.fake.hold = True
        self.fake.approvals = ("item/commandExecution/requestApproval",)
        first = adapter.start_turn(TurnRequest("first", thread_id="saved-1"))
        tid = first["thread_id"]
        old = adapter.get_thread(tid)["pending_approvals"][0]["request_id"]
        adapter.conn.close()
        adapter.start_turn(TurnRequest("next", thread_id=tid))
        new = adapter.get_thread(tid)["pending_approvals"][0]["request_id"]
        self.assertNotEqual(old, new)
        self.assertTrue(adapter.get_thread(tid)["running"])
        with self.assertRaises(AdapterError) as error:
            adapter.answer_approval(tid, old, "accept")
        self.assertEqual(error.exception.status, 404)
        adapter.answer_approval(tid, new, "decline")
        adapter.get_thread(tid)  # Read barrier for the peer's receipt of the answer.
        self.assertEqual([m["result"] for m in self.fake.received if m.get("id") == 17],
                         [{"decision": "decline"}])

    def test_thread_pages_cached_until_mutation(self):
        adapter = self.make_adapter()
        first = adapter.list_threads(limit=1)
        self.assertTrue(first["has_more"])
        self.assertEqual(adapter.list_threads(limit=1), first)
        other = adapter.list_threads(cursor=first["next_cursor"], limit=1)
        self.assertNotEqual(first["threads"][0]["id"], other["threads"][0]["id"])
        self.assertEqual(sum(m.get("method") == "thread/list" for m in self.fake.received), 2)
        adapter.start_turn(TurnRequest("refresh"))
        adapter.list_threads(limit=1)
        self.assertEqual(sum(m.get("method") == "thread/list" for m in self.fake.received), 3)
