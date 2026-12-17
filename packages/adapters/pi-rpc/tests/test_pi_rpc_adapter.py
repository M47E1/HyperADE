import base64
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from adapter_fixtures import PipeProcess, until, write_json
from hyperade_adapter_base import AdapterContractMixin, TurnRequest
from hyperade_adapter_pi_rpc import PiRpcAdapter


class Peer:
    def __init__(self, root):
        self.calls, self.children = [], []
        self.model = {"id": "test", "provider": "fixture", "name": "Fixture Model", "reasoning": True}
        self.hold = self.confirm = False
        self.reject = None
        self.file = root / "session.jsonl"
        self.file.touch()

    def spawn(self, argv, **kwargs):
        self.children.append(PipeProcess(self.run, **kwargs))
        return self.children[-1]

    def run(self, src, out, stop):
        def emit(kind, **fields):
            write_json(out, type=kind, **fields)
        for raw in src:
            msg = json.loads(raw)
            self.calls.append(msg)
            cmd, rid = msg["type"], msg["id"]
            if cmd == "extension_ui_response":
                continue
            if cmd == self.reject:
                emit("response", id=rid, command=cmd, success=False, error="fixture rejected")
                continue
            data = {}
            if cmd == "get_state":
                data = {"model": self.model, "thinkingLevel": "low", "sessionFile": str(self.file)}
            elif cmd == "get_available_models":
                data = {"models": [self.model]}
            emit("response", id=rid, command=cmd, success=True, data=data)
            if cmd == "prompt":
                emit("message_update", assistantMessageEvent={"type": "text_delta", "delta": "Reply"})
                if self.confirm:
                    emit("extension_ui_request", id="select", method="select", options=["a"])
                    emit("extension_ui_request", id="approve", method="confirm", message="Proceed?")
                if not self.hold:
                    emit("agent_end", messages=[])
            if cmd == "abort":
                emit("agent_end", messages=[])


class PiTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.peer = Peer(self.root)
        return self.adapter()

    def adapter(self):
        return PiRpcAdapter(cli_path=str(Path(sys.executable).resolve()), spawn=self.peer.spawn, data_dir=self.root / "threads",
                            workspace_roots=[self.root], timeout=2)

    def _wire_adapter(self):
        adapter = self._contract_adapter()
        adapter.list_workspaces = lambda: [{"id": "fixture", "path": str(self.root)}]
        return adapter

    def test_models_native_steer_and_abort_with_resident_process(self):
        adapter = self._contract_adapter()
        self.peer.hold = True
        first = adapter.start_turn(TurnRequest("Initial", model="fixture/test", effort="high"))
        tid = first["thread_id"]
        self.assertEqual(adapter.health()["steer_mode"], "native")
        self.assertEqual(adapter.list_models()["default_model"], "fixture/test")
        result = adapter.steer_or_stop(tid, "steer", "More detail")
        self.assertEqual((result["mode"], result["turn_id"]), ("native", first["turn_id"]))
        adapter.steer_or_stop(tid, "stop")
        done, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        self.assertEqual(done.payload["status"], "cancelled")
        self.peer.hold = False
        adapter.start_turn(TurnRequest("Next", thread_id=tid))
        until(lambda: not adapter.get_thread(tid)["running"])
        self.assertEqual(len(self.peer.children), 1)
        calls = {c["type"]: c for c in self.peer.calls}
        self.assertEqual(calls["steer"]["message"], "More detail")
        self.assertEqual(calls["set_model"]["provider"], "fixture")
        self.assertEqual(calls["set_model"]["modelId"], "test")
        self.assertEqual(calls["set_thinking_level"]["level"], "high")
        self.assertIn("get_available_models", calls)
        self.assertIn("abort", calls)
        adapter.close()
        other = self.adapter()
        self.addCleanup(other.close)
        other.start_turn(TurnRequest("Reloaded", thread_id=tid))
        self.assertIn(str(self.peer.file), [c.get("sessionPath") for c in self.peer.calls])

    def test_confirm_and_cancel_non_confirm_dialog(self):
        adapter = self._wire_adapter()
        self.peer.hold = self.peer.confirm = True
        tid = adapter.start_turn(TurnRequest("Fixture"))["thread_id"]
        event, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.approval_required")
        self.assertEqual(event.payload["summary"], "Proceed?")
        self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [event.payload])
        adapter.answer_approval(tid, event.payload["request_id"], {"approved": True})
        self.assertEqual(adapter.get_thread(tid)["pending_approvals"], [])
        resolved, = self._contract_events(adapter, event.seq, 1, lambda e: "resolved_approval_id" in e.payload)
        self.assertEqual((resolved.type, resolved.thread_id, resolved.payload["resolved_approval_id"]),
                         ("thread.updated", tid, event.payload["request_id"]))
        until(lambda: sum(c["type"] == "extension_ui_response" for c in self.peer.calls) == 2)
        self.assertIn({"type": "extension_ui_response", "id": "approve", "confirmed": True}, self.peer.calls)
        self.assertIn({"type": "extension_ui_response", "id": "select", "cancelled": True}, self.peer.calls)
        self._contract_error((404,), adapter.answer_approval, tid, event.payload["request_id"], "accept")
        adapter.steer_or_stop(tid, "stop")

    def test_stop_publishes_pending_confirmation_resolution(self):
        adapter = self._wire_adapter()
        self.peer.hold = self.peer.confirm = True
        tid = adapter.start_turn(TurnRequest("Fixture"))["thread_id"]
        asked, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.approval_required")
        adapter.steer_or_stop(tid, "stop")
        resolved, = self._contract_events(adapter, asked.seq, 1, lambda e: "resolved_approval_id" in e.payload)
        self.assertEqual(resolved.payload["resolved_approval_id"], asked.payload["request_id"])

    def test_setup_failures_do_not_leave_a_new_process(self):
        adapter = self._wire_adapter()
        self._contract_error((400,), adapter.start_turn, TurnRequest("bad", model="missing-provider"))
        self.assertEqual(self.peer.children, [])
        for reject, req in (("set_model", TurnRequest("bad", model="fixture/test")),
                            ("set_thinking_level", TurnRequest("bad", effort="high")),
                            (None, TurnRequest("甲" * 750_000))):
            with self.subTest(command=reject or "prompt send"):
                self.peer.reject = reject
                self._contract_error((400,), adapter.start_turn, req)
                self.assertEqual(adapter.sessions, {})
                self.assertEqual(adapter.active, {})
                self.assertTrue(self.peer.children[-1].done.is_set())
        self.peer.reject = "prompt"
        receipt = adapter.start_turn(TurnRequest("rejected prompt"))
        failed, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.failed")
        self.assertEqual(failed.thread_id, receipt["thread_id"])
        until(lambda: not adapter.sessions)
        self.assertTrue(self.peer.children[-1].done.is_set())

    def test_native_image_and_file_fallback(self):
        adapter = self._contract_adapter()
        image, doc, big = (self.root / name for name in ("test.png", "notes.txt", "large.png"))
        image.write_bytes(b"fixture-image")
        doc.write_text("fixture", encoding="utf-8")
        with big.open("wb") as out:
            out.truncate((2 << 20) + 1)
        parts = tuple({"media_id": str(n), "path": str(p), "name": p.name, "mime": mime, "size": p.stat().st_size}
                      for n, (p, mime) in enumerate(((image, "image/png"), (doc, "text/plain"), (big, "image/png"))))
        adapter.start_turn(TurnRequest("With attachments", attachments=parts))
        until(lambda: any(c["type"] == "prompt" for c in self.peer.calls))
        prompt = next(c for c in self.peer.calls if c["type"] == "prompt")
        self.assertEqual(prompt["images"], [{"type": "image", "mimeType": "image/png",
                                              "data": base64.b64encode(image.read_bytes()).decode()}])
        self.assertIn(json.dumps(str(doc)), prompt["message"])
        self.assertIn(json.dumps(str(big)), prompt["message"])
        self.assertNotIn(image.name, prompt["message"])

    def test_production_line_budget(self):
        import hyperade_adapter_pi_rpc as package
        self.assertLessEqual(sum(len(p.read_text(encoding="utf-8").splitlines())
                                 for p in Path(package.__file__).parent.rglob("*.py")), 350)
