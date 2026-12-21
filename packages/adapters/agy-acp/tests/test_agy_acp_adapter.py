import json
import os
import sys
import tempfile
import unittest
from itertools import islice
from pathlib import Path
from subprocess import TimeoutExpired, run
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_adapter_acp import AcpAdapter
from hyperade_adapter_acp.transport import AcpClient
from hyperade_adapter_agy_acp import AgyAcpAdapter
from hyperade_adapter_agy_acp import store
from hyperade_adapter_agy_acp.transport import MAX_LINE
from hyperade_adapter_base import AdapterContractMixin, AdapterError, TurnRequest


class TranscriptPaths(unittest.TestCase):
    def test_missing_path_method_on_old_and_new_windows_and_posix(self):
        transcripts = store.TranscriptStore(Path.cwd())
        check = Mock(return_value=True)
        platform = SimpleNamespace(name="nt", path=SimpleNamespace(isreserved=check))
        with patch.object(store, "os", platform), patch.object(Path, "is_reserved", property(), create=True):
            with self.assertRaises(OSError):
                transcripts._transcript("blocked")
            check.assert_called_once_with("blocked")
            del platform.path.isreserved
            for name in ("CON", "prn.abc", "NUL", "aux.0", "COM1", "com9", "lpt1.x", "LPT9", "test."):
                with self.subTest(name=name), self.assertRaises(OSError):
                    transcripts._transcript(name)
            self.assertIn("COM10", transcripts._transcript("COM10").parts)
            platform.name = "posix"
            self.assertIn("CON", transcripts._transcript("CON").parts)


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
                    handler(source, output)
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
            raise TimeoutExpired("fake acp", timeout)
        return 0


