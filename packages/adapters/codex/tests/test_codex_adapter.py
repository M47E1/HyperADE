import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from itertools import islice
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

from hyperade_adapter_base import AdapterContractMixin, AdapterError, RoomMcpLaunch, TurnRequest
from hyperade_adapter_codex import CodexAdapter
from hyperade_adapter_codex._projection import Items, messages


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
        self.projects = {"projects": [{"id": "project", "path": workspace}]}
        self.hold = self.drop = self.reject_flags = False
        self.approvals = ()
        self.notifications, self.history = [], []
        self.delta, self.completion_details, self.reply_override = "Hi", {}, None
        self.missing_message = "thread not found"
        for tid in ("saved-1", "saved-2"):
            self.threads[tid] = self.thread(tid)

    def thread(self, tid):
        return {"id": tid, "cwd": self.workspace, "name": f"Chat {tid}",
                "updatedAt": 1700000000, "preview": "Example", "status": {"type": "idle"}}

    def spawn(self, argv, **kwargs):
        self.argv.append(argv)
        self.env = kwargs.get("env", {})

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
                    result = self.projects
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
                        send(id=request, error={"code": -32600, "message": self.missing_message})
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
    def room_launch(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        private = Path(temp.name).resolve() / ".hyperade-private"
        private.mkdir(mode=0o700)
        return RoomMcpLaunch("127.0.0.1", 12345, str(private / "opaque seat.token"), seat_epoch=2, room_epoch=9)

    def test_room_config_and_owner_only_teardown(self):
        a, b = self.room_launch(), self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold = True
        resident = adapter._connection()
        token = "rmtok-" + "c" * 64
        with patch.dict(os.environ, HYPERADE_ROOM_TOKEN=token), patch.object(adapter, "spawn", wraps=adapter.spawn) as spawn:
            req = TurnRequest("user", request_id="once", room_mcp=a)
            first = adapter.start_turn(req)
            self.assertEqual(adapter.start_turn(req), first)
            second = adapter.start_turn(TurnRequest("two", room_mcp=b))
        self.assertEqual(spawn.call_count, 2)
        homes = []
        for call, launch in zip(spawn.call_args_list, (a, b)):
            argv, env = call.args[0], call.kwargs["env"]
            self.assertIn("--strict-config", argv)
            self.assertNotIn("HYPERADE_ROOM_TOKEN", env)
            home = Path(env["CODEX_HOME"])
            homes.append(home)
            config = (home / "config.toml").read_text("utf-8").splitlines()
            self.assertEqual(config[0], "[mcp_servers.hyperade-room]")
            settings = {key: json.loads(value) for key, value in (line.split(" = ") for line in config[1:])}
            self.assertEqual(settings["args"][7:], list(launch.mcp_args()))
            self.assertTrue(settings["required"])
            self.assertGreaterEqual(settings["tool_timeout_sec"], 160)
            self.assertFalse({"--http", "--allow-spawn"} & set(settings["args"]))
            self.assertNotIn(token, repr((env, argv, config, self.fake.received)))
            self.assertNotIn(launch.token_file, repr((argv, self.fake.received)))
        self.assertNotEqual(*homes)
        self.assertIsNot(adapter.active[first["thread_id"]][0], adapter.active[second["thread_id"]][0])
        adapter.steer_or_stop(first["thread_id"], "steer", "answer")
        adapter.steer_or_stop(first["thread_id"], "stop")
        self.assertFalse(homes[0].exists())
        self.assertTrue(homes[1].exists())
        self.assertTrue(resident.alive)
        self.assertIs(adapter.conn, resident)
        adapter.close()
        self.assertFalse(homes[1].exists() or adapter._rooms)

    def test_live_detail_structured_and_finished_cache_share_projection(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold = True
        token = "rmtok-" + "1b" * 32
        tid = "saved-1"
        self.fake.threads[tid].update(preview="preview:" + token, name="summary:" + launch.token_file)
        tool = dict(type="commandExecution", id="cmd", command="run " + token, aggregatedOutput="ok!" + token[:-1])
        change = dict(type="fileChange", id="files", status="completed",
                      changes=[dict(kind="add", path=launch.token_file), dict(kind="edit", path="src/user.py")])
        self.fake.history = [tool, change]
        self.fake.notifications = [
            ("item/agentMessage/delta", {"delta": "user " + token[:20]}),
            ("item/reasoning/textDelta", {"delta": token[:40], "itemId": "thinking"}),
            ("item/agentMessage/delta", {"delta": token[20:] + " "}),
            ("item/reasoning/textDelta", {"delta": token[40:] + " answer", "itemId": "thinking"}),
            ("item/completed", {"item": change}), ("item/completed", {"item": tool}),
        ]
        self.fake.delta = "answer"
        receipt = adapter.start_turn(TurnRequest("user", thread_id=tid, room_mcp=launch))
        conn, turn = adapter.active[tid]
        self.assertEqual(turn, receipt["turn_id"])
        adapter._message(conn, {"method": "item/commandExecution/requestApproval", "id": 9,
                                "params": dict(threadId=tid, turnId=turn, command=["run", token])})
        detail = adapter.get_thread(tid)
        self.assertEqual(detail["preview"], "preview:[REDACTED]")
        self.assertEqual(detail["title"], "summary:[REDACTED]")
        blocks = detail["messages"][-1]["blocks"]
        self.assertEqual(blocks[0]["summary"], "run [REDACTED]")
        self.assertEqual(blocks[0]["output"], "ok!")
        self.assertEqual([b["path"] for b in blocks if "path" in b], ["[REDACTED]", "src/user.py"])
        approval, = detail["pending_approvals"]
        self.assertEqual(approval["command"], ["run", "[REDACTED]"])
        self.assertTrue(approval["filtered"] and approval["has_secret"])
        self.assertEqual(adapter.get_pending_approval(tid, approval["request_id"]), approval)
        with self.assertRaises(AdapterError):
            adapter.answer_approval(tid, approval["request_id"], "accept")
        adapter._message(conn, {"method": "turn/completed", "params": {
            "threadId": tid, "turn": {"status": "completed", "id": turn}, "summary": token}})
        final = adapter.get_thread(tid)
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        expected = "user [REDACTED] answer"
        self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), expected)
        self.assertEqual(final["preview"], expected)
        self.assertFalse(final["running"] or final["pending_approvals"] or adapter.conn or conn.alive)
        self.assertEqual(adapter.get_thread(tid), final)
        for secret in (token, launch.token_file):
            self.assertNotIn(secret, repr((detail, final, events, adapter._room_threads)))

    def test_room_fast_terminal_and_disconnect_do_not_replay(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.delta = "user\nhttps://example.org/path/?q=answer\nreturn answer"
        req = TurnRequest("go", request_id="first", room_mcp=launch)
        tid = adapter.start_turn(req)["thread_id"]
        self.assertEqual(adapter.get_thread(tid)["preview"], self.fake.delta)
        self.assertFalse(adapter._rooms or adapter.active or adapter.conn)
        self.fake.drop = True
        lost = TurnRequest("next", request_id="lost", thread_id=tid, room_mcp=launch)
        for _ in range(2):
            with self.assertRaises(AdapterError):
                adapter.start_turn(lost)
        self.assertEqual(adapter.get_thread(tid)["preview"], self.fake.delta)
        self.assertEqual(len(self.fake.argv), 2)
        self.assertFalse(adapter.active or adapter._rooms)

    def test_room_bad_receipt_and_spawn_rollback(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.reply_override = {"turn": {"id": "rmtok-" + "b" * 64, "status": "inProgress"}}
        with self.assertRaises(AdapterError):
            adapter.start_turn(TurnRequest("go", room_mcp=launch))
        with patch.object(adapter, "spawn", side_effect=OSError(launch.token_file)), self.assertRaises(AdapterError) as exc:
            adapter.start_turn(TurnRequest("go", room_mcp=launch))
        self.assertNotIn(launch.token_file, str(exc.exception))
        self.assertFalse(adapter.active or adapter._rooms or adapter._room_threads or adapter.events.latest_seq())
        self.assertFalse(list(Path(launch.token_file).parent.iterdir()))

    def test_room_resume_waits_for_retiring_process_transcript(self):
        first, second = self.room_launch(), self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold = True
        tid = adapter.start_turn(TurnRequest("first", room_mcp=first))["thread_id"]
        conn, turn = adapter.active[tid]
        relative = Path("sessions/2026/12/19") / f"rollout-2026-12-19T12-12-12-{tid}.jsonl"
        transcript = conn.room.process.home / relative
        transcript.parent.mkdir(parents=True)
        stopping, release, starting = Event(), Event(), Event()
        terminate = conn.proc.terminate

        def delayed_exit():
            stopping.set()
            try:
                self.assertTrue(release.wait(3))
                transcript.write_bytes(b'{"turn":"first"}\n')
            finally:
                terminate()

        def resume():
            starting.set()
            return adapter.start_turn(TurnRequest("second", thread_id=tid, room_mcp=second))

        terminal = dict(method="turn/completed", params=dict(threadId=tid, turn=dict(id=turn, status="completed")))
        with patch.object(conn.proc, "terminate", delayed_exit), ThreadPoolExecutor(2) as pool:
            closing = pool.submit(adapter._message, conn, terminal)
            try:
                self.assertTrue(stopping.wait(2))
                self.assertFalse(adapter.get_thread(tid)["running"])
                next_turn = pool.submit(resume)
                self.assertTrue(starting.wait(1))
                with self.assertRaises((TimeoutError, FutureTimeoutError)):
                    next_turn.result(0.1)
            finally:
                release.set()
            closing.result(3)
            self.assertEqual(next_turn.result(3)["thread_id"], tid)
        self.assertFalse(transcript.exists())
        new_home = adapter.active[tid][0].room.process.home
        self.assertEqual((new_home / relative).read_bytes(), b'{"turn":"first"}\n')

    def test_room_truncation_before_caps_and_cross_item_fidelity(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        token = "rmtok-" + "3f" * 32
        cut = "x" * 65518
        self.fake.notifications = [
            ("item/agentMessage/delta", dict(itemId="a", delta="user")),
            ("item/agentMessage/delta", dict(itemId="b", delta=" answer " + token[:20])),
            ("item/agentMessage/delta", dict(itemId="c", delta=token[20:])),
            ("item/commandExecution/outputDelta", dict(itemId="cmd", delta=cut + token[:34])),
            ("item/commandExecution/outputDelta", dict(itemId="cmd", delta=token[34:] + "line" * 10)),
            ("item/completed", dict(item={"id": "cmd", "type": "commandExecution", "summary": token})),
        ]
        self.fake.delta = " end!"
        tid = adapter.start_turn(TurnRequest("user", room_mcp=launch))["thread_id"]
        detail = adapter.get_thread(tid)
        self.assertEqual(detail["preview"], "user answer [REDACTED] end!")
        tool, = [b for b in detail["messages"][-1]["blocks"] if b["kind"] == "tool_call"]
        self.assertTrue(tool["truncated"])
        self.assertEqual(tool["summary"], "[REDACTED]")
        self.assertTrue(tool["output"].startswith(cut + "[REDACTED]"))
        self.assertNotIn("rmtok-", repr(detail))

    def room_reply(self, notifications, remaining=(), *, delta=""):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.notifications = notifications
        self.fake.history = list(remaining)
        self.fake.delta = delta
        tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
        detail = adapter.get_thread(tid)
        self.assertFalse(detail["running"])
        self.assertEqual(adapter.get_thread(tid), detail)
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        return detail, events

    def test_room_final_items_redact_before_join_and_preview(self):
        token = "rmtok-" + "5a" * 32
        for cut in (1, 4, 6, 32, len(token) - 1):
            with self.subTest(cut=cut):
                items = [dict(type="agentMessage", id="one", text="user " + token[:cut]),
                         dict(type="agentMessage", id="two", text=token[cut:] + " answer")]
                detail, events = self.room_reply([], items)
                expected = "user [REDACTED] answer"
                self.assertEqual(detail["messages"][-1]["text"], expected)
                self.assertEqual(detail["preview"], expected)
                self.assertNotIn(token, repr((detail, events)))
                self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"),
                                 expected)

    def test_room_pending_characters_stay_with_their_block(self):
        delta = "item/agentMessage/delta"
        tool = dict(type="commandExecution", id="cmd", command="pwd", status="completed")
        detail, events = self.room_reply([
            (delta, dict(itemId="one", delta="user")),
            ("item/completed", dict(item=tool)),
            (delta, dict(itemId="two", delta="answer")),
        ])
        message = detail["messages"][-1]
        self.assertEqual(message["text"], "useranswer")
        self.assertEqual([(b["kind"], b.get("text")) for b in message["blocks"]],
                         [("text", "user"), ("tool_call", None), ("text", "answer")])
        for key, expected in (("one", "user"), ("two", "answer")):
            self.assertEqual("".join(e.payload["delta"] for e in events
                                     if e.type == "turn.delta" and e.payload.get("itemId") == key), expected)

    def test_room_tool_does_not_terminate_a_url_in_live_events_or_cache(self):
        delta = "item/agentMessage/delta"
        tool = dict(type="commandExecution", id="cmd", command="pwd", status="completed")
        for left, right in (("https://example.org/docs/.hyperade-private", "-guide?q=answer"),
                            ("https://example.org/assets/" + "a" * 32 + ".token", "s.json")):
            with self.subTest(left=left):
                detail, events = self.room_reply([
                    (delta, dict(itemId="one", delta=left)),
                    ("item/completed", dict(item=tool)),
                    (delta, dict(itemId="two", delta=right)),
                ])
                reply = detail["messages"][-1]
                self.assertEqual(reply["text"], left + right)
                self.assertEqual([(b["kind"], b.get("text")) for b in reply["blocks"]],
                                 [("text", left), ("tool_call", None), ("text", right)])
                self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), left + right)
                self.assertEqual("".join(e.payload["block"]["text"] for e in events
                                         if e.type == "turn.block" and e.payload["block"]["kind"] == "text"),
                                 left + right)

    def test_room_immediate_receipt_and_stream_to_final_share_one_scanner(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        token = "rmtok-" + "91" * 32
        items = [dict(type="agentMessage", id="a", text="user " + token[:2]),
                 dict(type="agentMessage", id="b", text=token[2:] + " answer"),
                 dict(type="fileChange", id=token, status="completed")]
        self.fake.reply_override = dict(turn=dict(id="immediate", status="completed", items=items))
        tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
        immediate = adapter.get_thread(tid)
        self.assertFalse(immediate["running"] or adapter._rooms)
        self.assertEqual(immediate["preview"], "user [REDACTED] answer")
        streamed = [("item/agentMessage/delta", dict(itemId="a", delta=items[0]["text"]))]
        detail, events = self.room_reply(streamed, items)
        self.assertEqual(detail["preview"], immediate["preview"])
        self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), detail["preview"])
        self.assertNotIn(token, repr((immediate, detail, events)))

    def test_room_streamed_and_final_only_text_in_order_exactly_once(self):
        first = dict(type="agentMessage", id="one", text="user")
        second = dict(type="agentMessage", id="two", text=" answer")
        for live in (True, False):
            with self.subTest(live=live):
                notices = [("item/agentMessage/delta", dict(itemId="one", delta="user"))]
                if live:
                    notices.append(("item/completed", dict(item=second)))
                detail, events = self.room_reply(notices, [first, second])
                self.assertEqual(detail["preview"], "user answer")
                self.assertEqual(detail["messages"][-1]["text"], "user answer")
                self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"),
                                 "user answer")

    def test_room_same_item_snapshots_extend_only_the_original_prefix(self):
        token = "rmtok-" + "d4" * 32
        for prefix, complete, expected in (
                ("user", "user answer", "user answer"),
                ("user " + token[:21], "user " + token + " answer", "user [REDACTED] answer")):
            for early in (True, False):
                with self.subTest(early=early, length=len(prefix)):
                    item = dict(type="agentMessage", id="a", text=complete)
                    notices = [("item/agentMessage/delta", dict(itemId="a", delta=t))
                               for t in (prefix[:2], prefix[2:])]
                    if early:
                        notices.extend([("item/completed", dict(item=item))] * 2)
                    detail, events = self.room_reply(notices, [item])
                    self.assertEqual(detail["messages"][-1]["text"], expected)
                    self.assertEqual(detail["preview"], expected)
                    self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), expected)
                    self.assertNotIn(token, repr((detail, events)))

    def test_room_same_item_thinking_and_terminal_extension(self):
        notices = [
            ("item/reasoning/textDelta", dict(itemId="r", delta="check")),
            ("item/completed", dict(item=dict(id="r", type="reasoning", summary=["checking"]))),
            ("item/agentMessage/delta", dict(itemId="t", delta="use")),
            ("item/completed", dict(item=dict(id="t", type="agentMessage", text="user"))),
        ]
        detail, _ = self.room_reply(notices, [dict(type="agentMessage", id="t", text="user answer")])
        reply = detail["messages"][-1]
        self.assertEqual(reply["text"], "user answer")
        self.assertEqual(reply["blocks"][0], {"kind": "thinking", "text": "checking"})

    def test_room_adjacent_reasoning_and_messages_in_live_detail_and_cache(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold, self.fake.delta = True, ""
        token = "rmtok-" + "ab" * 32
        self.fake.history = [
            dict(type="reasoning", id="one", summary=["user rm"]),
            dict(type="reasoning", id="two", content=[token[2:] + " answer"]),
            dict(type="agentMessage", id="a", text="user " + token[:16]),
            dict(type="agentMessage", id="b", text=token[16:] + " answer"),
        ]
        self.fake.notifications = [("item/completed", dict(item=item)) for item in self.fake.history]
        tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
        conn, turn = adapter.active[tid]
        live = adapter.get_thread(tid)
        adapter._message(conn, dict(method="turn/completed", params=dict(
            threadId=tid, turn=dict(id=turn, status="completed", items=self.fake.history))))
        cached = adapter.get_thread(tid)
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        expected = "user [REDACTED] answer"
        for detail in (live, cached):
            replies = [m for m in detail["messages"] if m["role"] == "assistant"]
            self.assertTrue(replies[0]["text"].startswith(expected), replies)
            self.assertEqual(replies[0]["blocks"][0], dict(kind="thinking", text=expected))
        for kind in ("text", "thinking"):
            self.assertEqual("".join(e.payload["block"]["text"] for e in events
                                     if e.type == "turn.block" and e.payload["block"]["kind"] == kind), expected)
        self.assertNotIn(token[16:], repr((events, live, cached)))

    def test_room_visible_history_redacts_across_invisible_items_on_both_routes(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold, self.fake.delta = True, ""
        tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
        conn, _ = adapter.active[tid]
        call = conn.call

        def fallback(method, params, **options):
            if method == "thread/turns/list":
                raise AdapterError(400, "unsupported", "legacy")
            return call(method, params, **options)

        for secret, cut in (("rmtok-" + "b" * 64, 2), (launch.token_file.swapcase(), 7)):
            self.fake.history = [
                dict(type="reasoning", id="one", summary=["user " + secret[:cut]]),
                dict(type="webSearch", id="ignored"), dict(type="reasoning", summary=[]),
                dict(type="reasoning", id="two", content=[secret[cut:] + " answer"]),
                dict(type="agentMessage", id="a", text="user " + secret[:cut]),
                dict(type="webSearch"), dict(type="fileChange", changes=[]),
                dict(type="agentMessage", id="b", text=secret[cut:] + " answer"),
                dict(type="commandExecution", id="cmd", summary="check " + secret),
            ]
            self.fake.threads[tid].update(turns=[dict(items=self.fake.history)], preview="preview " + secret)
            for legacy in (False, True):
                with self.subTest(cut=cut, legacy=legacy), patch.object(conn, "call", side_effect=fallback if legacy else call):
                    detail = adapter.get_thread(tid)
                    reply = next(m for m in detail["messages"] if m["role"] == "assistant")
                    expected = "user [REDACTED] answer"
                    self.assertEqual(reply["blocks"][:2], [dict(kind=k, text=expected) for k in ("thinking", "text")])
                    self.assertTrue(reply["text"].startswith(expected))
                    self.assertEqual(detail["preview"], "preview [REDACTED]")
                    self.assertIn("check [REDACTED]", repr(detail["messages"]))
                    self.assertNotIn(secret[cut:], repr(detail))

    def test_room_resume_projects_rotated_paths_in_both_history_routes(self):
        first, second = self.room_launch(), self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold, self.fake.delta = True, ""
        tid = adapter.start_turn(TurnRequest("first", room_mcp=first))["thread_id"]
        conn, turn = adapter.active[tid]
        old_home = str(conn.room.process.home)
        adapter._message(conn, dict(method="turn/completed", params=dict(
            threadId=tid, turn=dict(id=turn, status="completed"))))
        adapter.start_turn(TurnRequest("second", thread_id=tid, room_mcp=second))
        conn, _ = adapter.active[tid]
        call = conn.call

        def fallback(method, params, **options):
            if method == "thread/turns/list":
                raise AdapterError(400, "unsupported", "legacy")
            return call(method, params, **options)

        for path in (first.token_file, old_home, str(Path(first.token_file).parent / "room" / ("a" * 32 + ".token"))):
            for cut in (7, len(path) - 4):
                self.fake.history = [
                    dict(type="reasoning", id="one", summary=["user " + path[:cut]]),
                    dict(type="webSearch"), dict(type="reasoning", id="two", content=[path[cut:] + " answer"]),
                    dict(type="agentMessage", id="a", text="user " + path[:cut]),
                    dict(type="webSearch"), dict(type="agentMessage", id="b", text=path[cut:] + " answer"),
                ]
                self.fake.threads[tid].update(turns=[dict(items=self.fake.history)], preview=path)
                for legacy in (False, True):
                    with self.subTest(cut=cut, legacy=legacy), patch.object(conn, "call", side_effect=fallback if legacy else call):
                        detail = adapter.get_thread(tid)
                        reply = next(m for m in detail["messages"] if m["role"] == "assistant")
                        self.assertEqual(reply["blocks"][0]["text"], "user [REDACTED] answer")
                        self.assertTrue(reply["text"].startswith("user [REDACTED] answer"))
                        self.assertEqual(detail["preview"], "[REDACTED]")
                        self.assertNotIn(".hyperade-private", repr(detail))
                        self.assertNotIn(Path(path).name, repr(detail))

    def test_room_live_third_turn_masks_retired_and_relative_paths_before_terminal(self):
        adapter = self.make_adapter()
        first = self.room_launch()
        tid = adapter.start_turn(TurnRequest("first", room_mcp=first))["thread_id"]
        adapter.start_turn(TurnRequest("second", thread_id=tid, room_mcp=self.room_launch()))
        cursor = adapter.events.latest_seq()
        relative = ".hyperade-private/room/" + "aB" * 16 + ".token"
        plain = "user /src/answer.py https://example.org/user?q=answer!"
        old = first.token_file
        chunks = ["echo " + old[:5], old[5:-4], old[-4:] + " ", relative[:6], relative[6:-2], relative[-2:] + " " + plain]
        self.fake.notifications = [("item/agentMessage/delta", dict(itemId="m", delta=t)) for t in chunks]
        self.fake.hold, self.fake.delta = True, ""
        adapter.start_turn(TurnRequest("third", thread_id=tid, room_mcp=self.room_launch()))
        conn, turn = adapter.active[tid]
        events = list(islice(adapter.stream_events(since_seq=cursor), adapter.events.latest_seq() - cursor))
        self.assertNotIn("turn.completed", [e.type for e in events])
        expected = "echo [REDACTED] [REDACTED] " + plain
        self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), expected)
        self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"), expected)
        adapter._message(conn, dict(method="turn/completed", params=dict(
            threadId=tid, turn=dict(id=turn, status="completed"))))
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)

    def test_room_history_does_not_rescan_the_end_of_a_url_fragment(self):
        adapter = self.make_adapter()
        self.fake.hold, self.fake.delta = True, ""
        tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
        conn, turn = adapter.active[tid]
        left, right = "user https://example.org/docs/.hyperade-private", "-guide?q=answer"
        self.fake.history = [dict(type="agentMessage", id="a", text=left), dict(type="agentMessage", id="b", text=right)]
        self.fake.threads[tid].update(turns=[dict(items=self.fake.history)])
        call = conn.call

        def fallback(method, params, **options):
            if method == "thread/turns/list":
                raise AdapterError(400, "unsupported", "legacy")
            return call(method, params, **options)

        for legacy in (False, True):
            with self.subTest(legacy=legacy), patch.object(conn, "call", side_effect=fallback if legacy else call):
                reply = next(m for m in adapter.get_thread(tid)["messages"] if m["role"] == "assistant")
                self.assertEqual(reply["text"], left + right + ("" if legacy else "Hi"))
        self.fake.history.insert(1, dict(type="commandExecution", id="cmd", command="pwd", status="completed"))
        for legacy in (False, True):
            with self.subTest(legacy=legacy), patch.object(conn, "call", side_effect=fallback if legacy else call):
                reply = next(m for m in adapter.get_thread(tid)["messages"] if m["role"] == "assistant")
                self.assertEqual([b["text"] for b in reply["blocks"] if b["kind"] == "text"],
                                 [left, right + ("" if legacy else "Hi")])
        adapter._message(conn, dict(method="turn/completed", params=dict(
            threadId=tid, turn=dict(id=turn, status="completed"))))

    def test_room_final_snapshot_inserts_missing_middle_before_cache_and_terminal(self):
        for parts, expected in ((["do ", "not ", "ship"], "do not ship"),
                                (["user rm", "tok-", "A" * 64 + " answer"], "user [REDACTED] answer")):
            with self.subTest(expected=expected):
                items = [dict(type="agentMessage", id=k, text=text) for k, text in zip("abc", parts)]
                notices = [("item/agentMessage/delta", dict(itemId=items[i]["id"], delta=parts[i])) for i in (0, 2)]
                detail, events = self.room_reply(notices, items)
                reply = detail["messages"][-1]
                self.assertEqual((reply["text"], detail["preview"]), (expected, expected))
                self.assertNotIn("blocks", reply)  # No divergent second copy of the answer.
                terminal, = [e for e in events if e.type == "turn.completed"]
                self.assertEqual(terminal.payload["text"], expected)
                self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), expected)
                self.assertNotIn("A" * 64, repr((events, detail)))

    def test_room_item_completion_is_not_a_final_prefix_fence(self):
        for kind, method, field in (("agentMessage", "item/agentMessage/delta", "text"),
                                    ("reasoning", "item/reasoning/textDelta", "summary")):
            with self.subTest(kind=kind):
                first = dict(type=kind, id="a", **{field: "use"})
                notices = [(method, dict(itemId="a", delta="use")),
                           ("item/completed", dict(item=first)),
                           (method, dict(itemId="b", delta=" answer"))]
                detail, events = self.room_reply(notices, [dict(first, **{field: "user"}),
                                                           dict(first, id="b", **{field: " answer"})])
                self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"),
                                 "user answer")
                reply = detail["messages"][-1]
                if kind == "agentMessage":
                    self.assertEqual((reply["text"], detail["preview"]), ("user answer", "user answer"))
                    self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), "user answer")
                else:
                    self.assertEqual(reply["blocks"], [dict(kind="thinking", text="user answer")])

    def test_invisible_native_items_do_not_flush_visible_live_channels(self):
        token = "rmtok-" + "cd" * 32
        items = [dict(type="reasoning", id="r", summary=["user " + token[:2]]),
                 dict(type="webSearch"), dict(type="reasoning", summary=[]),
                 dict(type="reasoning", id="s", summary=[token[2:] + " answer"]),
                 dict(type="agentMessage", id="a", text="user " + token[:2]),
                 dict(type="fileChange", status="completed", changes=[]),
                 dict(type="agentMessage", id="b", text=token[2:] + " answer")]
        detail, events = self.room_reply([("item/completed", dict(item=i)) for i in items], items)
        expected = "user [REDACTED] answer"
        self.assertEqual(detail["preview"], expected)
        for kind in ("thinking", "text"):
            self.assertEqual("".join(e.payload["block"]["text"] for e in events
                                     if e.type == "turn.block" and e.payload["block"]["kind"] == kind), expected)

    def test_empty_reasoning_completion_releases_live_delta_before_terminal(self):
        launch = self.room_launch()
        adapter = self.make_adapter()
        self.fake.hold, self.fake.delta = True, ""
        empty = dict(type="reasoning", id="r", summary=None, content=None)
        self.fake.notifications = [("item/started", dict(item=empty)),
                                   ("item/agentMessage/delta", dict(itemId="a", delta="live!")),
                                   ("item/completed", dict(item=empty))]
        tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
        self.assertIn(tid, adapter.active)
        events = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), "live!")

    def test_room_ordered_item_suffixes_and_reversed_completions(self):
        for kind, method, field in (("agentMessage", "item/agentMessage/delta", "text"),
                                    ("reasoning", "item/reasoning/textDelta", "summary")):
            for live in (True, False):
                with self.subTest(kind=kind, live=live):
                    items = [dict(type=kind, id=k, **{field: s}) for k, s in (("a", "user"), ("b", " answer"))]
                    notices = [(method, dict(itemId="a", delta="use")), (method, dict(itemId="b", delta=" ans"))]
                    if live:
                        notices.extend(("item/completed", dict(item=item)) for item in reversed(items))
                    detail, events = self.room_reply(notices, items)
                    reply = detail["messages"][-1]
                    self.assertEqual("".join(e.payload["block"]["text"] for e in events
                                             if e.type == "turn.block"), "user answer")
                    if kind == "agentMessage":
                        self.assertEqual(reply["text"], "user answer")
                        for key, value in (("a", "user"), ("b", " answer")):
                            self.assertEqual("".join(e.payload["delta"] for e in events
                                                     if e.type == "turn.delta" and e.payload["itemId"] == key), value)
                    else:
                        self.assertEqual(reply["blocks"], [dict(kind="thinking", text="user answer")])

    def test_room_flush_drains_every_open_command_channel_before_terminal(self):
        adapter = self.make_adapter()
        self.fake.hold, self.fake.delta = True, ""
        for key, value in (("cmd", "user"), ("other", "answer"), ("partial", "ok!RMTOK-abcd")):
            self.fake.notifications.extend([
                ("item/started", dict(item=dict(type="commandExecution", id=key, command="report"))),
                ("item/commandExecution/outputDelta", dict(itemId=key, delta=value)),
            ])
        tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
        conn, turn = adapter.active[tid]
        adapter._message(conn, dict(method="turn/completed", params=dict(
            threadId=tid, turn=dict(id=turn, status="completed"))))
        self.assertFalse(conn.room.guard.pending)
        blocks = adapter.get_thread(tid)["messages"][-1]["blocks"]
        self.assertEqual([(b["call_id"], b["status"], b["output"]) for b in blocks],
                         [("cmd", "error", "user"), ("other", "error", "answer"), ("partial", "error", "ok!")])

    def test_parameterized_resume_requires_the_requested_thread_not_a_route(self):
        adapter = self.make_adapter()
        for launch in (self.room_launch(), None):
            for message in ("No Rollout Found For Thread Id THREAD-1", "thread thread-1 NOT FOUND",
                            "no rollout found for thread id: thread-1"):
                with self.subTest(room=bool(launch), message=message), self.assertRaises(AdapterError) as caught:
                    self.fake.missing_message = message
                    adapter.start_turn(TurnRequest("go", thread_id="thread-1", room_mcp=launch))
                self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.message),
                                 (404, "not_found", "thread not found"))
        for message in ("thread endpoint not found", "no rollout found for thread id other",
                        "thread thread-1 not found in workspace", "route not found"):
            self.fake.missing_message = message
            with self.assertRaises(AdapterError) as caught:
                adapter.start_turn(TurnRequest("resume", thread_id="thread-1", room_mcp=self.room_launch()))
            self.assertEqual(caught.exception.message, "Room RPC failed")
        self.assertFalse(any(r.get("method") == "turn/start" for r in self.fake.received))

    def test_resume_without_params_preserves_rpc_error_semantics(self):
        conn = self.make_adapter()._connection()
        error = dict(code=-32600, message="thread unknown-id not found")
        with patch.object(conn, "_submit", return_value=dict(error=error)), self.assertRaises(AdapterError) as caught:
            conn.call("thread/resume", None)
        self.assertEqual((caught.exception.code, caught.exception.message), ("not_found", error["message"]))

    def test_room_resume_preserves_missing_thread_diagnostic(self):
        adapter = self.make_adapter()
        launch = self.room_launch()
        for diagnostic, expected in (("Workspace not found", "Room RPC failed"),
                                     ("thread not found", "thread not found")):
            with self.subTest(diagnostic=diagnostic):
                self.fake.missing_message = diagnostic
                with self.assertRaises(AdapterError) as caught:
                    adapter.start_turn(TurnRequest("resume", thread_id="thread-1", room_mcp=launch))
                exc = caught.exception
                self.assertEqual((exc.status, exc.code, exc.message), (404, "not_found", expected))
                self.assertFalse(adapter.active or adapter._rooms)
        self.assertFalse(any(r.get("method") == "turn/start" for r in self.fake.received))
        self.assertTrue(adapter.start_turn(TurnRequest("fresh", room_mcp=launch))["thread_id"])

    def test_room_threads_listed_across_distinct_homes_and_native_pages(self):
        adapter = self.make_adapter()
        resident = adapter.spawn
        private = FakeCodex(str(self.home))
        private.threads.clear()
        private.hold = True
        token = "rmtok-" + "a7" * 32
        private.delta = "answer " + token
        adapter.spawn = lambda argv, **kw: (private.spawn if "--strict-config" in argv else resident)(argv, **kw)
        self.assertEqual(len(adapter.list_threads(limit=10)["threads"]), 2)
        tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
        self.assertEqual(tid, "thread-0")
        self.assertNotIn(tid, self.fake.threads)
        page = adapter.list_threads(limit=10)
        self.assertIn(tid, [row["id"] for row in page["threads"] if row["running"]])
        conn, turn = adapter.active[tid]
        adapter._message(conn, dict(method="turn/completed",
                                    params=dict(threadId=tid, turn=dict(id=turn, status="completed"))))
        page = adapter.list_threads(limit=10)
        self.assertFalse(page["has_more"])
        row, = [r for r in page["threads"] if r["id"] == tid]
        self.assertEqual(row["preview"], "answer [REDACTED]")
        self.assertEqual(adapter.get_thread(tid)["preview"], row["preview"])
        self.assertFalse(row["running"])
        self.assertNotIn("messages", row)
        row["preview"] = "mutated"
        self.assertNotIn("mutated", repr(adapter.list_threads(limit=10)))
        # The resident can later report the same ID; never duplicate it or expose its stale preview.
        self.fake.threads[tid] = dict(self.fake.thread(tid), preview=token)
        private.hold = False
        other = adapter.start_turn(TurnRequest("next", room_mcp=self.room_launch()))["thread_id"]
        for limit in (1, 2, 3, 4, 10):
            with self.subTest(limit=limit):
                ids, cursor = [], None
                for _ in range(5):
                    page = adapter.list_threads(limit=limit, cursor=cursor)
                    self.assertNotIn(token, repr(page))
                    self.assertTrue(0 < len(page["threads"]) <= limit)
                    ids.extend(r["id"] for r in page["threads"])
                    cursor = page["next_cursor"]
                    self.assertEqual(page["has_more"], cursor is not None)
                    if cursor is None:
                        break
                self.assertIsNone(cursor)
                self.assertCountEqual(ids, [tid, other, "saved-1", "saved-2"])

    def test_room_reply_independent_of_exhausted_tool_budget(self):
        commands = [("item/completed", dict(item=dict(type="commandExecution", id=str(i),
                    command="run", status="completed", aggregatedOutput="x" * (64 << 10)))) for i in range(4)]
        for streamed in (True, False):
            with self.subTest(streamed=streamed):
                items = [] if streamed else [dict(type="agentMessage", id="final", text="answer")]
                detail, events = self.room_reply(commands, items, delta="answer" if streamed else "")
                reply = detail["messages"][-1]
                self.assertEqual(reply["text"], "answer")
                self.assertEqual(detail["preview"], "answer")
                self.assertEqual([b["kind"] for b in reply["blocks"]], ["tool_call"] * 4)
                self.assertLessEqual(len(json.dumps(reply["blocks"]).encode()), 256 << 10)
                if streamed:
                    self.assertEqual("".join(e.payload["delta"] for e in events if e.type == "turn.delta"), "answer")

    def write_projects(self, items):
        (self.home / ".codex-global-state.json").write_text(
            json.dumps({"local-projects": items}), encoding="utf-8")

    def make_adapter(self, *, workspace_roots=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.fake = FakeCodex(str(self.home))
        self.write_projects([str(self.home)])
        adapter = CodexAdapter(exe=str(Path(sys.executable).resolve()), codex_home=self.home,
                               workspace_roots=workspace_roots, spawn=self.fake.spawn, timeout=2)
        self.addCleanup(adapter.close)
        return adapter

    def test_cold_read_only_turn_resolves_rpc_only_workspace_on_its_own_connection(self):
        adapter = self.make_adapter(workspace_roots=())
        self.write_projects([])
        self.assertEqual(adapter.list_workspaces(), [])
        adapter.start_turn(TurnRequest("review", workspace_id="project", execution_policy="read_only"))
        self.assertIsNone(adapter.conn)
        self.assertEqual(len(self.fake.argv), 1)
        self.assertIn("sandbox_mode=read-only", self.fake.argv[0])
        calls = [m for m in self.fake.received if m.get("method") in ("project/list", "thread/start", "turn/start")]
        self.assertEqual([m["method"] for m in calls], ["project/list", "thread/start", "turn/start"])
        self.assertEqual([m["params"]["cwd"] for m in calls[1:]], [str(self.home)] * 2)

    def test_workspace_multi_root_reordering_keeps_names_ids_and_turn_cwd(self):
        adapter = self.make_adapter(workspace_roots=())
        code, docs = str(self.home / "代码"), str(self.home / "文档")
        project = "11111111-1111-4111-8111-111111111111"
        expected = [{"id": code, "name": "中文项目 · 代码", "path": code},
                    {"id": docs, "name": "中文项目 · 文档", "path": docs}]
        for roots in ([code, docs], [docs, code]):
            self.write_projects({project: {"id": project, "name": "中文项目", "rootPaths": roots}})
            self.fake.projects = {"data": [{"id": project, "name": "中文项目",
                                            "roots": [{"path": roots[0]}, roots[1]]}]}
            self.assertCountEqual(adapter.list_workspaces(), expected)
            adapter.start_turn(TurnRequest("Use code", workspace_id=code))
            self.assertCountEqual(adapter.list_workspaces(), expected)
        for method in ("thread/start", "turn/start"):
            self.assertEqual([m["params"]["cwd"] for m in self.fake.received if m.get("method") == method],
                             [code, code])

    def test_workspace_legacy_paths_and_non_dict_values(self):
        adapter = self.make_adapter(workspace_roots=())
        first, extra, other = (str(self.home / name) for name in ("代码", "文档", "other"))
        self.write_projects([first, {"cwd": extra, "id": "legacy"}])
        self.assertEqual(adapter.list_workspaces(), [
            {"id": first, "name": "代码", "path": first},
            {"id": extra, "name": "文档", "path": extra},
        ])
        self.write_projects({first: None, extra: True, other: {"name": "Legacy"}, "relative": True})
        self.assertEqual(adapter.list_workspaces(), [
            {"id": first, "name": "代码", "path": first},
            {"id": extra, "name": "文档", "path": extra},
            {"id": other, "name": "Legacy", "path": other},
        ])
        self.write_projects({first: {"path": other, "id": "explicit"}})
        self.assertEqual(adapter.list_workspaces(), [{"id": other, "name": "other", "path": other}])

    def test_workspace_rpc_roots_remap_thread_summaries_and_registered_ids_win(self):
        adapter = self.make_adapter(workspace_roots=())
        path = str(self.home)
        project = "22222222-2222-4222-8222-222222222222"
        self.write_projects({project: {"id": project, "name": "本地项目", "rootPaths": [path]}})
        local, = adapter.list_workspaces()
        self.assertEqual(local, {"id": path, "name": "本地项目", "path": path})
        self.fake.projects = {"data": [{"id": "rpc", "name": "Project", "roots": [{"path": path}]}]}
        self.assertEqual(adapter.list_threads()["threads"][0]["workspace_id"], path)
        self.assertEqual(adapter.list_workspaces(), [{"id": "rpc", "name": "Project", "path": path}])
        self.assertEqual(adapter.list_threads()["threads"][0]["workspace_id"], "rpc")
        adapter.start_turn(TurnRequest("Use saved path", workspace_id=local["id"]))
        self.assertEqual([m["params"]["cwd"] for m in self.fake.received if m.get("method") == "thread/start"], [path])
        registered = adapter.register_workspace(self.home, lambda p: p == self.home)
        self.assertEqual(adapter.list_workspaces()[0], registered)
        self.assertEqual(adapter.list_threads()["threads"][0]["workspace_id"], registered["id"])

    def test_workspace_rpc_deduplicates_paths_before_resolving_id_collisions(self):
        adapter = self.make_adapter(workspace_roots=())
        path, extra = str(self.home), str(self.home / "extra")
        self.fake.projects = {"data": [
            {"id": "shared", "name": "One", "roots": [{"path": path}, os.path.join(path, ".")]},
            {"id": "shared", "name": "Two", "roots": [extra]},
        ]}
        adapter._connection()
        self.assertEqual(adapter.list_workspaces(), [
            {"id": "shared", "name": "One", "path": path},
            {"id": extra, "name": "Two", "path": extra},
        ])

    def test_workspace_explicit_root_keeps_path_id_and_discovered_name(self):
        root = os.path.abspath(tempfile.gettempdir())
        adapter = self.make_adapter(workspace_roots=[root])
        project = "33333333-3333-4333-8333-333333333333"
        self.write_projects({project: {"id": project, "name": "本地项目", "rootPaths": [root]}})
        self.assertEqual(adapter.list_workspaces(), [{"id": root, "name": "本地项目", "path": root}])
        self.fake.projects = {"data": [{"id": project, "name": "RPC project", "roots": [{"path": root}]}]}
        adapter._connection()
        self.assertEqual(adapter.list_workspaces(), [{"id": root, "name": "RPC project", "path": root}])

    def test_empty_workspace_sources_never_expose_cwd(self):
        for roots in (None, ()):
            with self.subTest(roots=roots), patch.dict(os.environ, CODEX_WORKSPACE_ROOTS=""):
                adapter = self.make_adapter(workspace_roots=roots)
                self.write_projects({})
                self.assertEqual(adapter.list_workspaces(), [])
                self.fake.projects = {"data": []}
                adapter._connection()
                self.assertEqual(adapter.list_workspaces(), [])

    def test_workspace_malformed_entries_are_ignored(self):
        adapter = self.make_adapter(workspace_roots=())
        path = str(self.home)
        self.write_projects([None, 42, [], {}, "relative", {"path": 1}, {"cwd": "relative"},
                             {"rootPaths": path}, {"rootPaths": [None, "relative", {"path": path}]}])
        self.fake.projects = {"data": [False, {"roots": {"path": path}}, {"roots": path},
                                       {"roots": [None, {}, {"path": []}, "relative"]}]}
        adapter._connection()
        self.assertEqual(adapter.list_workspaces(), [])
        self.fake.projects = {"data": 1}
        self.write_projects({"not-a-path": {"name": "Missing root"}})
        self.assertEqual(adapter.list_workspaces(), [])

    @patch.dict(os.environ, HYPERADE_CODEX_FULL_ACCESS="0")
    def test_execution_policy_contract_and_pool(self):
        path = Path(__file__).parents[3] / "protocol/fixtures/execution_policy.json"
        spec = json.loads(path.read_text("utf-8"))["adapters"]["codex"]
        adapter = self.make_adapter()
        self.assertEqual(adapter.policy_support, spec["policy_support"])
        self.assertEqual(adapter.health()["policy_support"], spec["policy_support"])
        for policy, args in spec["cli_args"].items():
            req = TurnRequest("review", execution_policy=policy)
            adapter.start_turn(req)
            argv = self.fake.argv[-1]
            self.assertEqual(argv[argv.index("--disable") + 2:argv.index("--listen")], args)
            adapter.start_turn(req)
        self.assertEqual(len(self.fake.argv), 4)
        resident = adapter.conn
        for slot in ("1", "2", "2"):
            adapter.start_turn(TurnRequest("isolated", worktree_env=(("HYPERADE_WORKTREE_SLOT", slot),)))
            self.assertEqual(self.fake.env["HYPERADE_WORKTREE_SLOT"], slot)
            self.assertEqual(self.fake.env["CODEX_HOME"], str(self.home))
        self.assertEqual(len(self.fake.argv), 6)
        self.assertIs(adapter.conn, resident)

    def test_unregister_only_retires_idle_worktree_connections(self):
        adapter = self.make_adapter()
        resident = adapter._connection()
        self.fake.hold = True
        env = (("HYPERADE_WORKTREE_SLOT", "1"),)
        tid = adapter.start_turn(TurnRequest("test", worktree_env=env))["thread_id"]
        conn = adapter.active[tid][0]
        adapter.unregister_workspace(self.home)
        self.assertTrue(conn.alive)
        adapter.steer_or_stop(tid, "stop")
        self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.failed" and e.thread_id == tid)
        adapter.unregister_workspace(self.home)
        self.assertFalse(adapter._pool or conn.alive)
        self.assertTrue(resident.alive)

    def test_pool_retires_lost_and_replaced_connections(self):
        adapter = self.make_adapter()
        lost = adapter._connection(policy="read_only")
        lost.close()
        self.assertFalse(adapter._pool)
        read = adapter._connection(policy="read_only")
        default = adapter._connection()
        with patch("hyperade_adapter_codex.adapter.find_cli", return_value=None):
            self.assertTrue(adapter.refresh_executable())
        self.assertFalse(adapter._pool or adapter.conn or read.alive or default.alive)

    @patch.dict(os.environ, HYPERADE_CODEX_FULL_ACCESS="1")
    def test_explicit_policy_overrides_host_even_on_retry_and_room(self):
        adapter = self.make_adapter()
        self.fake.reject_flags = True
        adapter.start_turn(TurnRequest("review", execution_policy="read_only"))
        self.fake.reject_flags = False
        adapter.start_turn(TurnRequest("room", room_mcp=self.room_launch(), execution_policy="workspace_auto",
                                       worktree_env=(("HYPERADE_PORT_BASE", "3000"),)))
        self.assertEqual(self.fake.env["HYPERADE_PORT_BASE"], "3000")
        self.assertEqual(len(self.fake.argv), 3)
        for argv in self.fake.argv:
            expected = ["sandbox_mode=workspace-write", "approval_policy=on-request"] if "--strict-config" in argv else [
                "sandbox_mode=read-only", "approval_policy=never"]
            self.assertEqual([argv[i+1] for i, arg in enumerate(argv) if arg == "-c"], expected)

    @patch.dict(os.environ, HYPERADE_CODEX_FULL_ACCESS="1")
    def test_host_full_access_for_resident_retry_and_room(self):
        adapter = self.make_adapter()
        self.fake.reject_flags = True
        adapter._connection()
        self.fake.reject_flags = False
        adapter.start_turn(TurnRequest("test", room_mcp=self.room_launch()))
        self.assertEqual(len(self.fake.argv), 3)
        self.assertIn("--strict-config", self.fake.argv[-1])
        for argv in self.fake.argv:
            self.assertEqual([argv[i+1] for i, arg in enumerate(argv) if arg == "-c"],
                             ["sandbox_mode=danger-full-access", "approval_policy=never"])

    def test_host_full_access_disabled_unless_exact_one(self):
        for raw in (None, "", "0", "true", " 1 "):
            with self.subTest(raw=raw):
                env = dict(os.environ)
                if raw is None:
                    env.pop("HYPERADE_CODEX_FULL_ACCESS", None)
                else:
                    env["HYPERADE_CODEX_FULL_ACCESS"] = raw
                with patch.dict(os.environ, env, clear=True):
                    adapter = self.make_adapter()
                    self.fake.reject_flags = True
                    adapter._connection()
                    self.fake.reject_flags = False
                    adapter.start_turn(TurnRequest("test", room_mcp=self.room_launch()))
                    self.assertEqual(len(self.fake.argv), 3)
                    self.assertIn("--strict-config", self.fake.argv[-1])
                    for argv in self.fake.argv:
                        self.assertNotIn("-c", argv)
                        self.assertNotIn("danger-full-access", " ".join(argv))
                        self.assertNotIn("approval_policy=never", " ".join(argv))

    @patch.dict(os.environ, HYPERADE_CODEX_FULL_ACCESS="0")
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
            "clientInfo": {"name": "hyperade", "version": "1.2.0"},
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

    def test_unfinished_turn_marks_every_assistant_row_in_both_projections(self):
        items = [dict(type="userMessage", content=[dict(type="text", text="go")]),
                 dict(type="agentMessage", text="first"), dict(type="agentMessage", text=" second"),
                 dict(type="commandExecution", id="tool", command="check", status="completed")]
        for room in (False, True):
            for status in ("aborted", "failed", "interrupted", "inProgress"):
                with self.subTest(room=room, status=status):
                    turn = dict(items=items, status=status, error={"message": "private diagnostic"})
                    user, *rows = messages(turn, room=room)
                    self.assertEqual(user, dict(role="user", text="go"))
                    self.assertEqual([m["turn_status"] for m in rows], [status] * (1 if room else 3))
                    self.assertEqual([m["text"] for m in rows],
                                     ["first second"] if room else ["first", " second", "tool call × 1"])
                    self.assertNotIn("private diagnostic", repr(rows))
            self.assertEqual(list(messages(dict(items=items, status="completed"), room=room)),
                             list(messages(dict(items=items), room=room)))

    def test_agent_failure_and_interrupted_tool_are_not_interchangeable(self):
        for status in ("aborted", "interrupted", "failed"):
            with self.subTest(status=status):
                projected = Items()
                projected.project(dict(type="commandExecution", id="tool", command="check", status=status))
                self.assertEqual(projected.reply()["blocks"][0]["status"], "error")
                self.assertNotIn("turn_status", projected.reply())
                projected.project(dict(type="agentMessage", id="message", text="draft", status=status))
                self.assertEqual(projected.reply("draft")["turn_status"], status)
                native = [dict(type="agentMessage", text="draft"),
                          dict(type="agentMessage", text="", status={"type": status})]
                self.assertEqual(next(messages(dict(items=native)))["turn_status"], status)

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

    def test_list_timeout_drops_only_late_reply_and_retries_once(self):
        adapter = self.make_adapter()
        with patch.object(adapter, "_discover_models"):
            conn = adapter._connection()
        adapter.timeout = 15
        waits = []

        def wait(result, timeout):
            waits.append(timeout)
            if len(waits) == 1:
                raise FutureTimeoutError
            return result(timeout)

        with patch("hyperade_adapter_codex.rpc.wait_probe", wait), patch("hyperade_adapter_codex.adapter.sleep") as backoff:
            self.assertEqual(len(adapter.list_threads()["threads"]), 2)
        backoff.assert_called_once_with(0.25)
        self.assertEqual(len(waits), 2)
        self.assertLessEqual(waits[1], 8)
        self.assertIs(conn, adapter.conn)
        self.assertTrue(conn.alive)
        self.assertFalse(conn.pending)
        self.assertEqual(sum(m.get("method") == "thread/list" for m in self.fake.received), 2)

    def test_list_timeout_snapshot_is_recent_isolated_and_cursor_specific(self):
        adapter = self.make_adapter()
        with patch.object(adapter, "_discover_models"):
            page = adapter.list_threads(limit=1)
        adapter.active["saved-1"] = (adapter.conn, "turn")
        adapter.pages.clear()
        page["threads"].clear()
        with patch.object(adapter.conn, "call", side_effect=AdapterError(504, "timed_out", "busy")) as call, \
                patch("hyperade_adapter_codex.adapter.sleep"):
            with self.assertRaises(AdapterError) as cold:
                adapter.list_threads(cursor="1", limit=1)
            self.assertEqual((cold.exception.status, cold.exception.code), (504, "timed_out"))
            self.assertEqual(call.call_count, 2)
            warm = adapter.list_threads(limit=1)
            self.assertTrue(warm["has_more"])
            warm["threads"].clear()
            self.assertEqual(adapter.list_threads(limit=1)["threads"][0]["id"], "saved-1")
            key = (None, 1)
            adapter._last_pages[key] = (monotonic() - 301, warm)
            with self.assertRaises(AdapterError):
                adapter.list_threads(limit=1)
            call.side_effect = AdapterError(502, "protocol_error", "bad reply")
            call.reset_mock()
            with self.assertRaises(AdapterError):
                adapter.list_threads(limit=1)
            call.assert_called_once()

    def test_list_reconnects_on_disconnect_and_forgets_old_executable(self):
        adapter = self.make_adapter()
        with patch.object(adapter, "_discover_models"), patch("hyperade_adapter_codex.adapter.sleep"):
            conn = adapter._connection()

            def disconnect(*args, **kwargs):
                conn.close()
                raise AdapterError(503, "disconnected", "connection lost")

            with patch.object(conn, "call", disconnect):
                self.assertEqual(len(adapter.list_threads()["threads"]), 2)
        self.assertIsNot(adapter.conn, conn)
        self.assertEqual(len(self.fake.argv), 2)
        self.assertTrue(adapter._last_pages)
        with patch("hyperade_adapter_codex.adapter.find_cli", return_value=None):
            self.assertTrue(adapter.refresh_executable())
        self.assertFalse(adapter._last_pages)

    def test_fallback_projects_current_activity_and_retires_only_idle_resident(self):
        adapter = self.make_adapter()
        self.fake.threads["room"] = self.fake.thread("room")
        with patch.object(adapter, "_discover_models"), patch("hyperade_adapter_codex.adapter.sleep"):
            adapter.list_threads()
            conn = adapter.conn
            adapter.pages.clear()
            adapter.active["saved-1"] = (conn, "turn")
            adapter._room_threads["room"] = {"id": "room", "title": "Updated", "running": True, "messages": []}
            with patch.object(conn, "call", side_effect=AdapterError(504, "timed_out", "busy")) as call:
                rows = {row["id"]: row for row in adapter.list_threads()["threads"]}
                self.assertTrue(rows["saved-1"]["running"])
                self.assertNotIn("running", rows["saved-2"])
                self.assertEqual(rows["room"], {"id": "room", "title": "Updated", "running": True})
                self.assertTrue(conn.alive)
                self.assertIs(adapter.conn, conn)
                adapter.active.clear()
                with adapter.submit_lock:
                    adapter.list_threads()
                    self.assertTrue(conn.alive)
                self.assertNotIn("running", adapter.list_threads()["threads"][0])
                self.assertEqual(call.call_count, 6)
            self.assertFalse(conn.alive)
            self.assertIsNone(adapter.conn)
            self.assertTrue(adapter.list_threads()["threads"])
            self.assertIsNot(adapter.conn, conn)

    def test_cold_list_timeout_reclaims_idle_resident_without_a_snapshot(self):
        adapter = self.make_adapter()
        with patch.object(adapter, "_discover_models"), patch("hyperade_adapter_codex.adapter.sleep"):
            conn = adapter._connection()
            with patch.object(conn, "call", side_effect=AdapterError(504, "timed_out", "busy")) as call:
                with self.assertRaises(AdapterError) as cold:
                    adapter.list_threads()
                self.assertEqual((cold.exception.status, cold.exception.code), (504, "timed_out"))
                self.assertEqual(call.call_count, 2)
        self.assertIsNone(adapter.conn)
        self.assertFalse(conn.alive)

    def test_token_usage_passthrough_and_zero_fabrication(self):
        adapter = self.make_adapter()
        # 1. Plain turn with no token usage emits zero turn.metrics.
        adapter.start_turn(TurnRequest("plain"))
        events0 = list(islice(adapter.stream_events(), adapter.events.latest_seq()))
        self.assertFalse([e for e in events0 if e.type == "turn.metrics"])

        # 2. Invalid token values are ignored; single-sided & complete updates pass through cleanly.
        self.fake.notifications = [
            ("thread/tokenUsage/updated", {"tokenUsage": {"last": {"inputTokens": True, "outputTokens": -5}}}),
            ("thread/tokenUsage/updated", {"tokenUsage": {"last": {"outputTokens": 33}}}),
            ("thread/tokenUsage/updated", {"tokenUsage": {"last": {"inputTokens": 200, "outputTokens": 44}}}),
        ]
        seq = adapter.events.latest_seq()
        receipt = adapter.start_turn(TurnRequest("counted"))
        events = list(islice(adapter.stream_events(since_seq=seq), adapter.events.latest_seq() - seq))
        metrics = [e.payload for e in events if e.type == "turn.metrics"]
        self.assertEqual(metrics, [
            {"turn_id": receipt["turn_id"], "output_tokens": 33},
            {"turn_id": receipt["turn_id"], "input_tokens": 200, "output_tokens": 44},
        ])
