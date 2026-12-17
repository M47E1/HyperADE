import json
from itertools import takewhile
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapter_fixtures import PipeProcess, until, write_json
from hyperade_adapter_acp import ACP_PRESETS, AcpAdapter, load_custom_acp_presets
from hyperade_adapter_base import AdapterContractMixin, AdapterError, TurnRequest
from hyperade_adapter_base.local import LocalThreads


class Peer:
    def __init__(self):
        self.args, self.inbox, self.hold, self.ask = [], [], False, False
        self.reject, self.serial, self.image = True, 0, None
        self.updates, self.prompt_usage = [], {}

    def spawn(self, argv, **options):
        self.args.append(argv)
        return PipeProcess(self.run, **options)

    def run(self, stream, out, stop):
        def send(**fields):
            write_json(out, jsonrpc="2.0", **fields)

        sessions = {}
        for raw in stream:
            msg = json.loads(raw)
            self.inbox.append(msg)
            kind, rid, params = msg.get("method"), msg.get("id"), msg.get("params", {})
            if kind is None:
                continue
            tid = params.get("sessionId")
            data = {}
            if kind == "initialize":
                data = {"protocolVersion": 1}
                if self.image is not None:
                    data["agentCapabilities"] = {"promptCapabilities": {"image": self.image}}
            elif kind == "session/new":
                self.serial += 1
                data = {"sessionId": f"session-{self.serial}", "configOptions": [
                    {"id": c, "category": c, "currentValue": vals[0],
                     "options": [{"value": k, "name": k.title()} for k in vals]}
                    for c, vals in (("model", ("first", "second")), ("thought_level", ("low", "high")))
                ]}
            elif kind == "session/prompt":
                for update in self.updates:
                    send(method="session/update", params={"sessionId": tid, "update": update})
                send(method="session/update", params={"sessionId": tid, "update": {
                    "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Reply"},
                }})
                if self.ask:
                    options = [{"kind": "allow_once", "optionId": "yes", "name": "Yes"}]
                    if self.reject:
                        options.append({"kind": "reject_once", "optionId": "no", "name": "No"})
                    send(id="permission", method="session/request_permission", params={
                        "sessionId": tid, "toolCall": {"title": "Confirm fixture", "toolCallId": "tool"},
                        "options": options})
                if self.hold:
                    sessions[tid] = rid
                    continue
                data = {"stopReason": "end_turn", **self.prompt_usage}
            elif kind == "session/cancel":
                send(id=sessions.pop(tid), result={"stopReason": "cancelled"})
                continue
            send(id=rid, result=data)


