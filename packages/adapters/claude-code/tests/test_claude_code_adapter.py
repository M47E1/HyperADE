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
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from hyperade_adapter_base import AdapterContractMixin, AdapterError, TurnRequest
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

    def __init__(self, session, *, frames=None, hold=False, stubborn=False, code=0, noise=b""):
        read_in, write_in = os.pipe()
        read_out, write_out = os.pipe()
        read_err, write_err = os.pipe()
        self.stdin = os.fdopen(write_in, "wb")
        self.stdout = os.fdopen(read_out, "rb")
        self.stderr = os.fdopen(read_err, "rb")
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
    def test_structured_stream_and_full_message_deduplicate_and_redact(self):
        def frames(sid):
            thought = {"type": "thinking", "thinking": "password=dummy-claude-thinking"}
            tool = {"type": "tool_use", "id": "call", "name": "Read", "input": {"opaque": "dummy-claude-input"}}
            answer = {"type": "text", "text": "Reply"}
            full = assistant(sid, "m", "Reply")
            full["message"]["content"] = [thought, tool, answer]
            tool_result = {"type": "tool_result", "tool_use_id": "call", "is_error": True,
                           "content": [{"type": "text",
                                        "text": "api_key=dummy-claude-output\n" + "\u754c" * 24000}]}
            return [
                stream(sid, "message_start", message={"id": "m", "model": "fixture-model"}),
                stream(sid, "content_block_start", index=0, content_block={"type": "thinking", "thinking": ""}),
                stream(sid, "content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "password=dummy-"}),
                stream(sid, "content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "claude-thinking"}),
                stream(sid, "content_block_stop", index=0),
                stream(sid, "content_block_start", index=1, content_block=tool),
                stream(sid, "content_block_start", index=2, content_block={"type": "text", "text": ""}),
                stream(sid, "content_block_delta", index=2, delta={"type": "text_delta", "text": "Reply"}),
                full,
                {"type": "user", "session_id": sid, "message": {"content": [tool_result]}},
                dict(result(sid), usage={"input_tokens": 12, "output_tokens": 5}, duration_ms=23),
            ]

        adapter, *_ = self.make_fixture(frames=frames)
        receipt = adapter.start_turn(TurnRequest("Test", effort="high"))
        events = self.events_through(adapter, "turn.completed")
        packets = [e.payload for e in events if e.type == "turn.block"]
        self.assertEqual([(p["op"], p["block"]["kind"]) for p in packets],
                         [("append", "thinking"), ("append", "tool_call"),
                          ("append", "text"), ("upsert", "tool_call")])
        tool = packets[-1]["block"]
        self.assertEqual((tool["call_id"], tool["name"], tool["status"]), ("call", "Read", "error"))
        self.assertTrue(tool["truncated"])
        self.assertIn("[REDACTED]", tool["output"])
        self.assertTrue(tool["output"].endswith("\u754c"))
        self.assertLessEqual(len(tool["output"].encode("utf-8")), 64 << 10)
        self.assertNotIn("dummy-claude-", str(events))
        self.assertEqual([e.payload["text"] for e in events if e.type == "turn.delta"], ["Reply"])
        detail = adapter.get_thread(receipt["thread_id"])["messages"][-1]
        self.assertEqual(detail["text"], "Reply")
        self.assertEqual(detail["blocks"][1], tool)
        self.assertEqual(detail["meta"], {"model": "fixture-model", "effort": "high",
                                          "input_tokens": 12, "output_tokens": 5, "duration_ms": 23})
        self.assertEqual([e.payload["meta"] for e in events if e.type == "turn.metrics"], [detail["meta"]])

    def make_adapter(self):
        return self.make_fixture()[0]

    def make_fixture(self, *, permission_mode=None, remap_session=False, **script):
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
        adapter = ClaudeCodeAdapter(cli_path=executable, projects_dir=root / "projects",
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

    def test_soft_steer_resumes_same_session_with_model_and_effort(self):
        adapter, _, calls = self.make_fixture(remap_session=True, hold=True)
        self.assertEqual(adapter.health()["steer_mode"], "restart")
        self.assertEqual(adapter.list_models()["efforts"], ["low", "medium", "high", "max"])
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
        self.assertEqual(first_thread["messages"][1], {"role": "assistant", "text": "Earlier answer",
                                                       "blocks": [{"kind": "text", "text": "Earlier answer"}]})
        self.assertEqual(calls, [])
        adapter.start_turn(TurnRequest(prompt="continue", thread_id="first"))
        self.events_through(adapter, "turn.completed")
        self.assertEqual(calls[0][1]["cwd"], str(cwd))
        after = adapter.get_thread("first")
        self.assertEqual(after["messages"][:2], first_thread["messages"])
        self.assertEqual([m["text"] for m in after["messages"][-2:]], ["continue", "Hello world"])
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in project.iterdir()}, before)

    def test_reopen_reconstructs_structured_history_with_redacted_linked_tool_results(self):
        adapter, root, calls = self.make_fixture()
        project = root / "projects" / "encoded"
        project.mkdir(parents=True)
        path = project / "history.jsonl"
        credential = "fixture@part#other&tail"
        output = f"token={credential}\n" + "\u754c" * 26000
        rows = [
            {"type": "user", "message": {"content": "Check saved turn"}},
            {"type": "assistant", "message": {"content": [
                {"type": "thinking", "thinking": f"secret={credential}; checking"},
                {"type": "text", "text": "Previous answer"},
                {"type": "tool_use", "id": "fixture-call", "name": "Read", "input": {"internal": credential}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "fixture-call", "is_error": True,
                 "content": [{"type": "text", "text": output}]},
            ]}},
            {"type": "assistant", "isSidechain": True, "message": {"content": "Not part of the thread"}},
        ]
        raw = b"".join(map(ndjson, rows))
        self.assertGreater(len(raw), 64 << 10)  # The result line crosses the former head/tail seam.
        path.write_bytes(raw)
        stamp = path.stat().st_mtime_ns
        user, message = adapter.get_thread("history")["messages"]
        self.assertEqual(user, {"role": "user", "text": "Check saved turn"})
        self.assertEqual(message["text"], "Previous answer")
        thinking, text, tool = message["blocks"]
        self.assertEqual(thinking, {"kind": "thinking", "text": "secret=[REDACTED]; checking"})
        self.assertEqual(text, {"kind": "text", "text": "Previous answer"})
        self.assertEqual((tool["kind"], tool["call_id"], tool["name"], tool["status"]),
                         ("tool_call", "fixture-call", "Read", "error"))
        self.assertTrue(tool["truncated"])
        self.assertIn("token=[REDACTED]\n", tool["output"])
        self.assertLessEqual(len(tool["output"].encode("utf-8")), 64 << 10)
        self.assertNotIn(credential, json.dumps(message))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns, calls), (raw, stamp, []))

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
            self.assertEqual(adapter.get_thread("long")["messages"][-1]["text"], "Tail")
            with session.open("ab") as out:
                out.write(ndjson(assistant("long", "next", "Appended")))
            self.assertEqual(adapter.get_thread("long")["messages"][-1]["text"], "Tail")
            clock.return_value = 13
            self.assertEqual(adapter.get_thread("long")["messages"][-1]["text"], "Appended")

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

    def test_production_line_budget(self):
        package = Path(__file__).resolve().parents[1] / "hyperade_adapter_claude_code"
        count = sum(len(p.read_bytes().splitlines()) for p in package.rglob("*.py"))
        self.assertGreater(count, 0)
        self.assertLessEqual(count, 450, f"Claude Code production Python has {count} lines")


if __name__ == "__main__":
    unittest.main()
