import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event, Thread
from time import monotonic, sleep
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
        self.notifications, self.history = [], []
        self.delta, self.completion_details, self.reply_override = "Hi", {}, None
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
                elif method == "model/list":
                    result = {"data": [{"id": "catalog-model", "model": "wire-model",
                                        "displayName": "Live test model", "isDefault": True,
                                        "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
                                        "defaultReasoningEffort": "high"}]}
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
                        *self.history, {"type": "agentMessage", "text": "Hi"},
                    ]}], "nextCursor": None}
                elif method == "thread/start":
                    tid = f"thread-{len(self.threads)}"
                    self.threads[tid] = self.thread(tid)
                    result = {"thread": self.threads[tid]}
                elif method == "turn/start":
                    if self.drop:
                        self.drop = False
                        return  # Accepted frame with lost receipt.
                    if self.reply_override is not None:
                        send(id=request, result=self.reply_override)
                        continue
                    tid = p["threadId"]
                    turn = {"id": f"turn-{request}", "status": "inProgress"}
                    send(method="turn/started", params={"threadId": tid, "turn": turn})
                    for name, fields in self.notifications:
                        send(method=name, params={"threadId": tid, "turnId": turn["id"], **fields})
                    send(method="item/agentMessage/delta",
                         params={"threadId": tid, "turnId": turn["id"], "delta": self.delta})
                    for i, (approval, wire_id) in enumerate(zip(self.approvals, (17, "18", 19))):
                        prompt = {
                            "item/commandExecution/requestApproval": {"command": "run tests"},
                            "item/fileChange/requestApproval": {"reason": "Update file"},
                            "item/tool/requestUserInput": {"questions": [{"id": "answer", "question": "Continue?"}]},
                        }[approval]
                        send(id=wire_id, method=approval,
                             params=dict(prompt, threadId=tid, turnId=turn["id"], itemId=str(i)))
                    if not self.hold:
                        send(method="turn/completed", params={
                            "threadId": tid, "turn": dict(turn, status="completed", items=self.history),
                            **self.completion_details,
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
        adapter = CodexAdapter(exe=str(Path(sys.executable).resolve()), codex_home=self.home, spawn=self.fake.spawn, timeout=2)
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
            "clientInfo": {"name": "hyperade", "version": "0.5.0"},
            "capabilities": {"experimentalApi": True},
        }})
        self.assertEqual(adapter.list_workspaces()[0]["id"], "project")

    def test_three_approvals_round_trip_steer_and_stop(self):
        adapter = self.make_adapter()
        self.assertEqual(adapter.health()["steer_mode"], "native")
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
        self.assertEqual(calls["turn/steer"]["input"], [{"type": "text", "text": "focus"}])
        self.assertEqual(calls["turn/interrupt"], {"threadId": tid, "turnId": turn})
        self.assertFalse(adapter.get_thread(tid)["running"])
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        self.assertEqual(sum(e.type == "turn.started" for e in events), 1)
        self.assertEqual(sum(e.type == "turn.approval_required" for e in events), 3)

    def test_filtered_approvals_are_deny_only_even_after_event_truncation(self):
        adapter = self.make_adapter()
        conn, tid = adapter._connection(), "saved-1"
        ask, run = "item/tool/requestUserInput", "item/commandExecution/requestApproval"
        question = {"id": "q", "question": "Enter value", "isSecret": True}
        large = "x" * (252 << 10)
        for wire_id, (method, fields, deny, expected) in enumerate((
            (ask, {"questions": [question]}, "decline", {"answers": {"q": {"answers": []}}}),
            (ask, {"padding": large, "questions": [question]}, "cancel", {"answers": {}}),
            (ask, {"questions": [{"id": "q"}]}, "cancel", {"answers": {"q": {"answers": []}}}),
            (run, {"command": large}, "decline", {"decision": "decline"}),
            (run, {"command": ["tool", "--token", "fixture"]}, "cancel", {"decision": "cancel"}),
            (run, {}, "decline", {"decision": "decline"}),
        )):
            with self.subTest(wire_id=wire_id), patch.object(conn, "send") as send:
                since = adapter.events.latest_seq()
                adapter._message(conn, dict(id=wire_id, method=method, params=dict(fields, threadId=tid)))
                event, = self._contract_events(adapter, since, 1, lambda e: e.type == "turn.approval_required")
                prompt = event.payload
                self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [prompt])
                self.assertTrue(prompt["filtered"])
                if large in fields.values():
                    self.assertTrue(prompt["truncated"])
                    self.assertNotIn(large, json.dumps(prompt))
                    if method == ask:
                        self.assertTrue(prompt["has_secret"])
                        self.assertNotIn("questions", prompt)
                for decision in ("accept", {"q": {"answers": ["yes"]}}, {}):
                    with self.assertRaises(AdapterError) as error:
                        adapter.answer_approval(tid, prompt["request_id"], decision)
                    self.assertEqual((error.exception.status, error.exception.code),
                                     (403, "filtered_decision_blocked"))
                send.assert_not_called()
                adapter.answer_approval(tid, prompt["request_id"], deny)
                send.assert_called_once_with({"id": wire_id, "result": expected})
                self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [])

    def test_model_catalog_returns_fallback_without_launch_then_uses_cache(self):
        adapter = self.make_adapter()
        self.assertEqual(adapter.list_models()["efforts"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(self.fake.argv, [])
        adapter.list_threads()
        deadline = monotonic() + 2
        while adapter.list_models()["default_model"] != "wire-model" and monotonic() < deadline:
            sleep(0.005)
        self.assertEqual(adapter.list_models(), {
            "models": [{"id": "wire-model", "label": "Live test model", "efforts": ["high"], "default_effort": "high"}],
            "default_model": "wire-model", "efforts": ["high"], "default_effort": "high",
        })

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

    def test_malformed_turn_receipt_fails_cleanly_and_is_not_replayed(self):
        adapter = self.make_adapter()
        for i, result in enumerate(({}, {"turn": []}, {"turn": {"id": []}},
                                    {"turn": {"id": "turn-1", "status": {}}})):
            with self.subTest(result=result):
                self.fake.reply_override = result
                req = TurnRequest("only once", request_id=f"malformed-{i}")
                for _ in range(2):
                    with self.assertRaises(AdapterError) as error:
                        adapter.start_turn(req)
                    self.assertEqual((error.exception.status, error.exception.code), (502, "protocol_error"))
        self.assertEqual(sum(m.get("method") == "turn/start" for m in self.fake.received), 4)
        self.assertEqual(adapter.events.latest_seq(), 0)

    def test_short_turn_write_is_cached_as_failure_and_workers_close_pipes(self):
        adapter = self.make_adapter()
        conn = adapter._connection()
        pipe = conn.proc.stdin
        original = pipe.write

        def short_write(wire):
            return 0 if b'"turn/start"' in wire else original(wire)

        req = TurnRequest("only once", request_id="short-write")
        with patch.object(pipe, "write", side_effect=short_write) as write:
            for _ in range(2):
                with self.assertRaises(AdapterError) as error:
                    adapter.start_turn(req)
                self.assertEqual(error.exception.code, "disconnected")
            self.assertEqual(sum(b'"turn/start"' in args.args[0] for args in write.call_args_list), 1)
        for worker in conn.workers:
            worker.join(timeout=2)
        self.assertTrue(all(p.closed for p in (pipe, conn.proc.stdout, conn.proc.stderr)))

    def test_close_racing_valid_receipt_keeps_receipt_without_replaying(self):
        adapter = self.make_adapter()
        conn, ready, release = adapter._connection(), Event(), Event()
        original = conn.call
        req = TurnRequest("only once", request_id="close-race")

        def gated_call(method, params):
            reply = original(method, params)
            if method == "turn/start":
                ready.set()
                if not release.wait(5):
                    self.fail("Timed out waiting for adapter close")
            return reply

        with patch.object(conn, "call", side_effect=gated_call), ThreadPoolExecutor(1) as pool:
            task = pool.submit(adapter.start_turn, req)
            try:
                self.assertTrue(ready.wait(5))
                adapter.close()
            finally:
                release.set()
            self.assertEqual(adapter.start_turn(req), task.result(timeout=5))
        self.assertEqual(sum(m.get("method") == "turn/start" for m in self.fake.received), 1)

    def test_structured_items_and_thread_history(self):
        adapter = self.make_adapter()
        reasoning = {"id": "r", "type": "reasoning", "summary": ["checking"]}
        command = {"id": "c", "type": "commandExecution", "command": "test --token hidden-input"}
        done = dict(command, status="completed", exitCode=0, durationMs=25,
                    aggregatedOutput="Authorization: Bearer hidden-output\n" + "雪" * 30000)
        patch = {"id": "p", "type": "fileChange", "status": "completed", "changes": [
            {"path": "old.py", "kind": {"type": "update", "move_path": "new.py"}},
        ]}
        self.fake.history = [reasoning, done, patch]
        self.fake.notifications = [
            ("item/reasoning/summaryTextDelta", {"itemId": "r", "delta": "checking"}),
            ("item/completed", {"item": reasoning}),
            ("item/started", {"item": command}), ("item/completed", {"item": done}),
            ("item/completed", {"item": patch}),
        ]
        receipt = adapter.start_turn(TurnRequest("report"))
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        payloads = [e.payload for e in events if e.type == "turn.block"]
        self.assertTrue(all(p["turn_id"] == receipt["turn_id"] for p in payloads))
        self.assertEqual([p["op"] for p in payloads], ["append", "upsert", "upsert", "append", "append"])
        thought, start, tool, change, answer = [p["block"] for p in payloads]
        self.assertEqual(thought, {"kind": "thinking", "text": "checking"})
        self.assertEqual((start["call_id"], start["status"]), ("c", "running"))
        self.assertEqual((tool["call_id"], tool["status"], tool["duration_ms"]), ("c", "ok", 25))
        self.assertEqual(change, {"kind": "file_change", "path": "new.py", "status": "R"})
        self.assertTrue(tool["truncated"])
        self.assertIn("[REDACTED]", tool["output"])
        self.assertLessEqual(len(tool["output"].encode()), 64 << 10)
        self.assertNotIn("hidden-", str(events))
        message = adapter.get_thread(receipt["thread_id"])["messages"][-1]
        self.assertEqual(message["text"], "Hi")
        self.assertEqual(message["blocks"], [thought, tool, change, answer])

    def test_redaction_precedes_the_output_delta_byte_cap(self):
        adapter = self.make_adapter()
        prefix = "x" * (65536 - len("https://user:hidden"))
        self.fake.notifications = [
            ("item/commandExecution/outputDelta", {"itemId": "c", "delta": prefix + "https://user:hidden"}),
            ("item/commandExecution/outputDelta", {"itemId": "c", "delta": "-password@example.test/path\n"}),
            ("item/completed", {"item": {"id": "c", "type": "commandExecution"}}),
            ("item/commandExecution/outputDelta", {"itemId": "d", "delta": "ok\nhttps://user:hidden" + "x" * (256 << 10)}),
            ("item/commandExecution/outputDelta", {"itemId": "d", "delta": "@example.test/"}),
            ("item/completed", {"item": {"id": "d", "type": "commandExecution"}}),
        ]
        adapter.start_turn(TurnRequest("report"))
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        self.assertNotIn("hidden", str(events))
        first, second = [e.payload["block"] for e in events if e.type == "turn.block" and e.payload["op"] == "upsert"]
        self.assertEqual(len(first["output"].encode()), 65536)
        self.assertTrue(first["truncated"] and second["truncated"])
        self.assertEqual(second["output"], "ok")

    def test_malformed_terminal_items_do_not_strand_the_turn(self):
        adapter = self.make_adapter()
        self.fake.history = [
            {"id": "bad", "type": "fileChange", "status": "completed", "changes": [None]},
            {"id": [], "type": "commandExecution", "aggregatedOutput": "hidden-output"},
            {"id": "ok", "type": "reasoning", "summary": ["checked"]},
        ]
        receipt = adapter.start_turn(TurnRequest("check"))
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        self.assertEqual([e.payload["turn_id"] for e in events if e.type == "turn.completed"], [receipt["turn_id"]])
        self.assertNotIn("hidden-output", str(events))
        self.assertIn("checked", str(events))
        self.assertNotIn(receipt["thread_id"], adapter.active)
        self.assertEqual(adapter.get_thread(receipt["thread_id"])["messages"][-1]["text"], "Hi")

    def test_tool_only_reply_has_a_plain_summary_not_an_empty_bubble(self):
        adapter = self.make_adapter()
        self.fake.history = [{"id": "tool", "type": "commandExecution", "aggregatedOutput": "internal"},
                             {"id": "next", "type": "userMessage", "content": [{"type": "text", "text": "again"}]},
                             {"id": "empty", "type": "agentMessage", "text": ""}]
        rows = adapter.get_thread("saved-1")["messages"]
        self.assertEqual([row["text"] for row in rows], ["Hello", "tool call × 1", "again", "Hi"])
        self.assertEqual(rows[1]["blocks"][0]["output"], "internal")

    def test_final_projection_failure_still_completes_once(self):
        adapter = self.make_adapter()
        self.fake.history = [{"id": "bad", "type": "reasoning"}]
        with patch("hyperade_adapter_codex._projection.Items.item", side_effect=RuntimeError("bad item")):
            receipt = adapter.start_turn(TurnRequest("check"))
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        terminals = [e for e in events if e.type in ("turn.completed", "turn.failed")]
        self.assertEqual([(e.type, e.payload["turn_id"]) for e in terminals], [("turn.completed", receipt["turn_id"])])

    def test_file_changes_need_confirmed_success(self):
        adapter = self.make_adapter()
        self.fake.history = [{"id": state, "type": "fileChange", "status": state,
                              "changes": [{"path": state, "kind": "add"}]}
                             for state in ("inProgress", "failed", "declined", "cancelled", "completed")]
        receipt = adapter.start_turn(TurnRequest("edit"))
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        changes = [e.payload["block"] for e in events if e.type == "turn.block" and e.payload["block"]["kind"] == "file_change"]
        self.assertEqual(changes, [{"kind": "file_change", "path": "completed", "status": "A"}])
        self.assertEqual(adapter.get_thread(receipt["thread_id"])["messages"][-1]["blocks"][0], changes[0])

    def test_split_tool_output_and_message_budget(self):
        adapter = self.make_adapter()
        self.fake.notifications = [
            ("item/commandExecution/outputDelta", {"itemId": "c", "delta": "pass"}),
            ("item/commandExecution/outputDelta", {"itemId": "c", "delta": "word=hidden-output\nok"}),
            ("item/completed", {"item": {"id": "c", "type": "commandExecution", "exitCode": 1}}),
        ]
        self.fake.history = [{"id": str(n), "type": "mcpToolCall", "tool": "read",
                              "result": {"content": [{"type": "text", "text": "x" * 65537}]}} for n in range(6)]
        receipt = adapter.start_turn(TurnRequest("large tools"))
        event, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.block")
        self.assertEqual(event.payload["block"]["status"], "error")
        self.assertEqual(event.payload["block"]["output"], "[REDACTED]\nok")
        message = adapter.get_thread(receipt["thread_id"])["messages"][-1]
        self.assertEqual(message["text"], "Hi")
        self.assertLessEqual(len(json.dumps(message["blocks"]).encode()), 256 << 10)
        self.assertTrue(message["blocks"][0]["truncated"])

    def test_sse_budget_preserves_unicode_delta_and_summarizes_large_completion(self):
        adapter = self.make_adapter()
        self.fake.delta = "\U0001f680\x00\n\"\\ " * 24_000
        self.fake.completion_details = {"opaque": "x" * ((4 << 20) - 4096)}
        receipt = adapter.start_turn(TurnRequest("large reply"))
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        deltas = [e for e in events if e.type == "turn.delta"]
        self.assertGreater(len(deltas), 1)
        self.assertEqual("".join(e.payload["delta"] for e in deltas), self.fake.delta)
        completed, = [e for e in events if e.type == "turn.completed"]
        self.assertEqual(completed.payload["turn_id"], receipt["turn_id"])
        self.assertTrue(completed.payload["truncated"])
        self.assertNotIn("opaque", completed.payload)
        for event in events:
            data = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            frame = b"id: %d\ndata: %s\n\n" % (event.seq, data)
            self.assertLessEqual(len(frame), (32 if event.type == "turn.delta" else 256) << 10)

    @unittest.skipUnless(os.name == "nt", "Windows launcher discovery")
    def test_windows_discovery_uses_only_fully_qualified_path_entries(self):
        self.make_adapter()
        trusted = self.home / "trusted"
        trusted.mkdir()
        for directory in (self.home, trusted):
            (directory / "codex.exe").touch()
        cwd = os.getcwd()
        try:
            os.chdir(self.home)
            with patch.dict(os.environ, {"PATH": f".;trusted;{self.home}", "PATHEXT": ".EXE",
                                         "LOCALAPPDATA": str(self.home), "APPDATA": str(self.home)}):
                self.assertIsNone(CodexAdapter().exe)
                self.assertIsNone(CodexAdapter(exe="codex.exe").exe)
                self.assertEqual(Path(CodexAdapter(exe=self.home / "codex.exe").exe), self.home / "codex.exe")
                with patch.dict(os.environ, {"PATH": f".;trusted;{trusted}"}):
                    self.assertEqual(Path(CodexAdapter().exe), trusted / "codex.exe")
        finally:
            os.chdir(cwd)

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

    def test_identifier_only_file_change_and_option_prompts_are_blocked(self):
        from hyperade_adapter_codex.approvals import has_prompt_content, require_reviewable
        for prompt in (
            {"method": "item/fileChange/requestApproval", "itemId": "i", "tool_call": {"toolCallId": "i"}},
            {"method": "item/fileChange/requestApproval", "questions": [{"question": "Continue?"}]},
            {"method": "item/fileChange/requestApproval", "options": [{"optionId": "a", "name": "Allow"}]},
            {"tool_call": {"toolCallId": "i"}},
            {"options": [{"optionId": "x"}]},
            {"options": [{"optionId": "x", "name": "   "}]},
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(has_prompt_content(prompt))
                with self.assertRaises(AdapterError) as exc:
                    require_reviewable(prompt)
                self.assertEqual((exc.exception.status, exc.exception.code), (403, "filtered_decision_blocked"))
        for ok in (
            {"method": "item/fileChange/requestApproval", "reason": "Update config"},
            {"method": "item/fileChange/requestApproval", "grantRoot": "/repo"},
            {"options": [{"optionId": "a", "kind": "allow_once"}]},
            {"tool_call": {"toolCallId": "i", "title": "Write report.md"}},
        ):
            with self.subTest(ok=ok):
                self.assertTrue(has_prompt_content(ok))