class AcpTests(AdapterContractMixin, unittest.TestCase):
    def test_structured_frames_never_keep_raw_tool_data(self):
        adapter = self._wire_adapter()
        self.peer.updates = [
            {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "password=dummy-"}},
            {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "acp-thought"}},
            {"sessionUpdate": "tool_call", "toolCallId": "call", "status": "in_progress", "name": "edit",
             "rawInput": {"opaque": "dummy-acp-input"}, "title": "token=dummy-acp-title"},
            {"sessionUpdate": "tool_call_update", "toolCallId": "call", "status": "completed",
             "rawOutput": {"access_token": "dummy-acp-token", "detail": "\u754c" * 24000},
             "content": [{"type": "diff", "path": "demo.py", "oldText": None, "newText": "dummy-acp-file"}]},
        ]
        self.peer.prompt_usage = {"usage": {"inputTokens": 9, "outputTokens": 4}}
        receipt = adapter.start_turn(TurnRequest("Test"))
        end, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        events = list(takewhile(lambda e: e.seq < end.seq, adapter.stream_events()))
        packets = [e.payload for e in events if e.type == "turn.block"]
        self.assertEqual([(p["op"], p["block"]["kind"]) for p in packets],
                         [("append", "thinking"), ("append", "tool_call"), ("upsert", "tool_call"),
                          ("append", "file_change"), ("append", "text")])
        self.assertEqual(packets[3]["block"], {"kind": "file_change", "path": "demo.py", "status": "A"})
        block = packets[2]["block"]
        self.assertEqual((block["call_id"], block["name"], block["status"]), ("call", "edit", "ok"))
        self.assertTrue(block["truncated"])
        self.assertIn("[REDACTED]", block["output"])
        self.assertTrue(block["output"].endswith("\u754c"))
        self.assertLessEqual(len(block["output"].encode("utf-8")), 64 << 10)
        deltas = [e.payload for e in events if e.type == "turn.delta"]
        self.assertNotIn("dummy-acp-", str(packets + deltas))
        self.assertEqual(deltas[-1]["delta"], "Reply")
        detail = adapter.get_thread(receipt["thread_id"])["messages"][-1]
        self.assertEqual(detail["text"], "Reply")
        self.assertEqual(detail["blocks"][1], block)
        self.assertEqual(detail["meta"]["input_tokens"], 9)
        self.assertEqual(detail["meta"]["output_tokens"], 4)

    def test_local_threads_reads_old_and_structured_messages_without_migration(self):
        with TemporaryDirectory() as folder:
            store = LocalThreads(Path(folder) / "threads", roots=())
            old = {"role": "user", "text": "Test"}
            row = dict(id="session-legacy", messages=[old], stamp=1, workspace="fixture", native=None)
            self.assertTrue(store.write(row))
            self.assertEqual(store.read(row["id"]), ([old], 1))
            structured = {"role": "assistant", "text": "", "blocks": [{"kind": "thinking", "text": "Check"}],
                          "meta": {"input_tokens": 0}}
            self.assertTrue(store.write(dict(row, messages=[old, structured], stamp=2)))
            self.assertEqual(store.read(row["id"]), ([old, structured], 2))

    def make_adapter(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.peer = Peer()
        return self.adapter()

    def adapter(self, **kwargs):
        return AcpAdapter(adapter_id="opencode", display_name="Fixture ACP", cli_name="fixture",
                          data_dir=self.root / "threads", workspace_roots=[self.root],
                          timeout=2, prompt_timeout=4, **({"exe": str(Path(sys.executable).resolve()), "spawn": self.peer.spawn} | kwargs))

    def _wire_adapter(self):
        adapter = self._contract_adapter()
        adapter.list_workspaces = lambda: [{"id": "fixture", "path": str(self.root)}]
        return adapter

    def test_presets_and_custom_validation(self):
        self.assertEqual({k: (p["command"], *p["args"]) for k, p in ACP_PRESETS.items()}, {
            "opencode": ("opencode", "acp"), "gemini-cli": ("gemini", "--acp"),
            "kimi-code": ("kimi", "acp"), "qwen-code": ("qwen", "--acp"),
        })
        self.assertEqual({k for k, p in ACP_PRESETS.items() if p.get("experimental")}, {"kimi-code", "qwen-code"})
        preset = {"id": "extra", "display_name": "Extra", "command": "extra-cli", "args": ["--acp"]}
        with patch.dict(os.environ, HYPERADE_ACP_CUSTOM=json.dumps([preset])):
            self.assertEqual(load_custom_acp_presets(os.environ["HYPERADE_ACP_CUSTOM"]),
                             [dict(preset, args=("--acp",))])
        for bad in ([dict(preset, id="../bad")], [dict(preset, id="codex")], [preset, preset],
                    [dict(preset, args=["x&y"])], [dict(preset, command="./extra")], {}, [dict(preset, extra=True)]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_custom_acp_presets(json.dumps(bad))

    def test_approvals(self):
        cases = [("accept", "yes"), ({"approved": True}, "yes"), ({"optionId": "no"}, "no"),
                 ("decline", "no"), ("cancel", None), ("stop", None), ("close", None), ("no_reject", None)]
        for action, selected in cases:
            with self.subTest(action=action):
                adapter = self._wire_adapter()
                self.peer.hold = self.peer.ask = True
                self.peer.reject = action != "no_reject"
                tid = adapter.start_turn(TurnRequest("Fixture"))["thread_id"]
                evt, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.approval_required")
                rid = evt.payload["request_id"]
                self.assertEqual(evt.payload["tool_call"]["toolCallId"], "tool")
                self.assertEqual(evt.payload["summary"], "Confirm fixture")
                self.assertTrue(evt.payload["options"])
                self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [evt.payload])
                self._contract_error((404,), adapter.answer_approval, "another", rid, "accept")
                if action == "stop":
                    adapter.steer_or_stop(tid, "stop")
                elif action == "close":
                    with patch.object(adapter.events, "publish", wraps=adapter.events.publish) as publish:
                        adapter.close()
                    publish.assert_any_call("thread.updated", {"resolved_approval_id": rid}, thread_id=tid)
                else:
                    adapter.answer_approval(tid, rid, "decline" if action == "no_reject" else action)
                until(lambda: any(m.get("id") == "permission" for m in self.peer.inbox))
                answer = next(m for m in self.peer.inbox if m.get("id") == "permission")
                outcome = {"outcome": "selected", "optionId": selected} if selected else {"outcome": "cancelled"}
                self.assertEqual(answer["result"]["outcome"], outcome)
                self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [])
                if action != "close":
                    resolved, = self._contract_events(adapter, evt.seq, 1, lambda e: "resolved_approval_id" in e.payload)
                    self.assertEqual((resolved.type, resolved.thread_id, resolved.payload["resolved_approval_id"]),
                                     ("thread.updated", tid, rid))
                self._contract_error((404,), adapter.answer_approval, tid, rid, "accept")
                adapter.close()

    def test_disconnect_clears_approvals(self):
        adapter = self._contract_adapter()
        self.peer.hold = self.peer.ask = True
        tid = adapter.start_turn(TurnRequest("Fixture"))["thread_id"]
        evt, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.approval_required")
        adapter.client.conn.proc.terminate()
        self._contract_events(adapter, evt.seq, 1, lambda e: e.type == "turn.failed")
        self._contract_error((404,), adapter.answer_approval, tid, evt.payload["request_id"], "accept")

    def test_image_negotiation_for_uploaded_and_inline_media(self):
        for capability in (True, False, None, "true"):
            with self.subTest(capability=capability):
                adapter = self._wire_adapter()
                self.peer.image = capability
                image = self.root / "image.png"
                image.write_bytes(b"pixel")
                media = {"media_id": "fixture", "name": image.name, "path": str(image), "mime": "image/png", "size": 5}
                inline = {"type": "image", "data": "cGl4ZWw=", "mimeType": "image/png"}
                adapter.start_turn(TurnRequest("view", attachments=(media,)))
                done, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
                content = next(row["params"]["prompt"] for row in self.peer.inbox if row.get("method") == "session/prompt")
                if capability is True:
                    self.assertEqual(content, [{"type": "text", "text": "view"}, inline])
                    adapter.start_turn(TurnRequest("inline", attachments=(inline,)))
                    self._contract_events(adapter, done.seq, 1, lambda e: e.type == "turn.completed")
                else:
                    self.assertEqual(len(content), 1)
                    self.assertIn(json.dumps(str(image)), content[0]["text"])
                    with self.assertRaises(AdapterError) as error:
                        adapter.start_turn(TurnRequest("inline", attachments=(inline,)))
                    self.assertEqual((error.exception.status, error.exception.code), (400, "unsupported"))
                    self.assertEqual(sum(row.get("method") == "session/prompt" for row in self.peer.inbox), 1)
                adapter.close()

    def test_models_restart_and_persistence(self):
        adapter = self._contract_adapter()
        self.peer.hold = True
        first = adapter.start_turn(TurnRequest("Initial", model="second", effort="high"))
        tid = first["thread_id"]
        self.assertEqual(adapter.health()["steer_mode"], "restart")
        self.assertEqual(adapter.list_models()["efforts"], ["low", "high"])
        second = adapter.steer_or_stop(tid, "steer", "Next")
        self.assertNotEqual(first["turn_id"], second["turn_id"])
        adapter.steer_or_stop(tid, "stop")
        until(lambda: not adapter.get_thread(tid)["running"])
        self.assertEqual([m["params"]["value"] for m in self.peer.inbox if m.get("method") == "session/set_config_option"],
                         ["second", "high", "second", "high"])
        adapter.close()
        other = self.adapter()
        self.addCleanup(other.close)
        self.assertEqual(other.get_thread(tid)["workspace_id"], str(self.root))
        self.assertIn("Next", [r["text"] for r in other.get_thread(tid)["messages"]])
        self.peer.hold = False
        other.start_turn(TurnRequest("Third", thread_id=tid))
        until(lambda: not other.get_thread(tid)["running"])
        self.assertEqual(sum(m.get("method") == "session/load" for m in self.peer.inbox), 1)

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_windows_cmd_launcher(self):
        self.make_adapter().close()
        launcher = self.root / "fixture.cmd"
        launcher.touch()
        adapter = self.adapter(exe=str(launcher), cli_args=("acp",))
        self.addCleanup(adapter.close)
        adapter.start_turn(TurnRequest("Fixture"))
        self.assertIsInstance(self.peer.args[0], str)
        self.assertIn(f'"{launcher}" acp', self.peer.args[0])

        script = self.root / "acp_peer.py"
        module = (Path(__file__).resolve().parent / "test_acp_adapter.py")
        # Run the existing fixture peer over a real job-supervised batch launcher.
        script.write_text(
            "import runpy, sys\n"
            f"sys.path[:0] = {sys.path!r}\n"
            f"peer = runpy.run_path({str(module)!r})['Peer']()\n"
            "peer.run(sys.stdin.buffer, sys.stdout.buffer, None)\n",
            encoding="utf-8",
        )
        launcher.write_text(f'@echo off\n"{sys.executable}" -B -S "{script}"\n', encoding="utf-8")
        real = self.adapter(exe=str(launcher), cli_args=("acp",), spawn=subprocess.Popen)
        self.addCleanup(real.close)
        real.start_turn(TurnRequest("Real launch"))
        self._contract_events(real, 0, 1, lambda e: e.type == "turn.completed")
