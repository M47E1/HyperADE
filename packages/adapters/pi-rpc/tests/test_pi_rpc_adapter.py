import base64
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapter_fixtures import PipeProcess, until, write_json
from hyperade_adapter_base import AdapterContractMixin, AdapterError, TurnRequest
from hyperade_adapter_pi_rpc import PiRpcAdapter


class Peer:
    def __init__(self, root):
        self.calls, self.children = [], []
        self.model = {"id": "test", "provider": "fixture", "name": "Fixture Model", "reasoning": True}
        self.hold = self.confirm = False
        self.reject = self.defer = None
        self.file = root / "session.jsonl"
        self.file.touch()

    def spawn(self, argv, **kwargs):
        self.children.append(PipeProcess(self.run, **kwargs))
        return self.children[-1]

    def run(self, src, out, stop):
        def emit(kind, **fields):
            write_json(out, type=kind, **fields)
        session = self.file
        for raw in src:
            msg = json.loads(raw)
            hold, confirm = self.hold, self.confirm
            self.calls.append(msg)
            cmd, rid = msg["type"], msg["id"]
            if cmd in ("extension_ui_response", self.defer):
                continue
            if cmd == self.reject:
                emit("response", id=rid, command=cmd, success=False, error="fixture rejected")
                continue
            data = {}
            if cmd == "switch_session":
                session = msg["sessionPath"]
            elif cmd == "get_state":
                data = {"model": self.model, "thinkingLevel": "low", "sessionFile": str(session) if session else None}
            elif cmd == "get_available_models":
                data = {"models": [self.model]}
            emit("response", id=rid, command=cmd, success=True, data=data)
            if cmd == "prompt":
                emit("message_update", assistantMessageEvent={"type": "text_delta", "delta": "Reply"})
                if confirm:
                    emit("extension_ui_request", id="select", method="select", options=["a"])
                    emit("extension_ui_request", id="approve", method="confirm", message="Proceed?")
                if not hold:
                    emit("agent_end", messages=[])
            if cmd == "abort":
                emit("agent_end", messages=[])


class PiTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self, **options):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.peer = Peer(self.root)
        return self.adapter(**options)

    def adapter(self, **options):
        return PiRpcAdapter(cli_path=str(Path(sys.executable).resolve()), spawn=self.peer.spawn, data_dir=self.root / "threads",
                            workspace_roots=[self.root], timeout=2, **options)

    def _limited(self, **options):
        adapter = self.make_adapter(**options)
        self.addCleanup(adapter.close)
        return adapter

    def _complete(self, adapter, tid=None):
        tid = adapter.start_turn(TurnRequest("Turn", thread_id=tid))["thread_id"]
        until(lambda: not adapter.get_thread(tid)["running"])
        return tid

    def _wire_adapter(self):
        adapter = self._contract_adapter()
        adapter.list_workspaces = lambda: [{"id": "fixture", "path": str(self.root)}]
        return adapter

    def test_idle_limits_validation(self):
        adapter = self._contract_adapter()
        self.assertEqual((adapter.max_idle_sessions, adapter.idle_ttl_seconds), (4, 300.0))
        for key, values in (("max_idle_sessions", (-1, False, 1.0, None)),
                            ("idle_ttl_seconds", (-1, True, "1", float("nan"), float("inf")))):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.adapter(**{key: value})

    def test_worktree_environment_controls_process_reuse(self):
        adapter = self._contract_adapter()
        parent = os.environ.copy()
        first = {"HYPERADE_WORKTREE_ID": "test", "HYPERADE_WORKTREE_SLOT": "1", "HYPERADE_PORT_BASE": "19010"}
        second = dict(first, HYPERADE_WORKTREE_SLOT="2", HYPERADE_PORT_BASE="19020")
        tid = None
        with patch.object(adapter, "spawn", wraps=adapter.spawn) as spawn:
            for env in (first, first, second, {}):
                tid = adapter.start_turn(TurnRequest("test", thread_id=tid, worktree_env=tuple(env.items())))["thread_id"]
                until(lambda: not adapter.get_thread(tid)["running"])
            self.assertEqual([c.kwargs["env"] for c in spawn.call_args_list], [parent | first, parent | second, None])
        self.assertEqual(os.environ.copy(), parent)
        self.assertEqual([c["sessionPath"] for c in self.peer.calls if c["type"] == "switch_session"],
                         [str(self.peer.file)] * 2)
        for child in self.peer.children[:-1]:
            until(child.done.is_set)

    def test_lru_on_equal_ticks_and_resume_exact_session(self):
        adapter = self._limited(max_idle_sessions=2, idle_ttl_seconds=None)
        clock = [10.0]
        with patch("time.monotonic", lambda: clock[0]):
            tids = []
            for name in ("first", "second", "third"):
                self.peer.file = self.root / (name + ".jsonl")
                self.peer.file.touch()
                tids.append(self._complete(adapter))
                self.assertLessEqual(len(adapter.sessions), 2)
            first, second, third = tids
            until(self.peer.children[0].done.is_set)
            self.assertEqual(list(adapter.sessions), [second, third])
            self._complete(adapter, second)
            self.assertEqual(len(self.peer.children), 3)
            self.assertEqual(list(adapter.sessions), [third, second])
            clock[0] += 301
            self._complete(adapter, first)
            until(self.peer.children[2].done.is_set)
            self.assertEqual(list(adapter.sessions), [second, first])
            self.assertFalse(self.peer.children[1].done.is_set())
            self.assertEqual(len(self.peer.children), 4)
            self.assertEqual([c["sessionPath"] for c in self.peer.calls if c["type"] == "switch_session"],
                             [str(self.root / "first.jsonl")])

    def test_zero_capacity_or_ttl_reaps_on_settle(self):
        for options in ({"max_idle_sessions": 0}, {"idle_ttl_seconds": 0.0}):
            with self.subTest(**options):
                adapter = self._limited(**options)
                self._complete(adapter)
                until(self.peer.children[0].done.is_set)
                self.assertEqual(adapter.sessions, {})

    def test_ttl_on_other_start_and_on_expired_reuse(self):
        adapter = self._limited(idle_ttl_seconds=5)
        clock = [10.0]
        with patch("time.monotonic", lambda: clock[0]):
            first = self._complete(adapter)
            clock[0] += 5
            self.peer.hold = True
            self.peer.file = self.root / "second.jsonl"
            self.peer.file.touch()
            second = adapter.start_turn(TurnRequest("Second"))["thread_id"]
            self.assertNotIn(first, adapter.sessions)
            self.assertTrue(self.peer.children[0].done.is_set())
            adapter.steer_or_stop(second, "stop")
            until(lambda: not adapter.get_thread(second)["running"])
            self.peer.hold = False
            clock[0] += 4
            self._complete(adapter, second)
            self.assertEqual(len(self.peer.children), 2)
            clock[0] += 5
            self._complete(adapter, second)
            self.assertTrue(self.peer.children[1].done.is_set())
            self.assertEqual(len(self.peer.children), 3)
            self.assertEqual([c["sessionPath"] for c in self.peer.calls if c["type"] == "switch_session"],
                             [str(self.peer.file)])

    def test_running_approval_and_unresumable_survive_idle_pressure(self):
        adapter = self._limited(max_idle_sessions=1, idle_ttl_seconds=5)
        clock = [0.0]
        with patch("time.monotonic", lambda: clock[0]):
            self.peer.hold = True
            running = adapter.start_turn(TurnRequest("Running"))["thread_id"]
            until(lambda: len(adapter.get_thread(running)["messages"]) == 2)
            self.peer.confirm = True
            waiting = adapter.start_turn(TurnRequest("Confirm"))["thread_id"]
            until(lambda: adapter.get_thread(waiting)["pending_approvals"])
            self.peer.confirm = self.peer.hold = False
            clock[0] += 6
            idle = self._complete(adapter)
            self.assertEqual(set(adapter.sessions), {running, waiting, idle})
            self.peer.file = None
            stranded = self._complete(adapter)
            until(self.peer.children[2].done.is_set)
            with self.assertRaises(AdapterError) as error:
                adapter.start_turn(TurnRequest("new slot", thread_id=stranded, worktree_env=(("HYPERADE_WORKTREE_SLOT", "2"),)))
            self.assertEqual((error.exception.status, error.exception.code), (409, "session_unavailable"))
            clock[0] += 6
            self._complete(adapter, stranded)
            self.assertEqual(set(adapter.sessions), {running, waiting, stranded})
            self.assertEqual(len(self.peer.children), 4)
            self.assertTrue(adapter.get_thread(running)["running"])
            self.assertTrue(adapter.get_thread(waiting)["pending_approvals"])

    def test_failed_persistence_protects_previous_session_path(self):
        adapter = self._limited(max_idle_sessions=1)
        tid = self._complete(adapter)
        with patch.object(adapter.store, "write", return_value=False):
            self._complete(adapter, tid)
        self.assertIn(tid, adapter.rows)
        self._complete(adapter)
        until(self.peer.children[1].done.is_set)
        self.assertEqual(list(adapter.sessions), [tid])
        self.assertFalse(self.peer.children[0].done.is_set())

    def test_missing_file_protected_then_kept_for_reuse_at_zero_capacity(self):
        adapter = self._limited(max_idle_sessions=0)
        self.peer.file = self.root / "later.jsonl"
        tid = self._complete(adapter)
        self.assertIn(tid, adapter.sessions)
        self.peer.file.touch()
        self._complete(adapter, tid)
        until(self.peer.children[0].done.is_set)
        self.assertEqual(len(self.peer.children), 1)
        self.assertEqual(adapter.sessions, {})

    def test_pending_rpc_after_stop_is_not_idle(self):
        adapter = self._limited(max_idle_sessions=1, idle_ttl_seconds=5)
        clock = [0.0]
        with patch("time.monotonic", lambda: clock[0]):
            self.peer.hold, self.peer.defer = True, "clear_queue"
            tid = adapter.start_turn(TurnRequest("Stop"))["thread_id"]
            adapter.steer_or_stop(tid, "stop")
            until(lambda: not adapter.get_thread(tid)["running"])
            self.peer.hold = False
            clock[0] += 5
            other = self._complete(adapter)
            self.assertEqual(set(adapter.sessions), {tid, other})
            self.assertTrue(adapter.sessions[tid].pending)
            self.assertFalse(self.peer.children[0].done.is_set())

    def test_rejected_reuse_refreshes_idle_time_and_sweeps_others(self):
        adapter = self._limited(idle_ttl_seconds=5)
        clock = [0.0]
        with patch("time.monotonic", lambda: clock[0]):
            tid = self._complete(adapter)
            self._complete(adapter)
            rpc = adapter.sessions[tid]
            send = rpc.send
            self.peer.reject = "prompt"

            def delayed_prompt(kind, **fields):
                clock[0] += 5
                return send(kind, **fields)

            with patch.object(rpc, "send", delayed_prompt):
                self._complete(adapter, tid)
            until(self.peer.children[1].done.is_set)
            self.assertEqual(adapter.sessions, {tid: rpc})
            self.assertEqual(rpc.last_used, clock[0])

    def test_handshake_pin_survives_concurrent_settle_then_sweeps_on_error(self):
        adapter = self._limited(max_idle_sessions=1, idle_ttl_seconds=5)
        clock = [0.0]
        with patch("time.monotonic", lambda: clock[0]):
            tid = self._complete(adapter)
            rpc = adapter.sessions[tid]
            self.peer.hold = True
            other = adapter.start_turn(TurnRequest("Other"))["thread_id"]
            self.peer.reject = "set_model"
            call = rpc.call

            def settle_during_setup(kind, **fields):
                clock[0] += 5
                adapter.steer_or_stop(other, "stop")
                until(lambda: not adapter.get_thread(other)["running"])
                self.assertIs(adapter.sessions[tid], rpc)
                return call(kind, **fields)

            with patch.object(rpc, "call", settle_during_setup):
                self._contract_error((400,), adapter.start_turn, TurnRequest("Retry", thread_id=tid, model="fixture/test"))
            self.assertIsNone(adapter._pinned)
            self.assertEqual(list(adapter.sessions), [other])
            self.assertTrue(self.peer.children[0].done.is_set())

    def test_fresh_rejected_prompt_closes_outside_lock_and_sweeps(self):
        import threading
        from hyperade_adapter_pi_rpc import _Rpc
        adapter = self._limited(max_idle_sessions=1)
        self.peer.reject = "prompt"
        lock_free = []
        orig_close = _Rpc.close
        def probe_close(rpc_self):
            res = []
            def check():
                got = adapter.lock.acquire(timeout=0.5)
                if got: adapter.lock.release()
                res.append(got)
            t = threading.Thread(target=check); t.start(); t.join(2)
            lock_free.append(res == [True])
            return orig_close(rpc_self)
        with patch.object(_Rpc, "close", probe_close):
            tid = adapter.start_turn(TurnRequest("Reject"))["thread_id"]
            until(self.peer.children[0].done.is_set)
        until(lambda: not adapter.get_thread(tid)["running"])
        self.assertNotIn(tid, adapter.sessions)
        self.assertTrue(lock_free and all(lock_free), lock_free)

    def test_unconfirmed_second_turn_get_state_clears_eviction_eligibility(self):
        adapter = self._limited(max_idle_sessions=1)
        self.peer.file = self.root / "keep.jsonl"
        self.peer.file.touch()
        tid = self._complete(adapter)
        self.assertIn(tid, adapter.sessions)
        adapter.max_idle_sessions = 0
        self.peer.reject = "get_state"
        self._complete(adapter, tid)
        self.assertIn(tid, adapter.sessions)
        self.assertIsNone(adapter.sessions[tid].session_path)
        self.assertFalse(self.peer.children[0].done.is_set())

    def test_bad_post_turn_state_does_not_strand_or_evict_the_session(self):
        adapter = self._limited()
        tid = self._complete(adapter)
        rpc = adapter.sessions[tid]
        adapter.max_idle_sessions = 0
        for bad in (["unexpected"], RuntimeError("private state detail"), {"sessionFile": "/bad\0.jsonl"}):
            with self.subTest(bad=bad), patch.object(rpc, "call", side_effect=[bad]) as call:
                self._complete(adapter, tid)
                call.assert_called_once_with("get_state")
                self.assertNotIn(tid, adapter.active)
                self.assertIsNone(adapter.sessions[tid].session_path)
                detail = adapter.get_thread(tid)
                self.assertEqual(detail["messages"][-1]["text"], "Reply")
                self.assertNotIn("private state detail", str(detail))
        self._complete(adapter, tid)
        until(self.peer.children[0].done.is_set)
        self.assertFalse(adapter.sessions)

    def test_post_turn_state_timeout_drops_rpc_without_replaying_prompt(self):
        adapter = self._limited()
        tid = self._complete(adapter)
        before = adapter.events.latest_seq()
        adapter.sessions[tid].timeout = .5
        self.peer.defer = "get_state"
        self._complete(adapter, tid)
        until(self.peer.children[0].done.is_set)
        terminal, = self._contract_events(adapter, before, 1, lambda e: e.type in ("turn.completed", "turn.failed"))
        self.assertEqual(terminal.type, "turn.completed")
        self.assertFalse(adapter.active or adapter.sessions)
        self.assertEqual(sum(c["type"] == "prompt" for c in self.peer.calls), 2)

    def test_disconnect_before_and_during_settle_has_one_authoritative_terminal(self):
        for end, expected in ((None, "turn.failed"), ("stop", "turn.completed"), ("error", "turn.failed")):
            with self.subTest(end=end):
                adapter = self._limited()
                self.peer.hold = self.peer.confirm = True
                tid = adapter.start_turn(TurnRequest("Confirm"))["thread_id"]
                until(lambda: adapter.get_thread(tid)["pending_approvals"])
                rpc = adapter.sessions[tid]
                with patch.object(adapter, "_finish", wraps=adapter._finish) as finish:
                    if end:
                        self.peer.defer = "get_state"
                        adapter._event(tid, rpc, dict(type="agent_end", messages=[
                            dict(role="assistant", stopReason=end)]))
                        until(lambda: sum(c["type"] == "get_state" for c in self.peer.calls) == 2)
                        adapter._event(tid, rpc, dict(type="agent_end", messages=[]))
                    rpc.close()
                    until(lambda: not adapter.get_thread(tid)["running"])
                    terminal, = self._contract_events(adapter, 0, 1, lambda e: e.type in ("turn.failed", "turn.completed"))
                    self.assertEqual(terminal.type, expected)
                    self.assertFalse(adapter.get_thread(tid)["pending_approvals"])
                    self.assertFalse(adapter.active or adapter.sessions or rpc.pending)
                    finish.assert_called_once()

    def test_resume_rejects_mismatched_session_file(self):
        adapter = self._limited(max_idle_sessions=0)
        wanted = self.root / "wanted.jsonl"
        wrong = self.root / "wrong.jsonl"
        wanted.touch(); wrong.touch()
        self.peer.file = wanted
        tid = self._complete(adapter)
        until(self.peer.children[0].done.is_set)
        self.peer.calls.clear()
        def wrong_session_run(src, out, stop):
            for raw in src:
                msg = json.loads(raw)
                self.peer.calls.append(msg)
                cmd, rid = msg["type"], msg["id"]
                data = {}
                if cmd == "get_state":
                    data = {"model": self.peer.model, "thinkingLevel": "low", "sessionFile": str(wrong)}
                elif cmd == "get_available_models":
                    data = {"models": [self.peer.model]}
                write_json(out, type="response", id=rid, command=cmd, success=True, data=data)
        self.peer.run = wrong_session_run
        self._contract_error((409,), adapter.start_turn, TurnRequest("Resume", thread_id=tid))
        self.assertNotIn("prompt", [c["type"] for c in self.peer.calls])
        self.assertNotIn(tid, adapter.sessions)
        until(self.peer.children[1].done.is_set)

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
        until(lambda: not adapter.sessions and self.peer.children[-1].done.is_set())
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
