import json
import os
from pathlib import Path
import sys
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from adapter_fixtures import PipeProcess, until, write_json
from hyperade_adapter_base import AdapterContractMixin, TurnRequest
import hyperade_adapter_dsh as dsh


class Peer:
    def __init__(self):
        self.calls, self.prompts, self.children = [], [], []
        self.hold = self.failure = False
        self.output = None

    def spawn(self, argv, **options):
        self.calls.append(argv)
        number = len(self.calls)
        hold = self.hold

        def drive(src, out, stop):
            self.prompts.append(src.read())
            if self.output is not None:
                out.write(self.output)
                return
            native = argv[argv.index("--session-id") + 1] if "--session-id" in argv else f"session-{number}"
            write_json(out, type="session", sessionId=native)
            write_json(out, type="text", text="First ")
            if hold:
                stop.wait(5)
                return
            write_json(out, tag="delta", delta="second")
            write_json(out, type="final", text="First second", sessionId=native,
                       reason={"kind": "error" if self.failure else "completed"})

        self.children.append(PipeProcess(drive, **options))
        return self.children[-1]


class DshTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.peer = Peer()
        return self.adapter()

    def adapter(self):
        with patch.dict(os.environ, {"HYPERADE_DSH_PROFILE": "", "HYPERADE_DSH_PATCH": ""}):
            return dsh.DshAdapter(cli_path=str(Path(sys.executable).resolve()), data_dir=self.root / "threads",
                                  workspace_roots=[self.root], spawn=self.peer.spawn, timeout=2)

    def test_worktree_environment_is_child_only(self):
        adapter = self._contract_adapter()
        slot = {"HYPERADE_WORKTREE_ID": "test", "HYPERADE_WORKTREE_SLOT": "2", "HYPERADE_PORT_BASE": "19020"}
        parent = os.environ.copy()
        for base in (None, {"ELECTRON_RUN_AS_NODE": "1", "HYPERADE_WORKTREE_SLOT": "old"}):
            adapter.env = base
            expected = (parent if base is None else base.copy())
            with patch.object(adapter, "spawn", wraps=adapter.spawn) as spawn:
                tid = adapter.start_turn(TurnRequest("test", worktree_env=tuple(slot.items())))["thread_id"]
                until(lambda: not adapter.get_thread(tid)["running"])
                self.assertEqual(spawn.call_args.kwargs["env"], expected | slot)
            self.assertEqual(adapter.env, expected if base is not None else None)
            self.assertEqual(os.environ.copy(), parent)

    def test_output_resume_and_stdin_safety(self):
        adapter = self._contract_adapter()
        prompt = 'line one\n"; %PATH% & | > 🚦'
        tid = adapter.start_turn(TurnRequest(prompt))["thread_id"]
        until(lambda: not adapter.get_thread(tid)["running"])
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], "First second")
        self.assertEqual(self.peer.calls[0][1:], ["--profile", "headless", "--json"])
        self.assertEqual(self.peer.prompts[0], prompt.encode())
        adapter.close()
        other = self.adapter()
        self.addCleanup(other.close)
        other.start_turn(TurnRequest("Continue", thread_id=tid))
        until(lambda: not other.get_thread(tid)["running"])
        self.assertEqual(self.peer.calls[1][1:], ["--profile", "headless", "--json", "--session-id", "session-1"])
        self.assertEqual(self.peer.prompts[1], b"Continue")
        self.peer.output = b"Plain final\n"
        plain = other.start_turn(TurnRequest("Plain"))["thread_id"]
        until(lambda: not other.get_thread(plain)["running"])
        self.assertEqual(other.get_thread(plain)["messages"][-1]["text"], "Plain final")

    def _run_output(self, output):
        adapter = self._contract_adapter()
        self.peer.output = output
        tid = adapter.start_turn(TurnRequest("Initial"))["thread_id"]
        done, = self._contract_events(adapter, 0, 1, lambda e: e.type in ("turn.completed", "turn.failed"))
        return adapter, tid, done

    def test_empty_or_malformed_output_is_not_a_successful_turn(self):
        for output in (b"", b" \r\n", b'{"type":"final",\n', b'{"type":"text","text":"partial"}\n',
                       b'{"type":"final"}', b'{"type":"final","text":42}', b'{"type":"completed","text":"   "}',
                       b'{"type":"delta","text":"hi"}\n{"type":"final","text":42}'):
            with self.subTest(output=output):
                _, _, done = self._run_output(output)
                self.assertEqual((done.type, done.payload.get("code")), ("turn.failed", "protocol_error"))

    def test_empty_terminal_preserves_delta_text(self):
        for terminal in (b'{"type":"completed","text":"   "}', b'{"type":"final"}', b'{"type":"final","text":null}'):
            with self.subTest(terminal=terminal):
                adapter, tid, done = self._run_output(b'{"type":"delta","text":"hi"}\n' + terminal)
                self.assertEqual(done.type, "turn.completed")
                self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], "hi")

    def test_malformed_prefix_does_not_hide_a_valid_reply(self):
        adapter, tid, done = self._run_output(b'{"type":\n{"tag":"completed","session_id":"valid","content":"Answer"}\n')
        self.assertEqual(done.type, "turn.completed")
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], "Answer")

    def test_rejects_invalid_or_changed_session_before_emitting_text(self):
        for fields in ({"sessionId": "--bad"}, {"sessionId": ""}, {"session_id": 42}, {"sessionId": "other"},
                       {"sessionId": "original", "session_id": "other"}):
            with self.subTest(fields=fields):
                frame = json.dumps(dict(type="final", text="wrong", **fields)).encode()
                adapter, tid, done = self._run_output(b'{"type":"session","session_id":"original"}\n' + frame)
                self.assertEqual((done.type, done.payload.get("code")), ("turn.failed", "protocol_error"))
                self.assertFalse(any(e.type == "turn.delta" for e in self._contract_events(adapter, 0, done.seq)))
                self.assertEqual(adapter.get_thread(tid)["messages"], [{"role": "user", "text": "Initial"}])
                self.assertEqual(adapter.store.record(tid)["native"], "original")

    def test_close_reaps_active_child(self):
        adapter = self._contract_adapter()
        self.peer.hold = True
        tid = adapter.start_turn(TurnRequest("Wait"))["thread_id"]
        self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.delta")
        adapter.close()
        self.assertTrue(self.peer.children[0].done.is_set())
        self.assertFalse(adapter.get_thread(tid)["running"])

    def test_restart_then_stop_cleans_both_children(self):
        adapter = self._contract_adapter()
        self.peer.hold = True
        env = (("HYPERADE_PORT_BASE", "19010"),)
        receipt = adapter.start_turn(TurnRequest("Initial", worktree_env=env))
        tid = receipt["thread_id"]
        until(lambda: adapter.get_thread(tid)["messages"][-1]["role"] == "assistant")
        with patch.object(adapter, "spawn", wraps=adapter.spawn) as spawn:
            second = adapter.steer_or_stop(tid, "steer", "Changed")
            self.assertEqual(spawn.call_args.kwargs["env"], os.environ.copy() | dict(env))
        self.assertEqual(second["mode"], "restart")
        self.assertNotEqual(second["turn_id"], receipt["turn_id"])
        self.assertEqual(self.peer.calls[1][-2:], ["--session-id", "session-1"])
        self.assertIsNotNone(self.peer.children[0].poll())
        adapter.steer_or_stop(tid, "stop")
        self.assertTrue(all(p.done.is_set() for p in self.peer.children))
        self.assertFalse(adapter.get_thread(tid)["running"])

    def test_main_exit_drains_stdout_held_by_a_real_grandchild(self):
        adapter = self._contract_adapter()
        adapter.list_workspaces = lambda: [{"id": "fixture", "path": str(self.root)}]
        script = (
            "import subprocess,sys;sys.stdin.buffer.read();"
            "subprocess.Popen([sys.executable,'-S','-c','import time;time.sleep(12)']);"
            "print('{\"type\":\"delta\",\"text\":\"First \"}',flush=True);"
            "print('{\"type\":\"final\",\"text\":\"First second\"}',flush=True)"
        )

        def spawn(_, **options):
            child = subprocess.Popen([sys.executable, "-S", "-c", script], **options)
            self.addCleanup(adapter._terminate, child)
            return child

        adapter.spawn = spawn
        tid = adapter.start_turn(TurnRequest("fixture"))["thread_id"]
        until(lambda: not adapter.get_thread(tid)["running"])
        self.assertEqual(adapter.get_thread(tid)["messages"][-1]["text"], "First second")
        done, = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.completed")
        self.assertEqual(done.payload["status"], "completed")

    def test_discovery_path_then_windows_desktop(self):
        adapter = self._contract_adapter()
        self.assertTrue(adapter.health()["online"])
        with patch.object(dsh, "find_cli", return_value=sys.executable) as find:
            self.assertEqual(dsh._discover(None), ([sys.executable], None))
            find.assert_called_once_with("dsh", None, windows_suffixes=(".exe", ".cmd", ".ps1"))
        desktop = self.root / "Programs" / "DeepSeek Harness"
        cmd = desktop / "resources/runtime/cli/bin/dsh.cmd"
        cmd.parent.mkdir(parents=True)
        cmd.touch()
        with patch.object(dsh, "find_cli", return_value=None), patch.dict(os.environ, LOCALAPPDATA=str(self.root)), \
                patch.object(dsh, "os", wraps=os) as os_mock:
            os_mock.name, os_mock.environ = "nt", os.environ
            self.assertEqual(dsh._discover(None), ([str(cmd)], None))
            cmd.unlink()
            (desktop / "DeepSeek Harness.exe").touch()
            (desktop / "resources/app.asar").touch()
            argv, env = dsh._discover(None)
            self.assertEqual(argv[1], "--expose-internals")
            self.assertTrue(argv[2].endswith("cli.js"))
            self.assertEqual(env["ELECTRON_RUN_AS_NODE"], "1")

    def test_patch_validation_and_failure_terminal(self):
        adapter = self._contract_adapter()
        adapter.patch = str(self.root)
        self._contract_error((400,), adapter.start_turn, TurnRequest("Invalid patch"))
        patchfile = self.root / "a patch.yml"
        patchfile.touch()
        adapter.patch = str(patchfile)
        adapter.profile = "custom-headless"
        self.peer.failure = True
        adapter.start_turn(TurnRequest("Fail"))
        events = self._contract_events(adapter, 0, 1, lambda e: e.type == "turn.failed")
        self.assertEqual(events[0].payload["code"], "agent_error")
        self.assertEqual(self.peer.calls[0][1:], ["--profile", "custom-headless", "--patch", str(patchfile), "--json"])

    def test_production_line_budget(self):
        self.assertLessEqual(sum(len(p.read_text(encoding="utf-8").splitlines())
                                 for p in Path(dsh.__file__).parent.rglob("*.py")), 350)