class FakeAcp:
    def __init__(self):
        self.argv, self.received = [], []
        self.hold = self.drop = self.malformed = self.ask_client = self.auth = False
        self.cancel_error = False
        self.image = False
        self.serial = 0

    def spawn(self, argv, **kwargs):
        self.argv.append(argv)

        def handler(source, output):
            prompts = {}

            def send(**message):
                output.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
                output.flush()

            def update(tid, kind, **fields):
                send(method="session/update", params={
                    "sessionId": tid, "update": dict(fields, sessionUpdate=kind),
                })

            for line in source:
                msg = json.loads(line)
                self.received.append(msg)
                method, p, request = msg.get("method"), msg.get("params", {}), msg.get("id")
                result = {}
                if method == "initialize":
                    result = {"protocolVersion": 1, "agentCapabilities": {
                        "loadSession": True, "promptCapabilities": {"image": self.image},
                    }}
                elif method == "session/new":
                    if self.auth:
                        send(id=request, error={"code": -32000, "message": "Authentication required"})
                        continue
                    self.serial += 1
                    result = {"sessionId": f"session-{self.serial}", "configOptions": [
                        {"id": "model", "category": "model", "type": "select", "currentValue": "default",
                         "options": [{"value": "default", "name": "Fixture Default"}, {"value": "choice", "name": "Choice"}]},
                        {"id": "thought", "category": "thought_level", "type": "select", "currentValue": "low",
                         "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]},
                    ]}
                elif method == "session/load":
                    update(p["sessionId"], "agent_message_chunk", content={"type": "text", "text": "Replay"})
                elif method == "session/prompt":
                    tid = p["sessionId"]
                    if self.drop:
                        self.drop = False
                        return
                    if self.malformed:
                        output.write(b'{"jsonrpc":"2.0","jsonrpc":"2.0","method":"session/update"}\n')
                        output.flush()
                        continue
                    update("other-session", "agent_message_chunk", content={"type": "text", "text": "Ignore"})
                    update(tid, "agent_thought_chunk", content={"type": "text", "text": "Thinking"})
                    update(tid, "tool_call", toolCallId="tool-1", title="Example")
                    update(tid, "tool_call_update", toolCallId="tool-1", status="completed")
                    update(tid, "agent_message_chunk", content={"type": "text", "text": "Reply"})
                    if self.ask_client:
                        send(id="peer", method="session/request_permission", params={"sessionId": tid})
                    if self.hold:
                        prompts[tid] = request
                        continue
                    result = {"stopReason": "end_turn"}
                elif method == "session/cancel":
                    rid = prompts.pop(p["sessionId"])
                    if self.cancel_error:
                        send(id=rid, error={"code": -32800, "message": "Request cancelled"})
                    else:
                        send(id=rid, result={"stopReason": "cancelled"})
                    continue
                elif method is None:
                    continue
                elif method != "session/set_config_option":
                    send(id=request, error={"code": -32601, "message": "Method not found"})
                    continue
                send(id=request, result=result)

        return PipeProcess(handler)


class AcpTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self, **options):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.brain = self.root / "brain"
        self.fake = FakeAcp()
        for tid in ("saved-1", "saved-2"):
            self._write(tid, b'{"type":"USER_INPUT","text":"Hello"}\n'
                            b'{"type":"PLANNER_RESPONSE","text":"Hi"}\n')
        adapter = AgyAcpAdapter(exe=str(Path(sys.executable).resolve()), app_data_dir=self.root, brain_dir=self.brain,
                                workspace_roots=(self.root,), spawn=self.fake.spawn,
                                timeout=2, prompt_timeout=2, **options)
        self.addCleanup(adapter.close)
        return adapter

    def _write(self, tid, data):
        path = self.brain / tid / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_image_capability_is_inherited(self):
        for supported in (False, True):
            with self.subTest(supported=supported):
                adapter = self.make_adapter()
                self.fake.image = supported
                image = self.root / "pixel.png"
                image.write_bytes(b"pixel")
                media = {"media_id": "fixture", "name": image.name, "path": str(image), "mime": "image/png", "size": 5}
                adapter.start_turn(TurnRequest("Look", attachments=(media,)))
                self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
                content = next(row["params"]["prompt"] for row in self.fake.received if row.get("method") == "session/prompt")
                self.assertEqual([item["type"] for item in content], ["text", "image"] if supported else ["text"])
                self.assertEqual(json.dumps(str(image)) in content[0]["text"], not supported)
    def _until(self, predicate):
        end = monotonic() + 2
        while not predicate():
            if monotonic() >= end:
                self.fail("Timed out waiting for the fake ACP peer")
            sleep(0.005)

    def _events(self, adapter):
        return list(islice(adapter.stream_events(), adapter.events.latest_seq()))

    def test_projection_partial_append_and_same_size_prefix_rewrite(self):
        adapter = self.make_adapter()
        draft = b'{"type":"USER_INPUT","text":" draft "}\n'
        first = draft + b'not-json\n{"type":"SYSTEM","text":"not a message"}\n'
        path = self._write("tail", first)
        self.assertEqual(adapter.get_thread("tail")["messages"], [{"role": "user", "text": "draft"}])
        with path.open("ab") as out:
            out.write(b'{"type":"PLANNER_RESPONSE","data":{"text":"Answer')
        self.assertEqual(len(adapter.get_thread("tail")["messages"]), 1)
        with path.open("ab") as out:
            out.write(b'"}}\n')
        self.assertEqual(adapter.get_thread("tail")["messages"][-1]["text"], "Answer")
        info = path.stat()
        with path.open("r+b") as out:
            out.write(draft.replace(b"draft", b"fresh"))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual([r["text"] for r in adapter.get_thread("tail")["messages"]], ["fresh", "Answer"])
        self.assertEqual(self.fake.argv, [])

    def test_complete_oversized_line_is_skipped_after_partial_append(self):
        adapter = self.make_adapter()
        first = b'{"type":"USER_INPUT","text":"First"}\n'
        path = self._write("oversized", first + b"x" * (MAX_LINE + 65_536))
        self.assertEqual([row["text"] for row in adapter.get_thread("oversized")["messages"]], ["First"])
        self.assertEqual(adapter.store.cache["oversized"][0], len(first))
        with path.open("ab") as out:
            out.write(b'\n{"type":"PLANNER_RESPONSE","text":"After"}\n')
        for _ in range(2):
            self.assertEqual([row["text"] for row in adapter.get_thread("oversized")["messages"]],
                             ["First", "After"])
            self.assertEqual(adapter.store.cache["oversized"][0], path.stat().st_size)

    def test_rejects_path_traversal_and_hard_link_even_after_caching(self):
        adapter = self.make_adapter()
        td = adapter.get_thread("saved-1")
        self.assertEqual(td["id"], "saved-1")
        original = self.brain / "saved-1" / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            os.link(original, self.root / "second-link")
        except OSError as exc:
            self.skipTest(f"Filesystem does not allow hard links: {exc}")
        for tid in ("../saved-1", str(original), "saved-1"):
            with self.assertRaises(AdapterError) as error:
                adapter.get_thread(tid)
            self.assertEqual(error.exception.status, 404)

    def test_rejects_linked_transcript_parent(self):
        adapter = self.make_adapter()
        link, target = self.brain / "linked", self.brain / "saved-1"
        if os.name == "nt":
            run(["cmd.exe", "/d", "/c", "mklink", "/J", link.name, target.name],
                cwd=self.brain, check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            os.symlink(target, link, target_is_directory=True)
            self.addCleanup(link.unlink)
        self.assertTrue((link / ".system_generated" / "logs" / "transcript.jsonl").is_file())
        with self.assertRaises(AdapterError) as error:
            adapter.get_thread("linked")
        self.assertEqual(error.exception.status, 404)
        self.assertNotIn("linked", {row["id"] for row in adapter.list_threads()["threads"]})

    def test_cancel_and_server_request_rejection(self):
        adapter = self.make_adapter()
        self.assertTrue(adapter.health()["online"])
        self.assertFalse(adapter.health()["connected"])
        self.fake.hold = self.fake.ask_client = True
        tid = adapter.start_turn(TurnRequest("Hello", thread_id="saved-1"))["thread_id"]
        self.assertEqual(self.fake.argv[0][1:], ["acp", "--app-data-dir", str(self.root)])
        self.assertEqual(self.fake.received[0]["params"], {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "hyperade", "version": "1.2.0"},
        })
        with self.assertRaises(AdapterError) as error:
            adapter.start_turn(TurnRequest("Second prompt", thread_id=tid))
        self.assertEqual(error.exception.code, "session_busy")
        self._until(lambda: any(m.get("id") == "peer" for m in self.fake.received))
        answer = next(m for m in self.fake.received if m.get("id") == "peer")
        self.assertEqual(answer["error"]["code"], -32601)
        adapter.steer_or_stop(tid, "stop")
        self._until(lambda: not adapter.get_thread(tid)["running"])
        cancel = next(m for m in self.fake.received if m.get("method") == "session/cancel")
        self.assertNotIn("id", cancel)
        self.assertEqual(cancel["params"], {"sessionId": tid})
        events = self._events(adapter)
        self.assertEqual([e.payload["status"] for e in events if e.type == "turn.completed"], ["cancelled"])
        self.assertEqual([e.payload["sessionUpdate"] for e in events if e.type == "turn.delta"],
                         ["agent_thought_chunk", "tool_call", "tool_call_update", "agent_message_chunk"])
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], "Reply")

    def test_permission_bypass_requires_explicit_opt_in(self):
        adapter = self.make_adapter()
        opted_in = AgyAcpAdapter(exe=str(Path(sys.executable).resolve()), app_data_dir=self.root, spawn=self.fake.spawn,
                                 skip_permissions=True)
        self.addCleanup(opted_in.close)
        path = Path(__file__).parents[3] / "protocol/fixtures/execution_policy.json"
        spec = json.loads(path.read_text("utf-8"))["adapters"]["agy-acp"]
        self.assertEqual(adapter.policy_support, spec["policy_support"])
        self.assertEqual(opted_in.health()["policy_support"], spec["policy_support"] | spec["skip_permissions"])
        self.assertNotIn("--dangerously-skip-permissions", adapter.client.argv)
        opted_in.client.connection()
        self.assertEqual(self.fake.argv[0][-1], "--dangerously-skip-permissions")

    def test_advisory_native_transcript_matches_clean_history_across_restart(self):
        adapter = self.make_adapter(skip_permissions=True)
        self.fake.hold = True
        tid = adapter.start_turn(TurnRequest("first", execution_policy="read_only"))["thread_id"]
        native = []
        for text in ("first", "next"):
            if native:
                adapter.steer_or_stop(tid, "steer", text)
            self._until(lambda: adapter.get_thread(tid)["messages"][-1]["text"] == "Reply")
            sent = [m["params"]["prompt"][0]["text"] for m in self.fake.received if m.get("method") == "session/prompt"][-1]
            self.assertTrue(sent.endswith("\n\n" + text))
            native.extend([dict(type="USER_INPUT", text=sent), dict(type="PLANNER_RESPONSE", text="Reply")])
            self._write(tid, b"".join((json.dumps(row) + "\n").encode() for row in native))
            self.assertEqual([m["text"] for m in adapter.get_thread(tid)["messages"]],
                             ["first", "Reply", "next", "Reply"][:len(native)])
        adapter.steer_or_stop(tid, "stop")

    def test_set_mode_method_not_found_still_prompts(self):
        adapter = self.make_adapter()
        path = Path(__file__).parents[3] / "protocol/fixtures/execution_policy.json"
        spec = json.loads(path.read_text("utf-8"))["adapters"]["agy-acp"]
        for policy, rpc in spec["rpc"].items():
            tid = adapter.start_turn(TurnRequest("test", execution_policy=policy))["thread_id"]
            calls = [m["params"] for m in self.fake.received
                     if m.get("method") == "session/set_mode" and m["params"]["sessionId"] == tid]
            self.assertEqual(calls, [{"sessionId": tid, "modeId": rpc["mode_role"]}] if rpc else [])

    def test_delegates_to_common_acp_and_keeps_native_history(self):
        from hyperade_adapter_agy_acp.store import TranscriptStore

        adapter = self.make_adapter()
        self.assertIsInstance(adapter, AcpAdapter)
        self.assertIsInstance(adapter.client, AcpClient)
        self.assertIsInstance(adapter.store, TranscriptStore)
        self.assertTrue(adapter.capabilities["approvals"])

    def test_soft_steer_waits_for_cancel_then_restarts_in_same_session(self):
        for cancel_error in (False, True):
            with self.subTest(cancel_error=cancel_error):
                adapter = self.make_adapter()
                self.assertEqual(adapter.health()["steer_mode"], "restart")
                self.assertEqual(adapter.list_models()["efforts"], ["low", "medium", "high"])
                self.assertEqual(self.fake.argv, [])
                self.fake.hold, self.fake.cancel_error = True, cancel_error
                first = adapter.start_turn(TurnRequest("Initial", model="choice", effort="high"))
                tid = first["thread_id"]
                self.assertEqual(adapter.list_models()["default_model"], "default")
                self.assertEqual(adapter.list_models()["efforts"], ["low", "high"])
                with self.assertRaises(AdapterError) as error:
                    adapter.steer_or_stop(tid, "steer", " ")
                self.assertEqual(error.exception.status, 400)
                next_turn = adapter.steer_or_stop(tid, "steer", "Narrow scope")
                self.assertEqual(next_turn, {"ok": True, "mode": "restart", "thread_id": tid,
                                             "turn_id": next_turn["turn_id"]})
                self.assertNotEqual(next_turn["turn_id"], first["turn_id"])
                self._until(lambda: sum(m.get("method") == "session/prompt" for m in self.fake.received) == 2)
                calls = self.fake.received
                self.assertEqual(self.fake.serial, 1)
                self.assertEqual([m["params"]["value"] for m in calls if m.get("method") == "session/set_config_option"],
                                 ["choice", "high", "choice", "high"])
                self.assertEqual([m["params"]["prompt"][0]["text"] for m in calls if m.get("method") == "session/prompt"],
                                 ["Initial", "Narrow scope"])
                events = [e for e in self._events(adapter) if e.type in ("turn.started", "turn.completed", "turn.failed")]
                self.assertEqual([e.type for e in events], ["turn.started", "turn.completed", "turn.started"])
                self.assertEqual(events[1].payload, {"status": "cancelled", "turn_id": first["turn_id"]})
                self.assertEqual([m["text"] for m in adapter.get_thread(tid)["messages"] if m["role"] == "user"],
                                 ["Initial", "Narrow scope"])

    @unittest.skipUnless(os.name == "nt", "Windows launcher discovery")
    def test_windows_discovery_ignores_cwd_and_relative_paths(self):
        self.make_adapter()
        relative, trusted = self.root / "relative", self.root / "trusted"
        relative.mkdir()
        trusted.mkdir()
        for directory in (self.root, relative, trusted):
            (directory / "agy.exe").touch()
        cwd = os.getcwd()
        try:
            os.chdir(self.root)
            with patch.dict(os.environ, {"PATH": r".;relative", "PATHEXT": ".EXE"}):
                self.assertIsNone(AgyAcpAdapter().exe)
                self.assertIsNone(AgyAcpAdapter(exe="relative/agy.exe").exe)
                with patch.dict(os.environ, {"PATH": f".;relative;{trusted}"}):
                    self.assertEqual(Path(AgyAcpAdapter().exe), trusted / "agy.exe")
        finally:
            os.chdir(cwd)

    def test_strict_json_rejects_duplicate_keys(self):
        adapter = self.make_adapter()
        self.fake.malformed = True
        adapter.start_turn(TurnRequest("hello"))
        self._until(lambda: any(e.type == "turn.failed" for e in self._events(adapter)))
        failure = next(e for e in self._events(adapter) if e.type == "turn.failed")
        self.assertEqual(failure.payload["code"], "protocol_error")
        self.assertFalse(adapter.health()["connected"])

    def test_disconnect_never_replays_prompt(self):
        adapter = self.make_adapter()
        old = adapter.client.connection()
        self.fake.drop = True
        req = TurnRequest("Only once", request_id="retry-key")
        accepted = adapter.start_turn(req)
        self._until(lambda: any(e.type == "turn.failed" for e in self._events(adapter)))
        self._until(lambda: adapter.sessions[accepted["thread_id"]]["conn"] is None)
        for worker in old.workers:
            worker.join(timeout=2)
        self.assertTrue(all(pipe.closed for pipe in (old.proc.stdin, old.proc.stdout, old.proc.stderr)))
        self.assertTrue(old.outbox.empty())
        self.assertEqual(adapter.start_turn(req), accepted)
        self.assertEqual(len(self.fake.argv), 1)
        adapter.start_turn(TurnRequest("Separate request", thread_id=accepted["thread_id"]))
        self._until(lambda: any(e.type == "turn.completed" for e in self._events(adapter)))
        self.assertEqual(len(self.fake.argv), 2)
        self.assertEqual(sum(m.get("method") == "session/load" for m in self.fake.received), 1)
        self.assertEqual([m["params"]["prompt"][0]["text"] for m in self.fake.received
                          if m.get("method") == "session/prompt"], ["Only once", "Separate request"])

    def test_auth_error_and_model_config(self):
        adapter = self.make_adapter()
        self.fake.auth = True
        with self.assertRaises(AdapterError) as error:
            adapter.start_turn(TurnRequest("hello"))
        self.assertEqual(error.exception.code, "auth_required")
        self.assertEqual(error.exception.status, 503)
        self.fake.auth = False
        adapter.start_turn(TurnRequest("hello", model="chosen"))
        self._until(lambda: any(e.type == "turn.completed" for e in self._events(adapter)))
        config = next(m["params"] for m in self.fake.received if m.get("method") == "session/set_config_option")
        self.assertEqual((config["configId"], config["value"]), ("model", "chosen"))

    def test_user_envelope_is_projection_only(self):
        adapter = self.make_adapter()
        text = ("<USER_REQUEST>\nReal request\n</USER_REQUEST>\r\n"
                "<ADDITIONAL_METADATA>hidden</ADDITIONAL_METADATA>\n"
                "<USER_SETTINGS_CHANGE>more</USER_SETTINGS_CHANGE>")
        data = (json.dumps({"type": "USER_INPUT", "text": text}) + "\n").encode()
        path = self._write("clean", data)
        detail = adapter.get_thread("clean")
        self.assertEqual(detail["title"], "Real request")
        self.assertEqual(detail["messages"][0]["text"], "Real request")
        row = next(row for row in adapter.list_threads()["threads"] if row["id"] == "clean")
        self.assertEqual(row["preview"], "Real request")
        self.assertEqual(path.read_bytes(), data)

    def test_literal_tags_survive_in_user_content_and_assistant_replies(self):
        plain = "Explain <USER_REQUEST>\n</USER_REQUEST>\n<ADDITIONAL_METADATA>example</ADDITIONAL_METADATA>"
        wrapped = "<USER_REQUEST>" + plain + "</USER_REQUEST>"
        metadata = "\n<ADDITIONAL_METADATA>hidden</ADDITIONAL_METADATA>"
        parallel = "<USER_REQUEST>A</USER_REQUEST> and <USER_REQUEST>B</USER_REQUEST>"
        for role, text, expected in (("USER_INPUT", plain, plain), ("USER_INPUT", wrapped + metadata, plain),
                                     ("USER_INPUT", parallel, parallel), ("USER_INPUT", wrapped, wrapped),
                                     ("USER_INPUT", "<USER_REQUEST>hello</USER_REQUEST>", "hello"),
                                     ("PLANNER_RESPONSE", wrapped, wrapped), ("USER_INPUT", wrapped + " tail", wrapped + " tail")):
            row = store._message(json.dumps({"type": role, "text": text}).encode())
            self.assertEqual(row["text"], expected)
