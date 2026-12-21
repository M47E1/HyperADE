import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
import stat
import subprocess
from itertools import islice
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from hyperade_adapter_base import AdapterContractMixin, AdapterError, RoomMcpLaunch, TurnRequest
from hyperade_adapter_claude_code import ClaudeCodeAdapter, _windows_command
from hyperade_adapter_claude_code._projection import clean


def stream(session, kind, **event):
    return {"type": "stream_event", "session_id": session, "parent_tool_use_id": None,
            "event": {"type": kind, **event}}


def assistant(session, message_id, text):
    return {"type": "assistant", "session_id": session, "parent_tool_use_id": None,
            "message": {"id": message_id, "role": "assistant", "content": [{"type": "text", "text": text}]}}


def result(session, error=False):
    return {"type": "result", "subtype": "error_during_execution" if error else "success",
            "is_error": error, "session_id": session, "result": "Hello world"}


def ndjson(row):
    return json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n"


class MockProcess:
    """Binary subprocess pipes plus a thread that runs the scripted CLI."""

    HOLD_AFTER_EOF = object()

    def __init__(self, session, *, frames=None, hold=False, stubborn=False, code=0, noise=b"", inherit=()):
        read_in, write_in = os.pipe()
        read_out, write_out = os.pipe()
        read_err, write_err = os.pipe()
        self.stdin = os.fdopen(write_in, "wb")
        self.stdout = os.fdopen(read_out, "rb")
        self.stderr = os.fdopen(read_err, "rb")
        # Duplicate only writer ends: CLI exit no longer implies EOF.
        self.inherited = [os.fdopen(os.dup(fd), "wb") for name, fd in (("stdout", write_out), ("stderr", write_err))
                          if name in inherit]
        self.exited, self.release = Event(), Event()
        self.returncode = None
        self.terminated = self.killed = False
        self.stubborn, self.wait_timeouts = stubborn, []
        frames = frames(session) if frames is not None else [
            {"type": "system", "subtype": "init", "session_id": session},
            stream(session, "message_start", message={"id": "msg_test", "content": []}),
            stream(session, "content_block_start", index=0, content_block={"type": "text", "text": ""}),
            stream(session, "content_block_delta", index=0, delta={"type": "text_delta", "text": "Hello "}),
            stream(session, "content_block_delta", index=0, delta={"type": "text_delta", "text": "world"}),
            assistant(session, "msg_test", "Hello world"),
            stream(session, "content_block_stop", index=0), stream(session, "message_stop"),
            result(session),
        ]

        def run():
            try:
                with os.fdopen(read_in, "rb") as prompt, os.fdopen(write_out, "wb") as out, os.fdopen(write_err, "wb") as err:
                    self.prompt = prompt.read()
                    err.write(noise)
                    err.flush()
                    for row in (frames[:-1] if hold else frames):
                        if row is self.HOLD_AFTER_EOF:
                            out.close()
                            self.release.wait(10)
                            break
                        out.write(row if isinstance(row, bytes) else ndjson(row))
                        out.flush()
                    if hold:
                        self.release.wait(10)
            except BrokenPipeError:
                pass
            finally:
                self.returncode = -9 if self.killed else (-15 if self.terminated else code)
                self.exited.set()

        Thread(target=run, daemon=True).start()

    def terminate(self):
        self.terminated = True
        if not self.stubborn:
            self.release.set()

    def kill(self):
        self.killed = True
        self.release.set()

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if (timeout is not None and self.stubborn and self.terminated and not self.killed) or not self.exited.wait(timeout):
            raise subprocess.TimeoutExpired("mock-claude", timeout)
        return self.returncode


