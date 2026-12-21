import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from adapter_fixtures import PipeProcess, until, write_json
from hyperade_adapter_acp import ACP_PRESETS, AcpAdapter, load_custom_acp_presets
from hyperade_adapter_base import AdapterContractMixin, AdapterError, TurnRequest
from hyperade_protocol import ADAPTER_IDS, validate_adapter_id, validate_agent_event, validate_message


class Peer:
    def __init__(self):
        self.args, self.inbox, self.hold, self.ask = [], [], False, False
        self.reject, self.serial, self.image = "reject_once", 0, None
        self.updates = []
        self.prompt_extra = {}
        self.reply = "Reply"
        self.tool = {"title": "Confirm fixture", "toolCallId": "tool"}
        self.envs = []

    def spawn(self, argv, **options):
        self.args.append(argv)
        self.envs.append(options.get("env", {}))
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
                if self.reply:
                    send(method="session/update", params={"sessionId": tid, "update": {
                        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": self.reply},
                    }})
                if self.ask:
                    options = [{"kind": "allow_once", "optionId": "yes", "name": "Yes"}]
                    if self.reject:
                        options.append({"kind": self.reject, "optionId": "no", "name": "No"})
                    send(id="permission", method="session/request_permission", params={
                        "sessionId": tid, "toolCall": self.tool,
                        "options": options})
                if self.hold:
                    sessions[tid] = rid
                    continue
                data = {"stopReason": "end_turn", **self.prompt_extra}
            elif kind == "session/cancel":
                send(id=sessions.pop(tid), result={"stopReason": "cancelled"})
                continue
            send(id=rid, result=data)


class AcpTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self, **kwargs):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.peer = Peer()
        return self.adapter(**kwargs)

    def adapter(self, adapter_id=None, **kwargs):
        preset = ACP_PRESETS.get(adapter_id, {"display_name": "Fixture ACP", "command": "fixture", "args": ()})
        options = {"exe": str(Path(sys.executable).resolve()), "spawn": self.peer.spawn, "cli_args": preset["args"]}
        return AcpAdapter(adapter_id=adapter_id or "opencode", display_name=preset["display_name"], cli_name=preset["command"],
                          data_dir=self.root / "threads", workspace_roots=[self.root],
                          timeout=2, prompt_timeout=4, **(options | kwargs))

    def _wire_adapter(self):
        adapter = self._contract_adapter()
        adapter.list_workspaces = lambda: [{"id": "fixture", "path": str(self.root)}]
        return adapter

    def test_builtin_presets(self):
        self.assertEqual({k: (p["display_name"], p["command"], p["args"]) for k, p in ACP_PRESETS.items()}, {
            "opencode": ("OpenCode", "opencode", ("acp",)),
            "claude-acp": ("Claude ACP", "claude-agent-acp", ()),
            "gemini-cli": ("Gemini CLI", "gemini", ("--acp",)),
            "kimi-code": ("Kimi Code", "kimi", ("acp",)),
            "qwen-code": ("Qwen Code", "qwen", ("--acp",)),
            "goose": ("Goose", "goose", ("acp",)),
            "auggie": ("Augment Code", "auggie", ("--acp",)),
            "cline": ("Cline", "cline", ("--acp",)),
            "copilot": ("GitHub Copilot", "copilot", ("--acp", "--stdio")),
        })
        experimental = {"kimi-code", "qwen-code", "goose", "auggie", "cline", "copilot"}
        for aid, preset in ACP_PRESETS.items():
            with self.subTest(aid=aid):
                self.assertEqual(validate_adapter_id(aid), aid)
                self.assertEqual(ADAPTER_IDS.count(aid), 1)
                self.assertIs(preset.get("experimental", False), aid in experimental)

    def test_execution_policy_contract_and_handshake(self):
        path = Path(__file__).parents[3] / "protocol/fixtures/execution_policy.json"
        specs = json.loads(path.read_text("utf-8"))["adapters"]
        for aid in ("claude-acp", "kimi-code", "custom"):
            adapter = self.make_adapter(adapter_id=aid)
            self.addCleanup(adapter.close)
            spec = specs[aid if aid == "claude-acp" else "experimental_acp"]
            self.assertEqual(adapter.policy_support, spec["policy_support"])
            self.assertEqual(adapter.health()["policy_support"], spec["policy_support"])
            for policy, rpc in spec["rpc"].items():
                req = TurnRequest("test", execution_policy=policy)
                if adapter.policy_support[policy] == "unsupported":
                    with self.assertRaises(AdapterError) as caught:
                        adapter.start_turn(req)
                    self.assertEqual((caught.exception.status, caught.exception.code), (400, "unsupported_policy"))
                    continue
                tid = adapter.start_turn(req)["thread_id"]
                self.assertEqual(self.peer.inbox[0]["method"], "initialize")
                calls = [m["params"] for m in self.peer.inbox
                         if m.get("method") == "session/set_mode" and m["params"]["sessionId"] == tid]
                self.assertEqual(calls, [{"sessionId": tid, "modeId": rpc["mode_role"]}] if rpc else [])

    def test_advisory_policy_reaches_prompt_and_restart(self):
        read = "Read only. Do not write files or run mutating commands."
        auto = "Edit only inside this worktree. Ask before destructive or external actions."
        for aid, policy, prefix in (("custom", "read_only", read), ("kimi-code", "workspace_auto", auto),
                                    ("agy-acp", "read_only", read)):
            adapter = self.make_adapter(adapter_id=aid, skip_permissions=aid == "agy-acp")
            self.addCleanup(adapter.close)
            self.peer.hold = True
            prompts = lambda: [m["params"]["prompt"] for m in self.peer.inbox if m.get("method") == "session/prompt"]
            tid = adapter.start_turn(TurnRequest("first", execution_policy=policy))["thread_id"]
            until(lambda: len(prompts()) == 1)
            result = adapter.steer_or_stop(tid, "steer", "next")
            self.assertEqual(result["policy_enforcement"], "prompt_only")
            until(lambda: len(prompts()) == 2)
            self.assertEqual(prompts(), [[{"type": "text", "text": prefix + "\n\n" + text}] for text in ("first", "next")])
            adapter.steer_or_stop(tid, "stop")

    def test_unregister_retires_only_idle_worktree_connection(self):
        adapter = self._contract_adapter()
        resident = adapter.client.connection()
        self.peer.hold = True
        env = (("HYPERADE_WORKTREE_SLOT", "1"),)
        tid = adapter.start_turn(TurnRequest("test", worktree_env=env))["thread_id"]
        run = adapter.active[tid]
        adapter.unregister_workspace(self.root)
        self.assertTrue(run.conn.alive)
        adapter.steer_or_stop(tid, "stop")
        self.assertTrue(run.done.wait(2))
        adapter.unregister_workspace(self.root)
        self.assertFalse(run.conn.alive)
        self.assertEqual(list(adapter.client.connections.values()), [resident])

    def test_read_only_denies_writes_before_inbox_even_after_steer(self):
        adapter = self.make_adapter(adapter_id="claude-acp")
        self.addCleanup(adapter.close)
        self.peer.hold = self.peer.ask = True
        self.peer.tool = {"kind": "edit", "title": "Review"}
        env = (("HYPERADE_WORKTREE_SLOT", "6"),)
        with patch.object(adapter.events, "publish", wraps=adapter.events.publish) as publish:
            tid = adapter.start_turn(TurnRequest("review", execution_policy="read_only", worktree_env=env))["thread_id"]
            answers = lambda: [m["result"]["outcome"] for m in self.peer.inbox if m.get("id") == "permission"]
            until(lambda: len(answers()) == 1)
            self.peer.tool = {"kind": "read", "name": "RunShellCommand"}
            self.peer.reject = None
            restart = adapter.steer_or_stop(tid, "steer", "continue")
            self.assertEqual((restart["execution_policy"], restart["policy_enforcement"]), ("read_only", "enforced"))
            until(lambda: len(answers()) == 2)
            self.assertEqual(answers(), [{"outcome": "selected", "optionId": "no"}, {"outcome": "cancelled"}])
            self.assertFalse(any(c.args[0] == "turn.approval_required" for c in publish.call_args_list))
        self.assertFalse(adapter.permissions)
        self.assertEqual([e["HYPERADE_WORKTREE_SLOT"] for e in self.peer.envs], ["6"])
        self.assertEqual([m["params"]["modeId"] for m in self.peer.inbox
                          if m.get("method") == "session/set_mode"], ["plan", "plan"])

    def test_permission_matrix(self):
        options = [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]
        for policy in ("read_only", "workspace_auto", "full_access"):
            adapter = self.make_adapter(adapter_id="claude-acp")
            self.addCleanup(adapter.close)
            self.peer.hold = True
            tid = adapter.start_turn(TurnRequest("test", execution_policy=policy))["thread_id"]
            conn = adapter.active[tid].conn
            calls = [{"kind": "edit", "locations": [{"path": "a.txt"}]},
                     {"kind": "execute"}, {"kind": "read", "title": "WriteFile"}, {},
                     {"kind": "edit", "locations": [{"path": "a.txt"}, {"path": "../b.txt"}]},
                     {"kind": "edit", "locations": [{"path": ".env"}]}, {"kind": "edit"},
                     {"kind": "edit", "locations": [{"path": "a.txt"}], "rawInput": {"command": "run"}},
                     {"kind": "other"}, {"kind": "delete"}, {"kind": "move"},
                     {"kind": "think", "rawInput": {"command": "run"}},
                     {"kind": "read", "title": "read file"}]
            with patch.object(conn, "reply_permission") as reply:
                for i, tool in enumerate(calls):
                    adapter._permission(conn, i, dict(sessionId=tid, options=options, toolCall=tool))
                if policy == "read_only":
                    self.assertEqual([c.args for c in reply.call_args_list], [(i, "no") for i in range(len(calls)-1)])
                elif policy == "workspace_auto":
                    reply.assert_called_once_with(0, "yes")
                else:
                    self.assertIn((0, "yes"), [c.args for c in reply.call_args_list])
                    self.assertIn((5, "no"), [c.args for c in reply.call_args_list])
            self.assertEqual(len(adapter.permissions) + reply.call_count, len(calls))

    def test_human_decisions_never_auto_resolve(self):
        for policy, bypass in (("default", False), ("read_only", False), ("workspace_auto", False),
                               ("full_access", False), ("full_access", True)):
            adapter = self.make_adapter(adapter_id="claude-acp", skip_permissions=bypass)
            self.addCleanup(adapter.close)
            self.peer.hold = True
            tid = adapter.start_turn(TurnRequest("test", execution_policy=policy))["thread_id"]
            conn = adapter.active[tid].conn
            options = [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]
            with patch.object(conn, "reply_permission") as reply:
                for i, names in enumerate((dict(title="ExitPlanMode"), dict(toolName="askuserquestion"))):
                    tool = dict(kind="edit", locations=[{"path": "ok.txt"}], **names)
                    adapter._permission(conn, i, dict(sessionId=tid, options=options, toolCall=tool))
                reply.assert_not_called()
                self.assertEqual(len(adapter.get_thread(tid)["pending_approvals"]), 2)
                for rid in list(adapter.permissions):
                    adapter.answer_approval(tid, rid, "decline")
                self.assertEqual([c.args for c in reply.call_args_list], [(0, "no"), (1, "no")])

    def test_custom_validation(self):
        preset = {"id": "extra", "display_name": "Extra", "command": "extra-cli", "args": ["--acp"]}
        with patch.dict(os.environ, HYPERADE_ACP_CUSTOM=json.dumps([preset])):
            self.assertEqual(load_custom_acp_presets(os.environ["HYPERADE_ACP_CUSTOM"]),
                             [dict(preset, args=("--acp",))])
        for aid in ACP_PRESETS:
            with self.subTest(aid=aid), self.assertRaises(ValueError):
                load_custom_acp_presets(json.dumps([dict(preset, id=aid)]))
        for bad in ([dict(preset, id="../bad")], [dict(preset, id="codex")], [preset, preset],
                    [dict(preset, args=["x&y"])], [dict(preset, command="./extra")], {}, [dict(preset, extra=True)]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_custom_acp_presets(json.dumps(bad))

    def test_approvals(self):
        cases = [("accept", "yes"), ({"approved": True}, "yes"), ({"optionId": "no"}, "no"),
                 ("decline", "no"), ("cancel", None), ("stop", None), ("close", None),
                 ("no_reject", None), ("reject_always", None)]
        for action, selected in cases:
            with self.subTest(action=action):
                adapter = self._wire_adapter()
                self.peer.hold = self.peer.ask = True
                if action in ("no_reject", "reject_always"):
                    self.peer.reject = None if action == "no_reject" else action
                    action = "decline"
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
                    adapter.answer_approval(tid, rid, action)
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

    def test_structured_updates_and_live_message(self):
        adapter = self._wire_adapter()
        self.peer.hold = True
        self.peer.updates = [
            {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "checking"}},
            {"sessionUpdate": "tool_call", "toolCallId": "abc", "kind": "edit", "title": "edit api_key=hidden-input"},
            {"sessionUpdate": "tool_call_update", "toolCallId": "abc", "status": "completed", "content": [
                {"type": "content", "content": {"type": "text", "text": "password=hidden-output\n" + "界" * 30000}},
                {"type": "diff", "path": "test.py", "oldText": "before", "newText": "after"},
            ]},
        ]
        receipt = adapter.start_turn(TurnRequest("work"))
        events = self._contract_events(adapter, 0, 5, lambda e: e.type == "turn.block")
        for event in events:
            validate_agent_event(event.to_dict())
        self.assertTrue(all(e.payload["turn_id"] == receipt["turn_id"] for e in events))
        self.assertEqual([e.payload["op"] for e in events], ["append", "upsert", "upsert", "append", "append"])
        thought, start, tool, change, reply = [e.payload["block"] for e in events]
        self.assertEqual(thought, {"kind": "thinking", "text": "checking"})
        self.assertEqual(start["status"], "running")
        self.assertEqual((tool["name"], tool["call_id"], tool["status"]), ("edit", "abc", "ok"))
        self.assertTrue(tool["truncated"])
        self.assertLessEqual(len(tool["output"].encode()), 65536)
        self.assertIn("[REDACTED]", tool["output"])
        self.assertEqual(change, {"kind": "file_change", "path": "test.py", "status": "M"})
        tid = receipt["thread_id"]
        message = validate_message(adapter.get_thread(tid)["messages"][-1])
        self.assertEqual(message["text"], "Reply")
        self.assertEqual(message["blocks"], [thought, tool, change, reply])
        self.assertNotIn("hidden-", str(self._contract_events(adapter, 0, events[-1].seq)))
        adapter.steer_or_stop(tid, "stop")
        self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        self.assertEqual(adapter.get_thread(tid)["messages"][-1], message)
        reopened = self.adapter()
        self.addCleanup(reopened.close)
        with patch("hyperade_adapter_base.blocks.redact", side_effect=AssertionError("listing projected a tool")):
            self.assertIn(tid, reopened.store.timestamps())
            self.assertEqual(reopened.list_threads()["threads"][0]["preview"], "Reply")
        self.assertEqual(reopened.get_thread(tid)["messages"][-1], message)

    def test_late_locations_reuse_kind_and_cancel_closes_pending_tools(self):
        adapter = self._wire_adapter()
        self.peer.hold = True
        self.peer.updates = [
            {"sessionUpdate": "tool_call", "toolCallId": "remove", "kind": "delete"},
            {"sessionUpdate": "tool_call", "toolCallId": "edit", "kind": "edit"},
            {"sessionUpdate": "tool_call_update", "toolCallId": "remove", "status": "completed",
             "locations": [{"path": "gone.py"}]},
        ]
        tid = adapter.start_turn(TurnRequest("work"))["thread_id"]
        self._contract_events(adapter, 0, 5, lambda e: e.type == "turn.block")
        adapter.steer_or_stop(tid, "stop")
        done, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        events = self._contract_events(adapter, 0, done.seq)
        last = [e.payload["block"] for e in events if e.type == "turn.block"][-1]
        self.assertEqual((last["call_id"], last["status"]), ("edit", "error"))
        removed, pending, change, _ = adapter.get_thread(tid)["messages"][-1]["blocks"]
        self.assertEqual(removed["status"], "ok")
        self.assertEqual(pending, last)
        self.assertEqual(change, {"kind": "file_change", "path": "gone.py", "status": "D"})

    def test_native_history_without_tool_only_reply_stays_aligned(self):
        store = Mock()
        adapter = self.make_adapter(history_store=store)
        self.addCleanup(adapter.close)
        store.list_workspaces.return_value = [{"id": "fixture", "path": str(self.root)}]
        store.read.return_value = ([], 0)
        self.peer.reply = ""
        self.peer.updates = [{"sessionUpdate": "agent_thought_chunk", "content": {"text": "checking"}}]
        tid = adapter.start_turn(TurnRequest("first"))["thread_id"]
        done, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        first = {"role": "user", "text": "first"}
        store.read.return_value = ([first], 1)
        self.peer.reply, self.peer.updates = "Reply", []
        adapter.start_turn(TurnRequest("second", thread_id=tid))
        self._contract_events(adapter, done.seq, 1, lambda e: e.type == "turn.completed")
        store.read.return_value = ([first, {"role": "user", "text": "second"},
                                   {"role": "assistant", "text": "Reply"}], 2)
        rows = adapter.get_thread(tid)["messages"]
        self.assertEqual([m["text"] for m in rows], ["first", "", "second", "Reply"])
        self.assertEqual(rows[1]["blocks"], [{"kind": "thinking", "text": "checking"}])

    def test_tool_updates_respect_message_budget(self):
        adapter = self._wire_adapter()
        self.peer.updates = [{"sessionUpdate": "tool_call", "toolCallId": str(n), "title": "run",
                              "status": "failed", "rawOutput": "x" * 70000} for n in range(6)]
        tid = adapter.start_turn(TurnRequest("work"))["thread_id"]
        self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        row = adapter.get_thread(tid)["messages"][-1]
        self.assertEqual(row["text"], "Reply")
        self.assertLessEqual(len(json.dumps(row["blocks"]).encode()), 256 << 10)
        self.assertEqual(row["blocks"][0]["status"], "error")
        self.assertTrue(row["blocks"][0]["truncated"])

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

    def test_real_usage_passthrough_and_zero_fabrication(self):
        adapter = self._wire_adapter()
        # 1. Standard turn with no usage emits zero turn.metrics and adds no token meta.
        tid = adapter.start_turn(TurnRequest("plain"))["thread_id"]
        done, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        plain_events = self._contract_events(adapter, 0, done.seq)
        self.assertFalse([e for e in plain_events if e.type == "turn.metrics"])
        plain_meta = adapter.get_thread(tid)["messages"][-1].get("meta", {})
        self.assertNotIn("input_tokens", plain_meta)
        self.assertNotIn("output_tokens", plain_meta)

        # 2. Adversarial / invalid token fields are ignored (no fabrication).
        self.peer.updates = [
            {"sessionUpdate": "usage_update", "usage": {"inputTokens": True, "outputTokens": -3}},
            {"sessionUpdate": "usage_update", "usage": {"input_tokens": "10", "output_tokens": 1.5}},
        ]
        self.peer.prompt_extra = {"usage": {"prompt_tokens": False, "completion_tokens": -1}}
        adapter.start_turn(TurnRequest("invalid", thread_id=tid))
        done2, = self._contract_events(adapter, done.seq, 1, lambda e: e.type == "turn.completed")
        bad_events = self._contract_events(adapter, done.seq, done2.seq - done.seq)
        self.assertFalse([e for e in bad_events if e.type == "turn.metrics"])

        # 3. Single-sided usage in session/update never fills 0 for missing side; prompt result updates final usage.
        self.peer.updates = [
            {"sessionUpdate": "usage_update", "usage": {"outputTokens": 45}},
        ]
        self.peer.prompt_extra = {"usage": {"inputTokens": 120, "outputTokens": 50}}
        receipt = adapter.start_turn(TurnRequest("counted", thread_id=tid))
        done3, = self._contract_events(adapter, done2.seq, 1, lambda e: e.type == "turn.completed")
        events3 = self._contract_events(adapter, done2.seq, done3.seq - done2.seq)
        metrics_events = [e for e in events3 if e.type == "turn.metrics"]
        self.assertEqual(len(metrics_events), 2)
        for ev in metrics_events:
            validate_agent_event(ev.to_dict())
            self.assertEqual(ev.payload["turn_id"], receipt["turn_id"])
        self.assertEqual(metrics_events[0].payload, {"turn_id": receipt["turn_id"], "output_tokens": 45})
        self.assertNotIn("input_tokens", metrics_events[0].payload)
        self.assertEqual(metrics_events[1].payload, {"turn_id": receipt["turn_id"], "input_tokens": 120, "output_tokens": 50})
        msg = validate_message(adapter.get_thread(tid)["messages"][-1])
        self.assertEqual((msg["meta"]["input_tokens"], msg["meta"]["output_tokens"]), (120, 50))
