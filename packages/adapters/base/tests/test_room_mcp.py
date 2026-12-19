"""Contract, streaming boundary and ordinary text tests, without an installed CLI."""

from dataclasses import FrozenInstanceError, replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote, quote_plus

from hyperade_adapter_base import AdapterError, RoomMcpLaunch, TurnRequest, normalize_turn_request
from hyperade_adapter_base.room_process import RoomHomes
from hyperade_adapter_base.room_projection import RoomRedactor


class RoomTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / "workspace"
        self.work.mkdir()
        private = self.root / ".hyperade-private"
        private.mkdir(mode=0o700)
        self.token = "rmtok-" + "9a" * 32
        self.launch = RoomMcpLaunch("::1", 1234, str(private / "seat + 雪.token"),
                                    str(private / "loopback.token"), 2, 3)

    def test_local_capability_is_not_a_wire_field(self):
        req = normalize_turn_request({"prompt": " hi "}, room_mcp=self.launch)
        self.assertIs(normalize_turn_request(replace(req, model="model")).room_mcp, self.launch)
        self.assertNotIn(self.launch.token_file, repr((req, self.launch)))
        with self.assertRaises(FrozenInstanceError):
            self.launch.hub_port = 2
        for value in (None, {}, self.launch):
            with self.assertRaises(AdapterError):
                normalize_turn_request({"prompt": "hello", "room_mcp": value})
        with self.assertRaises(AdapterError):
            TurnRequest("test", room_mcp={"args": ["--allow-spawn"]})
        for field, bad in {
            "hub_host": ["127.0.0.2", "0.0.0.0", "localhost:3", [], None],
            "hub_port": [-1, 0, True, 65536, "1000"],
            "token_file": ["relative.token", 1, str(self.root / ".." / "bad.token"),
                           str(self.root / "bad.txt"), str(self.root / (self.token + ".token"))],
            "hub_token_file": [self.launch.token_file, "bad"],
            "seat_epoch": [0, -8, "1", False], "room_epoch": [-1, 1.25, True],
        }.items():
            for value in bad:
                with self.subTest(field=field, value=value), self.assertRaises(AdapterError) as error:
                    replace(self.launch, **{field: value})
                self.assertNotIn(self.token, str(error.exception))

    def test_stdio_entry_isolated_from_workspace_and_parent(self):
        package = self.root / "hyperade_mcp_server"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "__main__.py").write_text(
            "import os, sys, json\nprint(json.dumps([sys.argv[1:],os.getcwd(),"
            "sys.flags.isolated,os.getenv('HYPERADE_ROOM_TOKEN')]))", encoding="utf-8")
        (self.work / "hyperade_mcp_server.py").write_text("raise RuntimeError()", encoding="utf-8")
        homes = RoomHomes()
        with patch.dict(os.environ, HYPERADE_ROOM_TOKEN=self.token, PYTHONPATH=str(self.work), OTHER=self.token):
            room = homes.prepare(self.launch, self.work)
            self.addCleanup(homes.release, room)
            with patch("hyperade_adapter_base.room_process.__file__", str(self.root / "adapters.zip/base/module.py")):
                flags = room.configure("claude-code")
            self.assertFalse({"PYTHONPATH", "HYPERADE_ROOM_TOKEN", "OTHER"} & room.env.keys())
            self.assertEqual(os.environ["HYPERADE_ROOM_TOKEN"], self.token)
        entry = json.loads(Path(flags[-1]).read_bytes())["mcpServers"]["hyperade-room"]
        argv = [entry["command"], *entry["args"]]
        self.assertNotIn(self.token, repr((argv, room.env)))
        result = subprocess.run(argv, env=dict(room.env, HYPERADE_ROOM_TOKEN=self.token), cwd=self.work,
                                capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(result.stdout), [[
            "--room-only", "--room-token-file", self.launch.token_file, "--hub-host", "::1", "--hub-port", "1234",
            "--token-file", self.launch.hub_token_file, "--seat-epoch", "2", "--room-epoch", "3",
        ], str(room.home), 1, None])

    def test_all_stream_cuts_and_snapshot_independence(self):
        guard = RoomRedactor(self.launch)
        for secret in (self.token, self.launch.token_file, self.launch.hub_token_file):
            for value in {secret, quote(secret), quote(secret, safe=""), quote_plus(secret), json.dumps(secret)[1:-1]}:
                for i in range(1, len(value)):
                    self.assertEqual(guard.feed("text", "ok!" + value[:i]), "ok!")
                    self.assertEqual(guard.message({"summary": value}), ({"summary": "[REDACTED]"}, True))
                    self.assertEqual(guard.feed("thinking", "isolated."), "isolated.")
                    self.assertEqual(guard.feed("text", value[i:] + "!"), "[REDACTED]!")
                self.assertEqual(guard.final_text("ok!" + value[:-1]), "ok!")
                with self.assertRaises(AdapterError):
                    guard.message({"id": value})
        guard.feed("text", self.token[:-1])
        self.assertFalse(list(guard.finish()))
        self.assertFalse(guard.pending)

    def test_fidelity_at_every_boundary_and_long_near_matches(self):
        guard = RoomRedactor(self.launch)
        for value in ("user", "answer", "r", "rmt", "src/user/answer.py", str(self.root / "answer"),
                      "https://example.org/user?q=answer%20r&next=/", "def answer(user):\n    return user",
                      "print('rmtok-not-a-token')", "Ω 雪 /"):
            self.assertEqual(guard.final_text(value), value)
            result = "".join(guard.feed("delta", c) for c in value)
            self.assertEqual(result + "".join(t for _, t in guard.finish()), value)
        text = ("rmtok-" + "0" * 63 + "/user/answer!\n") * 12000
        self.assertEqual(guard.final_text(text), text)

    def test_one_character_path_chunks_only_advance_new_input(self):
        value = str(self.root / ("x" * 2048 + ".token"))
        guard = RoomRedactor(replace(self.launch, token_file=value))
        literal = next(entry for entry in guard.literals if entry.value == value)
        with patch.object(literal, "step", wraps=literal.step) as step:
            self.assertEqual("".join(guard.feed("text", c) for c in value), "[REDACTED]")
            self.assertLessEqual(step.call_count, len(value))
        self.assertFalse(guard.pending)

    def test_content_preserves_owner_and_matches_across_visual_boundaries(self):
        guard = RoomRedactor(self.launch)
        for value in (self.token, self.launch.token_file, quote_plus(self.launch.token_file)):
            pieces = []
            for i, char in enumerate(value):
                pieces.extend(guard.content("text", i, char))
            self.assertEqual(pieces, [(("text", 0), "[REDACTED]")])
        for cut in (1, 5, 16, 69):
            parts = list(guard.content("text", "a", self.token[:cut]))
            parts.extend(guard.content())
            parts.extend(guard.content("text", "b", self.token[cut:]))
            self.assertNotIn(self.token, "".join(chunk for _, chunk in parts))
            self.assertEqual(parts[-1][1], "[REDACTED]")
        self.assertEqual(list(guard.content("text", "first", "user")), [(("text", "first"), "use")])
        self.assertEqual(list(guard.content("text", "second", "!")),
                         [(("text", "first"), "r"), (("text", "second"), "!")])

    def test_only_one_matching_plain_transcript_survives(self):
        homes = RoomHomes()
        old = homes.prepare(self.launch, self.work)
        history = Path("projects") / "work" / "session.jsonl"
        (old.home / history).parent.mkdir(parents=True)
        (old.home / history).write_bytes(b"hello\n")
        (old.home / "unexpected").touch()
        homes.release(old, "session")
        self.assertFalse(old.home.exists())
        fresh = homes.prepare(self.launch, self.work, "session")
        self.addCleanup(homes.release, fresh)
        self.assertNotEqual(old.home, fresh.home)
        self.assertEqual((fresh.home / history).read_bytes(), b"hello\n")
        self.assertFalse((fresh.home / "unexpected").exists())

    def test_unconfirmed_exit_pins_private_state_without_harvesting(self):
        homes = RoomHomes()
        self.addCleanup(homes.close)
        previous = homes.prepare(self.launch, self.work)
        path = previous.home / "projects" / "work" / "session.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"previous\n")
        homes.release(previous, "session")
        self.assertIn("session", homes._saved)
        room = homes.prepare(self.launch, self.work, "session")
        room.child = unittest.mock.Mock()
        room.child.wait.side_effect = subprocess.TimeoutExpired("fixture", 0)
        with self.assertLogs("hyperade_adapter_base.room_process", "WARNING"):
            homes.release(room, "session")
        self.assertTrue(room.home.exists())
        self.assertFalse(homes._saved)
        room.child.wait.side_effect = None
        room.child.wait.return_value = 0
        homes.close()
        self.assertFalse(room.home.exists())