class TestClaudeCodeAdapter(AdapterContractMixin, unittest.TestCase):
    def room_launch(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        private = Path(temp.name).resolve() / ".hyperade-private"
        private.mkdir(mode=0o700)
        return RoomMcpLaunch("localhost", 1234, str(private / "seat.token"), seat_epoch=1, room_epoch=4)

    def test_room_turn_steer_keeps_one_receipt_and_rotates_private_config(self):
        launch = self.room_launch()
        adapter, _, calls = self.make_fixture(hold=True)
        token = "rmtok-" + "e" * 64
        with patch.dict(os.environ, HYPERADE_ROOM_TOKEN=token):
            first = adapter.start_turn(TurnRequest("go", request_id="original", room_mcp=launch))
            tid = first["thread_id"]
            paths = []
            for index in range(2):
                if index:
                    steer = adapter.steer_or_stop(tid, "steer", "continue")
                    self.assertEqual(steer["turn_id"], first["turn_id"])
                    self.assertFalse(paths[0].parent.exists())
                    self.assertNotEqual(steer.get("mode"), "restart")
                argv, options, child = calls[index]
                self.assertIn("--strict-mcp-config", argv)
                config = Path(argv[argv.index("--mcp-config") + 1])
                paths.append(config)
                self.assertEqual(config.parent, Path(options["env"]["CLAUDE_CONFIG_DIR"]))
                self.assertNotIn("HYPERADE_ROOM_TOKEN", options["env"])
                self.assertGreaterEqual(int(options["env"]["MCP_TOOL_TIMEOUT"]), 160000)
                settings = json.loads(config.read_bytes())["mcpServers"]
                self.assertEqual(list(settings), ["hyperade-room"])
                self.assertEqual(settings["hyperade-room"]["args"][7:], list(launch.mcp_args()))
                self.assertNotIn(token, repr((argv, options, settings)))
                self.assertNotIn(launch.token_file, repr(argv))
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertNotEqual(*paths)
        adapter.steer_or_stop(tid, "stop")
        self.assertFalse(paths[1].parent.exists())
        events = list(islice(adapter.stream_events(), adapter._hub.latest_seq()))
        self.assertEqual([e.type for e in events if e.type in ("turn.started", "turn.completed", "turn.failed")],
                         ["turn.started", "turn.failed"])
        self.assertEqual(events[-1].payload["request_id"], "original")
        self.assertEqual(calls[0][2].prompt, b"go")

    def test_room_stream_tool_and_normal_text_eof(self):
        launch = self.room_launch()
        token = "rmtok-" + "3" * 64
        normal = "user /src/user.py https://example.org/repo/?q=user\nreturn answer"

        def frames(sid):
            events = [stream(sid, "content_block_delta", index=0, delta={"type": "text_delta", "text": t})
                      for t in ("user " + token[:23], token[23:] + " " + launch.token_file[:9],
                                launch.token_file[9:] + " ", normal)]
            return events + [{"type": "tool_use", "name": "Edit", "id": "t", "input": {"file_path": launch.token_file}},
                             {"type": "tool_result", "tool_use_id": "t", "content": [
                                 {"text": "ok!" + token[:-4]}, {"text": "answer"}]}, result(sid)]

        adapter, _, calls = self.make_fixture(frames=frames)
        tid = adapter.start_turn(TurnRequest("user", room_mcp=launch))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        text = "user [REDACTED] [REDACTED] " + normal
        self.assertEqual(events[-1].payload["text"], text)
        self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), text)
        detail = adapter.get_thread(tid)
        blocks = detail["messages"][-1]["blocks"]
        self.assertEqual("".join(b["text"] for b in blocks if b["kind"] == "text"), text)
        self.assertEqual([b["output"] for b in blocks if "output" in b], ["ok!\nanswer"])
        self.assertEqual([b["path"] for b in blocks if "path" in b], ["[REDACTED]"])
        for secret in (launch.token_file, token):
            self.assertNotIn(secret, repr((events, detail)))
        self.assertFalse(Path(calls[0][1]["env"]["CLAUDE_CONFIG_DIR"]).exists())

    def test_room_text_and_thinking_tails_precede_the_next_block(self):
        def frames(sid):
            return [
                stream(sid, "content_block_delta", index=0, delta={"type": "text_delta", "text": "user"}),
                stream(sid, "content_block_start", index=1,
                       content_block={"type": "tool_use", "id": "cmd", "name": "Read"}),
                stream(sid, "content_block_delta", index=2, delta={"type": "text_delta", "text": "answer"}),
                stream(sid, "content_block_delta", index=3, delta={"type": "thinking_delta", "thinking": "other"}),
                stream(sid, "content_block_delta", index=4, delta={"type": "text_delta", "text": "!"}),
                result(sid),
            ]

        adapter, _, _ = self.make_fixture(frames=frames)
        tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        reply = adapter.get_thread(tid)["messages"][-1]
        self.assertEqual([(b["kind"], b.get("text")) for b in reply["blocks"]],
                         [("text", "user"), ("tool_call", None), ("text", "answer"),
                          ("thinking", "other"), ("text", "!")])
        self.assertEqual(reply["text"], "useranswer!")
        self.assertEqual(events[-1].payload["text"], reply["text"])
        self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), reply["text"])

    def test_indexed_text_reconciles_in_order_before_result_and_eof(self):
        for room in (True, False):
            for chunks, snapshot, final in (
                    (("use", "ans"), ("user", "answer"), "user\nanswer"),
                    (("user", "answer"), ("user", "answer"), "user\nanswer"),
                    (("user", "answer"), (), None),
                    (("use", "ans"), (), "user\nanswer"),
                    (("user",), (), "user answer")):
                with self.subTest(room=room, chunks=chunks, snapshot=snapshot, final=final):
                    def frames(sid):
                        rows = [stream(sid, "message_start", message={"id": "m"})]
                        for index, text in enumerate(chunks):
                            rows.extend([stream(sid, "content_block_start", index=index,
                                                content_block={"type": "text", "text": ""}),
                                         stream(sid, "content_block_delta", index=index,
                                                delta={"type": "text_delta", "text": text}),
                                         stream(sid, "content_block_stop", index=index)])
                        if snapshot:
                            full = assistant(sid, "m", "")
                            full["message"]["content"] = [dict(type="text", text=t) for t in snapshot]
                            rows.extend([full, full])
                        if final is not None:
                            rows.append(dict(result(sid), result=final))
                        return rows

                    adapter, _, _ = self.make_fixture(frames=frames)
                    launch = self.room_launch() if room else None
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    expected = "user answer" if len(chunks) == 1 else "user\nanswer"
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"),
                                     expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)

    def test_anonymous_complete_messages_do_not_share_a_streamed_prefix(self):
        adapter, _, _ = self.make_fixture(frames=lambda sid: [
            {"type": "assistant", "message": {"content": "user"}},
            {"type": "tool_use", "id": "cmd", "name": "Read"},
            {"type": "assistant", "message": {"content": "answer"}}, result(sid)])
        tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        reply = adapter.get_thread(tid)["messages"][-1]
        self.assertEqual([(b["kind"], b.get("text")) for b in reply["blocks"]],
                         [("text", "user"), ("tool_call", None), ("text", "answer")])
        self.assertEqual(events[-1].payload["text"], "useranswer")

    def test_same_prefix_after_tool_reconciles_current_and_cumulative_results(self):
        prefix = "Running tests..."
        answer = prefix + " failed"
        for room in (False, True):
            for final in (answer, prefix + "\n" + answer, prefix + answer, [answer], [prefix, answer]):
                with self.subTest(room=room, final=final):
                    def frames(sid):
                        return [assistant(sid, "before", prefix),
                                dict(type="tool_use", id="t", name="Read"),
                                dict(type="tool_result", tool_use_id="t", content="ok"),
                                stream(sid, "message_start", message=dict(id="after")),
                                stream(sid, "content_block_start", index=0, content_block=dict(type="text", text="")),
                                stream(sid, "content_block_delta", index=0, delta=dict(type="text_delta", text=prefix)),
                                dict(result(sid), result=final)]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch() if room else None))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    reply = adapter.get_thread(tid)["messages"][-1]
                    self.assertEqual([b["text"] for b in reply["blocks"] if b["kind"] == "text"], [prefix, answer])
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), prefix + answer)
                    self.assertEqual(events[-1].payload["text"], prefix + answer)
                    self.assertEqual(reply["text"], prefix + answer)

    def test_result_preserves_distinct_message_and_block_separators(self):
        prefix = "Running tests..."
        answer = prefix + " failed"
        expected = "AB\n" + prefix + answer
        for room in (False, True):
            for final in (answer, expected, "A\nB\n" + prefix + "\n" + answer):
                with self.subTest(room=room, final=final):
                    def frames(sid):
                        middle = assistant(sid, "m2", "B")
                        middle["message"]["content"].append(dict(type="text", text=prefix))
                        return [assistant(sid, "m1", "A"), dict(type="tool_use", id="t1", name="Read"),
                                middle, dict(type="tool_use", id="t2", name="Read"),
                                stream(sid, "message_start", message=dict(id="m3")),
                                stream(sid, "content_block_delta", index=0, delta=dict(type="text_delta", text=prefix)),
                                dict(result(sid), result=final)]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch() if room else None))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    reply = adapter.get_thread(tid)["messages"][-1]
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(reply["text"], expected)
                    self.assertEqual([b["text"] for b in reply["blocks"] if b["kind"] == "text"],
                                     ["A", "B\n" + prefix, answer])

    def test_scalar_result_reuses_block_separators_on_both_sides_of_a_tool(self):
        prefix = "Running tests..."
        for room in (False, True):
            for followup, empty in ((False, False), (True, False), (False, True)):
                with self.subTest(room=room, followup=followup, empty=empty):
                    expected = "AB\n" + prefix + (prefix if followup else "") + " failed"

                    def frames(sid):
                        row = assistant(sid, "m1", "A")
                        content = row["message"]["content"]
                        content.extend([dict(type="tool_use", id="t", name="Read"), dict(type="text", text="B")])
                        if empty:
                            content.append(dict(type="text", text=""))
                        content.append(dict(type="text", text=prefix))
                        rows = [row]
                        if followup:
                            rows.extend([dict(type="tool_result", tool_use_id="t", content="ok"),
                                         assistant(sid, "m2", prefix)])
                        return [*rows, dict(result(sid), result=expected)]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch() if room else None))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    reply = adapter.get_thread(tid)["messages"][-1]
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual("".join(e.payload["block"]["text"] for e in events
                                             if e.type == "turn.block" and e.payload["block"]["kind"] == "text"), expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(reply["text"], expected)
                    self.assertEqual([(b["kind"], b.get("text")) for b in reply["blocks"]],
                                     [("text", "A"), ("tool_call", None), ("text", expected[1:])])

    def test_room_tools_preserve_path_lookahead_and_block_order(self):
        url = "https://example.org/docs/.hyperade-private"
        for left, right, expected in (("x.", "hyperade-private", "x.[REDACTED]"),
                                      ("b" * 32 + ".to", "ken", "[REDACTED]"),
                                      (url, "-guide?q=answer", url + "-guide?q=answer")):
            with self.subTest(left=left):
                adapter, _, _ = self.make_fixture(frames=lambda sid: [
                    assistant(sid, "m1", left), dict(type="tool_use", id="t", name="Read"),
                    dict(type="tool_result", tool_use_id="t", content="ok"),
                    assistant(sid, "m2", right), dict(result(sid), result=right)])
                tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
                events = self.events_through(adapter, "turn.completed")
                reply = adapter.get_thread(tid)["messages"][-1]
                self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                self.assertEqual(events[-1].payload["text"], expected)
                self.assertEqual(reply["text"], expected)
                if left == url:
                    self.assertEqual([(b["kind"], b.get("text")) for b in reply["blocks"]],
                                     [("text", left), ("tool_call", None), ("text", right)])

    def test_room_result_extends_original_prefix_before_redaction(self):
        token = "rmtok-" + "ca" * 32
        adapter, _, _ = self.make_fixture(frames=lambda sid: [
            stream(sid, "content_block_delta", index=0, delta=dict(type="text_delta", text="user " + token[:17])),
            dict(result(sid), result="user " + token + " answer")])
        tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch()))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        expected = "user [REDACTED] answer"
        self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)
        self.assertNotIn(token, repr(events))

    def test_room_adjacent_blocks_redact_before_display_separators(self):
        launch = self.room_launch()
        token = "rmtok-" + "a" * 64
        for secret, cut in ((token, 6), (token.upper(), 2), (launch.token_file.swapcase(), 12)):
            for mode in ("delta", "assistant", "result"):
                with self.subTest(mode=mode, cut=cut):
                    texts = ["user", secret[:cut], secret[cut:], "https://example.org/user?q=answer&next=/"]
                    content = [dict(type="text", text=t) for t in texts]

                    def frames(sid):
                        if mode == "delta":
                            return [stream(sid, "content_block_delta", index=i, delta=dict(type="text_delta", text=t))
                                    for i, t in enumerate(texts)]
                        if mode == "assistant":
                            return [dict(type="assistant", message=dict(id="m", content=content))]
                        return [dict(result(sid), result=content)]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    expected = "user\n[REDACTED]\n" + texts[-1]
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"),
                                     expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)

    def test_ordered_snapshot_after_tool_and_empty_last_message_result(self):
        tool = dict(type="tool_use", id="t", name="Read")
        texts = [dict(type="text", text=t) for t in ("user", "answer")]
        for room in (False, True):
            for mode in ("tool", "reverse", "result", "empty"):
                with self.subTest(room=room, mode=mode):
                    def frames(sid):
                        start = stream(sid, "message_start", message=dict(id="m"))
                        if mode == "empty":
                            return [assistant(sid, "prior", "user"), start,
                                    stream(sid, "content_block_start", index=0, content_block=dict(type="text", text="")),
                                    dict(result(sid), result="answer")]
                        rows = [start, *(stream(sid, "content_block_delta", index=i,
                                                delta=dict(type="text_delta", text=t))
                                         for i, t in enumerate(("use", "ans")))]
                        if mode == "reverse":
                            for i in (1, 0):
                                rows.append(dict(type="assistant", message=dict(id="m", content=[dict(texts[i], index=i)])))
                            return rows
                        rows.append(stream(sid, "content_block_start", index=2, content_block=tool))
                        if mode == "tool":
                            rows.append(dict(type="assistant", message=dict(id="m", content=[*texts, tool])))
                        return [*rows, dict(result(sid), result="user\nanswer")]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch() if room else None))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    reply = adapter.get_thread(tid)["messages"][-1]
                    expected = "useranswer" if mode == "empty" else "user\nanswer"
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual((reply["text"], events[-1].payload["text"]), (expected, expected))
                    if mode in ("tool", "result"):
                        self.assertEqual([(b["kind"], b.get("text")) for b in reply["blocks"]],
                                         [("text", expected), ("tool_call", None)])

    def test_partial_delta_then_structured_result_scans_raw_blocks_once(self):
        launch = self.room_launch()
        for secret, cut in (("rmtok-" + "a" * 64, 6), (launch.token_file.swapcase(), 8)):
            for prefix in ("", "user "):
                with self.subTest(cut=cut, prefix=prefix):
                    left = prefix + secret[:cut]
                    parts = [left, secret[cut:], "answer"]
                    if prefix:
                        parts = [dict(type="text", text=t) for t in parts]
                    adapter, _, _ = self.make_fixture(frames=lambda sid: [
                        stream(sid, "content_block_delta", index=0, delta=dict(type="text_delta", text=left)),
                        dict(result(sid), result=parts)])
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    expected = prefix + "[REDACTED]\nanswer"
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"),
                                     expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)
                    self.assertNotIn(secret[cut:], repr(events))

    def test_empty_starts_inverse_snapshots_growth_and_prior_message_result(self):
        for room in (False, True):
            for mode in ("inverse", "growth", "whole", "wrapped", "wrapped_whole", "empty_tail"):
                with self.subTest(room=room, mode=mode):
                    def frames(sid):
                        def snapshot(*pairs):
                            return dict(type="assistant", message=dict(id="m", content=[
                                dict(type="text", text=t, index=i) for i, t in pairs]))
                        rows = [stream(sid, "message_start", message=dict(id="m"))]
                        rows.extend(stream(sid, "content_block_start", index=i, content_block=dict(type="text", text=""))
                                    for i in (0, 1))
                        if mode == "inverse":
                            return rows + [snapshot((1, "answer")), snapshot((0, "user"))]
                        wrapped = dict(result(sid), result=[dict(type="text", text="user\nanswer")])
                        if mode == "wrapped":
                            return rows + [snapshot((0, "use"), (1, "ans")), wrapped]
                        if mode == "empty_tail":
                            return rows + [dict(result(sid), result="user answer")]
                        if mode == "growth":
                            rows.append(snapshot((0, "use"), (1, "answer")))
                        rows.append(snapshot((0, "user"), (1, "answer")))
                        if mode in ("whole", "wrapped_whole"):
                            rows.append(stream(sid, "message_start", message=dict(id="empty")))
                        if mode == "wrapped_whole":
                            return rows + [wrapped]
                        return [*rows, dict(result(sid), result="user\nanswer")]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch() if room else None))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    expected = "user answer" if mode == "empty_tail" else "user\nanswer"
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)

    def test_result_aligns_with_nonempty_prefixes_after_empty_starts(self):
        for room in (False, True):
            for empty, chunks, final in ((1, ["ans"], "answer"), (2, ["use", "ans"], "user\nanswer"),
                                         (1, ["use", "ans"], ["user", "answer"]),
                                         (1, ["ans"], ["", "answer"])):
                with self.subTest(room=room, empty=empty, final=final):
                    def frames(sid):
                        rows = [stream(sid, "content_block_start", index=i, content_block=dict(type="text", text=""))
                                for i in range(empty + len(chunks))]
                        rows.extend(stream(sid, "content_block_delta", index=i, delta=dict(type="text_delta", text=t))
                                    for i, t in enumerate(chunks, empty))
                        return [*rows, dict(result(sid), result=final)]

                    adapter, _, _ = self.make_fixture(frames=frames)
                    tid = adapter.start_turn(TurnRequest("go", room_mcp=self.room_launch() if room else None))["thread_id"]
                    events = self.events_through(adapter, "turn.completed")
                    expected = "answer" if len(chunks) == 1 else "user\nanswer"
                    self.assertEqual("".join(e.payload["text"] for e in events if e.type == "turn.delta"), expected)
                    self.assertEqual("".join(e.payload["block"]["text"] for e in events if e.type == "turn.block"), expected)
                    self.assertEqual(events[-1].payload["text"], expected)
                    self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], expected)

    def test_room_launch_failures_leave_no_receipt_or_private_home(self):
        launch = self.room_launch()
        adapter, _, calls = self.make_fixture()
        req = TurnRequest("user", request_id="unique", room_mcp=launch)
        for failure in (patch.object(adapter, "_spawn", side_effect=OSError(launch.token_file)),
                        patch("hyperade_adapter_claude_code.Thread", side_effect=RuntimeError)):
            with failure, self.assertRaises(AdapterError) as caught:
                adapter.start_turn(req)
            self.assertNotIn(launch.token_file, str(caught.exception))
            self.assertFalse(adapter._active or adapter._recent or adapter._ledger.get(req.request_id))
            self.assertFalse(list(Path(launch.token_file).parent.iterdir()))
        self.assertTrue(calls[0][2].exited.is_set())
        self.assertEqual(adapter._hub.latest_seq(), 0)

    def make_adapter(self):
        return self.make_fixture()[0]

    def make_fixture(self, *, permission_mode=None, remap_session=False, exit_timeout=5.0, **script):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        calls = []

        def spawn(argv, **kwargs):
            flag = "--resume" if "--resume" in argv else "--session-id"
            sid = str(uuid4()) if remap_session and flag == "--session-id" else argv[argv.index(flag) + 1]
            process = MockProcess(sid, **script)
            calls.append((argv, kwargs, process))
            return process

        executable = root / "mock-claude.exe"
        executable.touch()
        executable.chmod(0o700)
        adapter = ClaudeCodeAdapter(cli_path=executable, projects_dir=root / "projects", exit_timeout=exit_timeout,
                                    default_cwd=root, spawn=spawn, permission_mode=permission_mode)
        self.addCleanup(adapter.close)
        return adapter, root, calls

    def events_through(self, adapter, event_type):
        events = Queue()

        def read():
            iterator = iter(adapter.stream_events(since_seq=0))
            try:
                for event in iterator:
                    events.put(event)
                    if event.type == event_type:
                        return
            finally:
                close = getattr(iterator, "close", None)
                if close:
                    close()

        Thread(target=read, daemon=True).start()
        found = []
        while len(found) < 64:
            event = events.get(timeout=5)
            found.append(event)
            if event.type == event_type:
                return found
        self.fail(f"Missing {event_type}")

    def test_new_session_keeps_receipt_id_even_after_init(self):
        adapter, _, calls = self.make_fixture()
        thread = adapter.start_turn(TurnRequest(prompt="Contract thread"))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        argv = calls[0][0]
        self.assertEqual(argv[argv.index("--session-id") + 1], thread)
        self.assertTrue(all(event.thread_id == thread for event in events))
        self.assertIn(thread, [row["id"] for row in adapter.list_threads()["threads"]])
        self.assertEqual(adapter.get_thread(thread)["id"], thread)

    def test_resume_args_and_exact_stdin(self):
        adapter, root, calls = self.make_fixture(permission_mode="plan", noise=b"x" * (96 << 10))
        prompt = 'line 1 & echo "quotes" | <a> %NAME% ! \u96ea\n' + "x" * 40000 + "\r\nlast line"
        request = TurnRequest(prompt=prompt, thread_id="existing-session", model="sonnet", effort="high",
                              request_id="retry-once")
        self.assertTrue(adapter.health()["online"])
        self.assertEqual(calls, [])
        response = adapter.start_turn(request)
        self.assertEqual(response["status"], "running")
        events = self.events_through(adapter, "turn.completed")
        argv, kwargs, child = calls[0]
        self.assertEqual(argv[1:], ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                                   "--resume", "existing-session", "--model", "sonnet", "--effort", "high",
                                   "--permission-mode", "plan"])
        self.assertEqual(kwargs["cwd"], str(root))
        self.assertEqual(child.prompt, prompt.encode("utf-8"))
        self.assertEqual(adapter.start_turn(request), response)
        self.assertEqual(len(calls), 1)
        self.assertEqual([e.payload["text"] for e in events if e.type == "turn.delta"], ["Hello ", "world"])

    def test_effort_forwarded_without_permission_overrides(self):
        for effort in ("xhigh", "max"):
            with self.subTest(effort=effort):
                adapter, _, calls = self.make_fixture()
                receipt = adapter.start_turn(TurnRequest("go", effort=effort))
                self.events_through(adapter, "turn.completed")
                self.assertEqual(calls[0][0][1:], ["-p", "--output-format", "stream-json", "--verbose",
                                                  "--include-partial-messages", "--session-id", receipt["thread_id"],
                                                  "--effort", effort])

    def test_effort_rejects_option_before_spawn(self):
        adapter, _, calls = self.make_fixture()
        with self.assertRaises(AdapterError) as error:
            adapter.start_turn(TurnRequest("go", effort="-bad"))
        self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_request"))
        self.assertEqual(calls, [])

    def test_interactive_approvals_are_unsupported(self):
        adapter, _, calls = self.make_fixture()
        self.assertIs(adapter.capabilities["approvals"], False)
        with self.assertRaises(AdapterError) as error:
            adapter.answer_approval("thread", "request", {"approved": True})
        self.assertEqual((error.exception.status, error.exception.code), (400, "unsupported"))
        self.assertEqual(calls, [])

    def test_stop_using_initial_id_and_escalation(self):
        adapter, _, calls = self.make_fixture(remap_session=True, hold=True, stubborn=True)
        initial = adapter.start_turn(TurnRequest(prompt="hold"))["thread_id"]
        events = self.events_through(adapter, "turn.delta")
        canonical = events[-1].thread_id
        self.assertNotEqual(initial, canonical)
        self.assertTrue(adapter.get_thread(initial)["running"])
        for thread_id in (initial, canonical):
            with self.assertRaises(AdapterError) as ctx:
                adapter.start_turn(TurnRequest(prompt="overlap", thread_id=thread_id))
            self.assertEqual(ctx.exception.status, 409)
        adapter.steer_or_stop(initial, "stop")
        child = calls[0][2]
        self.assertTrue(child.terminated and child.killed and child.exited.is_set())
        self.assertIn(2, child.wait_timeouts)
        events = self.events_through(adapter, "turn.failed")
        self.assertIs(events[-1].payload["cancelled"], True)
        self.assertEqual(events[-1].thread_id, canonical)
        self.assertFalse(adapter.get_thread(initial)["running"])

    def test_execution_policy_argv_and_steer(self):
        path = Path(__file__).parents[3] / "protocol/fixtures/execution_policy.json"
        spec = json.loads(path.read_text("utf-8"))["adapters"]["claude-code"]
        adapter, _, _ = self.make_fixture()
        self.assertEqual(adapter.policy_support, spec["policy_support"])
        self.assertEqual(adapter.health()["policy_support"], spec["policy_support"])
        for policy, args in spec["cli_args"].items():
            argv = adapter._command("id", None, TurnRequest("review", execution_policy=policy))
            self.assertEqual(argv[argv.index("--session-id") + 2:], args)

        adapter, _, calls = self.make_fixture(permission_mode="bypassPermissions", hold=True)
        env = (("HYPERADE_WORKTREE_SLOT", "5"),)
        tid = adapter.start_turn(TurnRequest("review", execution_policy="read_only", worktree_env=env))["thread_id"]
        restart = adapter.steer_or_stop(tid, "steer", "continue")
        self.assertEqual((restart["execution_policy"], restart["policy_enforcement"]), ("read_only", "enforced"))
        self.assertEqual(len(calls), 2)
        for argv, options, _ in calls:
            self.assertEqual(argv[-2:], spec["cli_args"]["read_only"])
            self.assertNotIn("bypassPermissions", argv)
            self.assertEqual(options["env"]["HYPERADE_WORKTREE_SLOT"], "5")

    def test_soft_steer_resumes_same_session_with_model_and_effort(self):
        adapter, _, calls = self.make_fixture(remap_session=True, hold=True)
        self.assertEqual(adapter.health()["steer_mode"], "restart")
        self.assertEqual(adapter.list_models()["efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(calls, [])
        first = adapter.start_turn(TurnRequest("Initial", model="opus", effort="max"))
        initial = first["thread_id"]
        canonical = self.events_through(adapter, "turn.delta")[-1].thread_id
        with self.assertRaises(AdapterError) as error:
            adapter.steer_or_stop(initial, "steer", " ")
        self.assertEqual(error.exception.status, 400)
        restart = adapter.steer_or_stop(initial, "steer", "Focus on the tests")
        self.assertEqual(restart, {"ok": True, "mode": "restart", "thread_id": initial, "turn_id": restart["turn_id"]})
        self.assertNotEqual(restart["turn_id"], first["turn_id"])
        self.assertTrue(calls[0][2].exited.is_set())
        self.assertEqual(calls[1][0][-6:], ["--resume", canonical, "--model", "opus", "--effort", "max"])
        events = list(islice(adapter.stream_events(), adapter._hub.latest_seq()))
        relevant = [e for e in events if e.type in ("turn.started", "turn.completed", "turn.failed")]
        self.assertEqual([e.type for e in relevant], ["turn.started", "turn.completed", "turn.started"])
        self.assertEqual(relevant[1].payload["status"], "cancelled")
        self.assertEqual([m["text"] for m in adapter.get_thread(initial)["messages"] if m["role"] == "user"],
                         ["Initial", "Focus on the tests"])

    def test_close_reaps_active_process(self):
        adapter, _, calls = self.make_fixture(hold=True)
        adapter.start_turn(TurnRequest(prompt="hold until close"))
        self.events_through(adapter, "turn.delta")
        adapter.close()
        child = calls[0][2]
        self.assertTrue(child.terminated and child.exited.is_set())
        self.assertFalse(child.killed)

    def test_close_and_reads_do_not_wait_for_spawn_to_finish(self):
        adapter, _, calls = self.make_fixture()
        entered, release = Event(), Event()
        original = adapter._spawn

        def gated_spawn(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise OSError("Test spawn gate timed out")
            return original(*args, **kwargs)

        with patch.object(adapter, "_spawn", side_effect=gated_spawn), ThreadPoolExecutor(2) as pool:
            started = pool.submit(adapter.start_turn, TurnRequest("pending spawn"))
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(pool.submit(adapter.list_threads).result(2)["threads"], [])
                pool.submit(adapter.close).result(2)
            finally:
                release.set()
            with self.assertRaises(AdapterError) as error:
                started.result(5)
            self.assertEqual(error.exception.status, 503)
        child = calls[0][2]
        self.assertTrue(child.exited.is_set())
        self.assertTrue(all(pipe.closed for pipe in (child.stdin, child.stdout, child.stderr)))

    def test_disk_projection_pagination_resume_and_no_writes(self):
        adapter, root, calls = self.make_fixture()
        project, cwd = root / "projects" / "encoded", root / "the-workspace"
        project.mkdir(parents=True)
        cwd.mkdir()
        first, second = project / "first.jsonl", project / "second.jsonl"
        rows = [
            {"type": "user", "cwd": str(cwd), "message": {"content": [{"type": "text", "text": "A title " * 25}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "ignored"},
                                                          {"type": "text", "text": "Earlier answer"}]}},
        ]
        first.write_bytes(b"".join(map(ndjson, rows)))
        second.write_bytes(ndjson({"type": "user", "cwd": str(cwd), "message": {"content": "Newer thread"}}))
        os.utime(first, (1700000000, 1700000000))
        os.utime(second, (1700000010, 1700000010))
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in project.iterdir()}
        page = adapter.list_threads(cursor="0", limit=1)
        self.assertEqual([t["id"] for t in page["threads"]], ["second"])
        self.assertEqual((page["next_cursor"], page["has_more"]), ("1", True))
        last = adapter.list_threads(cursor=page["next_cursor"], limit=1)
        self.assertEqual([t["id"] for t in last["threads"]], ["first"])
        self.assertEqual((last["next_cursor"], last["has_more"]), (None, False))
        self.assertEqual(last, adapter.list_threads(cursor=1, limit=1))
        for cursor in ("-1", "+1", "1.0", " 1", "\u0661", "", True):
            with self.subTest(cursor=cursor), self.assertRaises(AdapterError):
                adapter.list_threads(cursor=cursor)
        workspaces = {w["path"]: w for w in adapter.list_workspaces()}
        self.assertEqual(set(workspaces), {str(cwd), str(root)})
        first_thread = adapter.get_thread("first")
        self.assertEqual(first_thread["workspace_id"], workspaces[str(cwd)]["id"])
        self.assertEqual(len(first_thread["title"]), 80)
        self.assertEqual(first_thread["messages"][1], {"role": "assistant", "text": "Earlier answer"})
        self.assertEqual(calls, [])
        adapter.start_turn(TurnRequest(prompt="continue", thread_id="first"))
        self.events_through(adapter, "turn.completed")
        self.assertEqual(calls[0][1]["cwd"], str(cwd))
        after = adapter.get_thread("first")
        self.assertEqual(after["messages"][:2], first_thread["messages"])
        self.assertEqual([m["text"] for m in after["messages"][-2:]], ["continue", "Hello world"])
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in project.iterdir()}, before)

    def test_projection_rejects_symlink_files_and_directories(self):
        adapter, root, _ = self.make_fixture()
        project, outside = root / "projects" / "encoded", root / "outside"
        project.mkdir(parents=True)
        outside.mkdir()
        session = outside / "secret.jsonl"
        session.write_bytes(ndjson({"type": "user", "message": {"content": "outside"}}))
        linked = project.parent / "linked-dir"
        if os.name == "nt":
            cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", r"projects\linked-dir", "outside"],
                           cwd=root, check=True, timeout=10)
            self.addCleanup(linked.rmdir)
            self.assertTrue(linked.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        else:
            (project / "linked.jsonl").symlink_to(session)
            linked.symlink_to(outside, target_is_directory=True)
        self.assertTrue((linked / session.name).is_file())
        self.assertEqual(adapter.list_threads()["threads"], [])

    def test_reparse_attributes_rejected_even_if_marked_regular(self):
        fake = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        self.assertFalse(clean(fake, stat.S_ISREG))

    def test_projection_reads_large_session_head_and_tail_with_short_cache(self):
        adapter, root, _ = self.make_fixture()
        project = root / "projects" / "encoded"
        project.mkdir(parents=True)
        session = project / "long.jsonl"
        session.write_bytes(ndjson({"type": "user", "message": {"content": "First prompt"}}) +
                            b"x" * (620 << 10) + b"\n" + ndjson(assistant("long", "m", "Tail")))
        with patch("hyperade_adapter_claude_code._projection.monotonic", return_value=10) as clock:
            self.assertEqual(adapter.get_thread("long")["title"], "First prompt")
            self.assertTrue(adapter.get_thread("long")["truncated"])
            self.assertEqual(adapter.get_thread("long")["messages"][-1]["text"], "Tail")
            with session.open("ab") as out:
                out.write(ndjson(assistant("long", "next", "Appended")))
            self.assertEqual(adapter.get_thread("long")["messages"][-1]["text"], "Tail")
            clock.return_value = 13
            self.assertEqual(adapter.get_thread("long")["messages"][-1]["text"], "Appended")

    def test_projection_marks_only_clipped_histories_including_on_resume(self):
        adapter, root, _ = self.make_fixture()
        project = root / "projects" / "sample"
        project.mkdir(parents=True)
        for size in (128, 129):
            (project / f"{size}.jsonl").write_bytes(b"".join(
                ndjson({"type": "user", "message": {"content": str(i)}}) for i in range(size)))
        self.assertFalse(adapter.get_thread("128").get("truncated"))
        detail = adapter.get_thread("129")
        self.assertTrue(detail["truncated"])
        self.assertEqual(len(detail["messages"]), 128)
        adapter.start_turn(TurnRequest(prompt="continue", thread_id="128"))
        self.events_through(adapter, "turn.completed")
        self.assertTrue(adapter.get_thread("128")["truncated"])

    def test_sampling_gap_never_joins_unrelated_replies(self):
        adapter, root, _ = self.make_fixture()
        path = root / "projects" / "sample" / "gap.jsonl"
        path.parent.mkdir(parents=True)
        head = {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "before gap"}]}}
        path.write_bytes(ndjson(head) + b"x" * (600 << 10) + b"\n" + ndjson(assistant("gap", "m", "Tail")))
        first, last = adapter.get_thread("gap")["messages"]
        self.assertEqual(first["blocks"][0]["text"], "before gap")
        self.assertEqual(last, {"role": "assistant", "text": "Tail"})

    def test_malformed_and_oversized_ndjson_then_healthy_result(self):
        def frames(sid):
            return [b"{oops\n", b"\xff\n", b"[]\n", b'{' + b'x' * ((4 << 20) + 10) + b"\n",
                    {"type": "stream_event", "event": []}, assistant(sid, "final", "Fallback"), result(sid)]

        adapter, _, _ = self.make_fixture(remap_session=True, frames=frames)
        initial = adapter.start_turn(TurnRequest(prompt="go"))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        self.assertEqual([e.payload["text"] for e in events if e.type == "turn.delta"], ["Fallback"])
        self.assertNotEqual(initial, events[-1].thread_id)
        self.assertEqual(adapter.get_thread(initial)["id"], events[-1].thread_id)

    def test_malformed_delta_does_not_displace_partial_block(self):
        noise = {"type": "text_delta", "text": "noise"}
        for bad in (
            dict(kind="content_block_delta", index=[], delta=noise),
            dict(kind="content_block_delta", index=False, delta=noise),
            dict(kind="content_block_delta", index=-1, delta=noise),
            dict(kind="content_block_delta", index=0, delta=[]),
            dict(kind="content_block_delta", index=0, delta={"type": ""}),
            dict(kind="content_block_start", content_block={"type": "text", "text": ""}),
            dict(kind="content_block_delta", index=0, delta={"type": "text_delta", "text": None}),
            dict(kind="content_block_start", index=0, content_block={"type": "thinking", "thinking": 1}),
            dict(kind="content_block_delta", index=0, content_block=noise),
            dict(kind="content_block_start", index=0, delta=noise),
            dict(kind="message_start", message=[]),
            dict(kind="message_start", message={"id": None}),
            dict(kind="message_start", message={"id": ""}),
        ):
            with self.subTest(event=bad):
                adapter, _, _ = self.make_fixture(frames=lambda sid: [
                    stream(sid, "content_block_delta", index=1, delta={"type": "text_delta", "text": "Hel"}),
                    stream(sid, **bad), assistant(sid, "m", "Hello world"), result(sid)])
                adapter.start_turn(TurnRequest("go"))
                events = self.events_through(adapter, "turn.completed")
                blocks = [e.payload["block"]["text"] for e in events if e.type == "turn.block"]
                self.assertEqual(blocks, ["Hel", "lo world"])
                self.assertEqual(events[-1].payload["text"], "Hello world")

    def test_message_start_without_id_resets_partial_text(self):
        adapter, _, _ = self.make_fixture(frames=lambda sid: [
            stream(sid, "content_block_delta", index=0, delta={"type": "text_delta", "text": "A"}),
            stream(sid, "message_start", message={}),
            assistant(sid, "next", "B"), result(sid)])
        adapter.start_turn(TurnRequest("go"))
        self.assertEqual(self.events_through(adapter, "turn.completed")[-1].payload["text"], "AB")

    def test_thinking_tools_and_read_only_transcript_agree(self):
        thought = {"type": "thinking", "thinking": "checking", "signature": "hidden-signature"}
        use = {"type": "tool_use", "id": "u", "name": "Edit",
               "input": {"file_path": "app.py", "new_string": "hidden-args"}}
        output = {"type": "tool_result", "tool_use_id": "u", "content": [
            {"type": "text", "text": '{"access_token":"hidden-output"}\n' + "雪" * 30000},
        ]}
        rows = [
            {"type": "assistant", "message": {"content": [thought, use]}},
            {"type": "user", "message": {"content": [output]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
        ]

        def frames(sid):
            return [stream(sid, "content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "check"}),
                    stream(sid, "content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "ing"}),
                    stream(sid, "content_block_start", index=1, content_block=use), *rows, result(sid)]

        adapter, root, _ = self.make_fixture(frames=frames)
        receipt = adapter.start_turn(TurnRequest(prompt="go"))
        events = self.events_through(adapter, "turn.completed")
        payloads = [e.payload for e in events if e.type == "turn.block"]
        self.assertTrue(all(p["turn_id"] == receipt["turn_id"] for p in payloads))
        self.assertEqual([p["block"]["kind"] for p in payloads if p["op"] == "append"],
                         ["thinking", "thinking", "file_change", "text"])
        self.assertEqual([p["block"]["status"] for p in payloads if p["op"] == "upsert"], ["running", "ok"])
        self.assertEqual([e.payload["text"] for e in events if e.type == "turn.delta"], ["done"])
        self.assertNotIn("hidden-", str(events))
        message = adapter.get_thread(receipt["thread_id"])["messages"][-1]
        self.assertEqual(message["text"], "done")
        thinking, tool, change, text = message["blocks"]
        self.assertEqual(thinking, {"kind": "thinking", "text": "checking"})
        self.assertEqual((tool["call_id"], tool["name"], tool["status"]), ("u", "Edit", "ok"))
        self.assertTrue(tool["truncated"])
        self.assertLessEqual(len(tool["output"].encode()), 64 << 10)
        self.assertIn("[REDACTED]", tool["output"])
        self.assertEqual(change, {"kind": "file_change", "path": "app.py", "status": "M"})
        self.assertEqual(text, {"kind": "text", "text": "done"})
        path = root / "projects" / "sample" / "stored.jsonl"
        path.parent.mkdir(parents=True)
        original = b"".join(map(ndjson, rows))
        path.write_bytes(original)
        with patch("hyperade_adapter_claude_code._projection.monotonic", return_value=float("inf")):
            self.assertEqual(adapter.get_thread("stored")["messages"], [message])
        self.assertEqual(path.read_bytes(), original)

    def test_write_result_and_complete_text_boundaries_in_live_and_disk_messages(self):
        rows = []
        for key, info in [("new", {"type": "create"}), ("existing", {"type": "update"}), ("unknown", {})]:
            use = {"type": "tool_use", "id": key, "name": "Write", "input": {"file_path": key}}
            output = {"type": "tool_result", "tool_use_id": key, "content": "ok"}
            rows.extend([{"type": "assistant", "message": {"content": [use]}},
                         {"type": "user", "message": {"content": [output]}, "toolUseResult": info}])
        content = [{"type": "text", "text": text} for text in ("", "A", "", "B", "")]
        rows.append({"type": "assistant", "message": {"content": content}})
        adapter, root, _ = self.make_fixture(frames=lambda sid: rows + [result(sid)])
        tid = adapter.start_turn(TurnRequest(prompt="go"))["thread_id"]
        events = self.events_through(adapter, "turn.completed")
        self.assertEqual([e.payload["text"] for e in events if e.type == "turn.delta"], ["A", "\nB"])
        message = adapter.get_thread(tid)["messages"][-1]
        self.assertEqual(message["text"], "A\nB")
        self.assertEqual(message["blocks"][-1], {"kind": "text", "text": "A\nB"})
        self.assertEqual([b["status"] for b in message["blocks"] if b["kind"] == "file_change"], ["A", "M", "M"])
        path = root / "projects" / "sample" / "saved.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"".join(map(ndjson, rows)))
        with patch("hyperade_adapter_claude_code._projection.monotonic", return_value=float("inf")):
            with patch("hyperade_adapter_base.blocks.redact", side_effect=AssertionError("listing projected a tool")):
                self.assertIn("saved", [r["id"] for r in adapter.list_threads()["threads"]])
            self.assertEqual(adapter.get_thread("saved")["messages"], [message])

    def test_empty_text_keeps_streamed_block_indices(self):
        def frames(sid):
            content = [{"type": "text", "text": text} for text in ("", "Alpha", "Beta")]
            return [stream(sid, "content_block_delta", index=1, delta={"type": "text_delta", "text": "Al"}),
                    {"type": "assistant", "message": {"content": content}}, result(sid)]

        adapter, _, _ = self.make_fixture(frames=frames)
        adapter.start_turn(TurnRequest(prompt="go"))
        events = self.events_through(adapter, "turn.completed")
        self.assertEqual(events[-1].payload["text"], "Alpha\nBeta")

    def test_cancellation_publishes_final_tool_status_before_terminal_event(self):
        use = {"type": "tool_use", "id": "pending", "name": "Write", "input": {"file_path": "unknown"}}
        adapter, _, _ = self.make_fixture(hold=True, frames=lambda sid: [
            {"type": "assistant", "message": {"content": [use]}}, result(sid)])
        tid = adapter.start_turn(TurnRequest(prompt="go"))["thread_id"]
        self.events_through(adapter, "turn.block")
        adapter.steer_or_stop(tid, "stop")
        events = self.events_through(adapter, "turn.failed")
        tools = [e.payload["block"] for e in events if e.type == "turn.block"]
        self.assertEqual([t["status"] for t in tools], ["running", "error"])
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["blocks"], [tools[-1]])

    def test_tool_failure_and_blocks_budget_keep_plain_reply(self):
        def frames(sid):
            rows = []
            for index in range(6):
                rows.extend([{"type": "tool_use", "id": str(index), "name": "Write", "input": {"file_path": "bad"}},
                             {"type": "tool_result", "tool_use_id": str(index), "is_error": True,
                              "content": "x" * 70000}])
            return [*rows, result(sid)]

        adapter, _, _ = self.make_fixture(frames=frames)
        tid = adapter.start_turn(TurnRequest(prompt="go"))["thread_id"]
        self.events_through(adapter, "turn.completed")
        message = adapter.get_thread(tid)["messages"][-1]
        self.assertEqual(message["text"], "Hello world")
        self.assertLessEqual(len(json.dumps(message["blocks"]).encode()), 256 << 10)
        self.assertEqual(message["blocks"][0]["status"], "error")
        self.assertNotIn("file_change", [b["kind"] for b in message["blocks"]])

    def test_multiple_assistant_blocks_and_unstreamed_message(self):
        def frames(sid):
            return [stream(sid, "message_start", message={"id": "m1"}),
                    stream(sid, "content_block_delta", index=0, delta={"type": "text_delta", "text": "A"}),
                    assistant(sid, "m1", "A"), stream(sid, "content_block_stop", index=0),
                    stream(sid, "content_block_delta", index=2, delta={"type": "text_delta", "text": "B"}),
                    assistant(sid, "m1", "B"), stream(sid, "content_block_stop", index=2),
                    stream(sid, "message_stop"), assistant(sid, "m2", "C"), result(sid)]

        adapter, _, _ = self.make_fixture(frames=frames)
        adapter.start_turn(TurnRequest(prompt="go"))
        events = self.events_through(adapter, "turn.completed")
        self.assertEqual([e.payload["text"] for e in events if e.type == "turn.delta"], ["A", "B", "C"])

    def test_result_errors_and_nonzero_exit(self):
        for frames, code in ((lambda sid: [result(sid, error=True)], 0), (lambda sid: [result(sid)], 7)):
            with self.subTest(code=code):
                adapter, _, _ = self.make_fixture(frames=frames, code=code)
                handle = adapter.start_turn(TurnRequest(prompt="go"))["thread_id"]
                events = self.events_through(adapter, "turn.failed")
                self.assertNotIn("turn.completed", [e.type for e in events])
                self.assertFalse(events[-1].payload["cancelled"])
                self.assertFalse(adapter.get_thread(handle)["running"])

    def test_disconnect_before_result_releases_remapped_session(self):
        adapter, _, calls = self.make_fixture(remap_session=True, code=1, frames=lambda sid: [
            {"type": "system", "subtype": "init", "session_id": sid},
            {"type": "tool_use", "id": "pending", "name": "Read"}, b'{"type":"result"'])
        initial = adapter.start_turn(TurnRequest("go"))["thread_id"]
        events = self.events_through(adapter, "turn.failed")
        canonical = events[-1].thread_id
        self.assertNotEqual(initial, canonical)
        self.assertFalse(events[-1].payload["cancelled"])
        self.assertTrue(calls[0][2].exited.is_set())
        self.assertFalse(adapter.get_thread(initial)["running"])
        self.assertEqual([e.payload["block"]["status"] for e in events if e.type == "turn.block"], ["running", "error"])
        adapter.start_turn(TurnRequest("retry", thread_id=initial))
        self.assertEqual(calls[1][0][-2:], ["--resume", canonical])

    def test_exit_with_inherited_pipes_drains_results_and_releases_room_once(self):
        for inherit in (("stdout",), ("stderr",), ("stdout", "stderr")):
            with self.subTest(inherit=inherit):
                launch = self.room_launch()
                token = "rmtok-" + "4" * 64
                text = "雪 " + token + " final"
                adapter, _, calls = self.make_fixture(
                    remap_session=True, exit_timeout=.2, inherit=inherit, noise=b"x" * (128 << 10),
                    frames=lambda sid: [assistant(sid, "msg", text), dict(result(sid), result=text)])
                tid = adapter.start_turn(TurnRequest("go", room_mcp=launch))["thread_id"]
                _, options, child = calls[0]
                try:
                    self.assertTrue(child.exited.wait(2))
                    events = self.events_through(adapter, "turn.completed")
                    detail = adapter.get_thread(tid)
                    self.assertEqual(events[-1].payload["text"], "雪 [REDACTED] final")
                    self.assertEqual(detail["messages"][-1]["text"], events[-1].payload["text"])
                    self.assertFalse(detail["running"] or adapter._active)
                    self.assertFalse(Path(options["env"]["CLAUDE_CONFIG_DIR"]).exists())
                    self.assertNotIn(token, repr((detail, events)))
                    deadline = monotonic() + 2
                    while not child.stderr.closed and monotonic() < deadline:
                        sleep(.01)
                    self.assertTrue(child.stdout.closed and child.stderr.closed)
                    self.assertEqual([e.type for e in events if e.type in ("turn.failed", "turn.completed")],
                                     ["turn.completed"])
                finally:
                    for pipe in child.inherited:
                        pipe.close()

    def test_inherited_pipes_do_not_turn_nonzero_exit_into_success(self):
        adapter, _, calls = self.make_fixture(inherit=("stdout", "stderr"), code=9, exit_timeout=.2,
                                              frames=lambda sid: [assistant(sid, "msg", "draft")])
        tid = adapter.start_turn(TurnRequest("go"))["thread_id"]
        child = calls[0][2]
        try:
            events = self.events_through(adapter, "turn.failed")
            self.assertIn("status 9", events[-1].payload["error"])
            self.assertFalse(adapter.get_thread(tid)["running"])
            self.assertNotIn("turn.completed", [e.type for e in events])
        finally:
            for pipe in child.inherited:
                pipe.close()

    def test_stdout_eof_terminates_live_child_and_releases_remapped_session(self):
        def frames(sid):
            if calls:
                return [result(sid)]
            return [{"type": "system", "subtype": "init", "session_id": sid},
                    {"type": "tool_use", "id": "pending", "name": "Read"}, MockProcess.HOLD_AFTER_EOF]

        adapter, _, calls = self.make_fixture(remap_session=True, exit_timeout=0.05, frames=frames)
        initial = adapter.start_turn(TurnRequest("go"))["thread_id"]
        child = calls[0][2]
        self.assertTrue(child.exited.wait(2))
        self.assertEqual(child.prompt, b"go")
        self.assertEqual(child.wait_timeouts[0], 0.05)
        self.assertTrue(child.stdout.closed and child.terminated)
        events = self.events_through(adapter, "turn.failed")
        canonical = events[-1].thread_id
        self.assertNotEqual(initial, canonical)
        self.assertEqual(events[-1].payload["error"], "Claude Code stream interrupted")
        self.assertFalse(events[-1].payload["cancelled"])
        self.assertEqual([e.payload["block"]["status"] for e in events if e.type == "turn.block"], ["running", "error"])
        self.assertFalse(adapter.get_thread(initial)["running"])
        retry = adapter.start_turn(TurnRequest("retry", thread_id=initial))
        self.assertEqual(retry["thread_id"], canonical)
        self.assertEqual(calls[1][0][-2:], ["--resume", canonical])
        events = self.events_through(adapter, "turn.completed")
        self.assertEqual([e.type for e in events if e.type in ("turn.failed", "turn.completed")],
                         ["turn.failed", "turn.completed"])

    def test_exit_zero_without_result(self):
        adapter, _, _ = self.make_fixture(frames=lambda sid: [assistant(sid, "m", "via exit")])
        adapter.start_turn(TurnRequest(prompt="go"))
        self.assertEqual(self.events_through(adapter, "turn.completed")[-1].payload["text"], "via exit")

    def test_windows_launchers_do_not_interpret_prompt_or_shell_arguments(self):
        cli = r"C:\Program Files (x86)\Claude\claude.cmd"
        system = Path(r"C:\Windows\System32")
        command = _windows_command([cli, "-p", "--model", "sonnet[1m]"], system)
        self.assertIn(f'/d /v:off /s /c ""{cli}" -p --model sonnet[1m]"', command)
        ps = _windows_command([cli[:-3] + "ps1", "-p"], system)
        self.assertEqual(ps[1:], ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", cli[:-3] + "ps1", "-p"])
        for arg in ('a & echo BAD', '"', '%NAME%', '!name!', '\n'):
            with self.subTest(arg=arg), self.assertRaises(AdapterError):
                _windows_command([cli, "--model", arg], system)

    @unittest.skipUnless(os.name == "nt", "Windows launcher discovery")
    def test_discover_windows_ps1_without_pathext_entry(self):
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "claude.ps1"
            script.touch()
            with patch.dict(os.environ, {"PATH": tmp, "PATHEXT": ".EXE;.CMD"}):
                adapter = ClaudeCodeAdapter(projects_dir=Path(tmp) / "projects")
                self.addCleanup(adapter.close)
                self.assertEqual(adapter.health()["cli_path"], str(script))
                self.assertTrue(adapter.health()["online"])

    def test_stream_usage_passthrough_and_zero_fabrication(self):
        # 1. Standard frames with no usage never fabricate turn.metrics or token meta.
        plain_adapter, _, _ = self.make_fixture()
        plain_tid = plain_adapter.start_turn(TurnRequest("plain"))["thread_id"]
        plain_events = self.events_through(plain_adapter, "turn.completed")
        self.assertFalse([e for e in plain_events if e.type == "turn.metrics"])
        plain_meta = plain_adapter.get_thread(plain_tid)["messages"][-1].get("meta", {})
        self.assertNotIn("input_tokens", plain_meta)
        self.assertNotIn("output_tokens", plain_meta)

        # 2. Adversarial invalid usage fields are strictly rejected.
        bad_adapter, _, _ = self.make_fixture(frames=lambda sid: [
            stream(sid, "message_start", message={"id": "m", "usage": {"input_tokens": True, "output_tokens": -1}}),
            dict(result(sid), usage={"input_tokens": "50", "output_tokens": 2.5}, duration_ms="fast"),
        ])
        bad_adapter.start_turn(TurnRequest("bad"))
        bad_events = self.events_through(bad_adapter, "turn.completed")
        self.assertFalse([e for e in bad_events if e.type == "turn.metrics"])

        # 3. Single-sided stream_event + final result usage pass through cleanly without fabricating 0.
        def frames(sid):
            return [
                {"type": "system", "subtype": "init", "session_id": sid, "model": "claude-sonnet"},
                stream(sid, "message_start", message={"id": "m1", "content": [], "usage": {"input_tokens": 120}}),
                stream(sid, "content_block_delta", index=0, delta={"type": "text_delta", "text": "Hi"}),
                stream(sid, "message_delta", delta={}, usage={"output_tokens": 35}),
                dict(result(sid), result="Hi", duration_ms=420, usage={"input_tokens": 120, "output_tokens": 40}),
            ]
        adapter, _, _ = self.make_fixture(frames=frames)
        receipt = adapter.start_turn(TurnRequest("go"))
        events = self.events_through(adapter, "turn.completed")
        metrics = [e.payload for e in events if e.type == "turn.metrics"]
        self.assertEqual(len(metrics), 3)
        self.assertTrue(all(m["turn_id"] == receipt["turn_id"] for m in metrics))
        self.assertEqual(metrics[0]["input_tokens"], 120)
        self.assertNotIn("output_tokens", metrics[0])
        self.assertEqual(metrics[1]["output_tokens"], 35)
        self.assertNotIn("input_tokens", metrics[1])
        self.assertEqual((metrics[2]["input_tokens"], metrics[2]["output_tokens"], metrics[2]["duration_ms"]), (120, 40, 420))
        meta = adapter.get_thread(receipt["thread_id"])["messages"][-1]["meta"]
        self.assertEqual((meta["input_tokens"], meta["output_tokens"], meta["duration_ms"]), (120, 40, 420))

    def test_native_quota_error_classification_and_normal_error_fidelity(self):
        quota_cases = (
            ("result_429", lambda sid: [dict(result(sid, error=True), result="API Error: 429 Too Many Requests")], 0, b""),
            ("result_subtype", lambda sid: [dict(result(sid, error=True), subtype="usage_limit_exceeded", result="Limit hit")], 0, b""),
            ("result_error_obj", lambda sid: [dict(result(sid, error=True), error={"type": "rate_limit_error", "message": "Try later"})], 0, b""),
            ("error_frame", lambda sid: [{"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limited"}}], 1, b""),
            ("stderr_429", lambda sid: [], 1, b"Error: HTTP 429 Too Many Requests\n"),
            ("stderr_bare_429", lambda sid: [], 1, b"429\n"),
        )
        for label, frames, code, noise in quota_cases:
            with self.subTest(case=label):
                adapter, _, _ = self.make_fixture(frames=frames, code=code, noise=noise)
                adapter.start_turn(TurnRequest("go"))
                failed = self.events_through(adapter, "turn.failed")[-1]
                self.assertEqual(failed.payload.get("code"), "rate_limited")
                self.assertFalse(failed.payload["cancelled"])

        normal_cases = (
            ("syntax_line_429", lambda sid: [dict(result(sid, error=True), result="Syntax error on line 429")], 0, b""),
            ("negated_rate_limit", lambda sid: [dict(result(sid, error=True), result="not rate limited")], 0, b""),
            ("stderr_return_code", lambda sid: [], 1, b"process returned code 429\n"),
            ("stderr_disk_quota", lambda sid: [], 1, b"disk quota exceeded\n"),
        )
        for label, frames, code, noise in normal_cases:
            with self.subTest(case=label):
                adapter, _, _ = self.make_fixture(frames=frames, code=code, noise=noise)
                adapter.start_turn(TurnRequest("go"))
                failed = self.events_through(adapter, "turn.failed")[-1]
                self.assertNotEqual(failed.payload.get("code"), "rate_limited")
                self.assertFalse(failed.payload["cancelled"])

        # User cancellation must never be classified as rate_limited even if stderr mentions 429.
        cancel_adapter, _, _ = self.make_fixture(hold=True, noise=b"HTTP 429 retry\n")
        tid = cancel_adapter.start_turn(TurnRequest("hold"))["thread_id"]
        self.events_through(cancel_adapter, "turn.delta")
        cancel_adapter.steer_or_stop(tid, "stop")
        cancelled = self.events_through(cancel_adapter, "turn.failed")[-1]
        self.assertTrue(cancelled.payload["cancelled"])
        self.assertNotIn("code", cancelled.payload)

    def test_production_line_budget(self):
        package = Path(__file__).resolve().parents[1] / "hyperade_adapter_claude_code"
        count = sum(len(p.read_bytes().splitlines()) for p in package.rglob("*.py"))
        self.assertGreater(count, 0)
        self.assertLessEqual(count, 450, f"Claude Code production Python has {count} lines")


if __name__ == "__main__":
    unittest.main()
