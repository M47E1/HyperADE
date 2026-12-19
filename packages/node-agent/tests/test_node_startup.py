"""Standalone Node state and SSH parent lifecycle."""

import io
import os
import stat
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from hyperade_node_agent import NodeApp, __main__ as cli


class NodeStartupTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows 8.3 startup preflight")
    def test_short_agent_alias_in_drop_root_precedes_node_state_creation(self):
        from hyperade_loopback_auth import _windows

        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            alias = root / "AGENT~1"
            alias.mkdir()
            original = _windows._long_child

            def expand(handle, child):
                actual = original(handle, child)
                return actual.with_name("." + "codex") if child == alias else actual

            with (patch.object(_windows, "_long_child", side_effect=expand),
                  patch("hyperade_node_agent.app.ensure_state_dir") as mkdir,
                  self.assertRaisesRegex(PermissionError, "Protected startup")):
                NodeApp(data_dir=root / "node", drop_dir=alias / "drop")
            mkdir.assert_not_called()
            self.assertFalse((alias / "drop").exists())

    def test_node_rejects_protected_locations_before_creating_state_or_reading_identity(self):
        with (TemporaryDirectory() as temp, patch("hyperade_node_agent.app.ensure_state_dir") as mkdir,
              patch("hyperade_node_agent.app._node_seed") as seed):
            data = Path(temp).resolve() / "data"
            for agent in ("CLAUDE", "codex"):
                protected = data.parent / ("." + agent) / "node"
                for flag in ("--data-dir", "--drop-dir", "--artifact-root", "--ext-dir"):
                    args = ["node", "--data-dir", str(data), flag, str(protected)]
                    with (self.subTest(agent=agent, flag=flag), patch.object(sys, "argv", args),
                          redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as failure):
                        cli.main()
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn("Protected startup location", err.getvalue())
                with self.assertRaises(PermissionError):
                    NodeApp(data_dir=data, outbox_dir=protected)
            mkdir.assert_not_called()
            seed.assert_not_called()
            self.assertFalse(data.exists())

    def test_ssh_parent_eof_keeps_grace_and_reattachment_callback(self):
        done = Event()
        stop_requested = Mock(return_value=False)
        args = ["node", "--parent-stdin", "--parent-stdin-grace", "120"]
        with (patch.object(sys, "argv", args), patch.object(sys, "stdin", None),
              patch.object(cli, "NodeApp"), patch.object(cli, "NodeServer") as factory):
            server = factory.return_value.__enter__.return_value
            server.shutdown_after_grace.side_effect = lambda *_: done.set()
            server.serve_forever.side_effect = lambda **_: self.assertTrue(done.wait(2))
            cli.main(stop_requested=stop_requested)
            server.shutdown_after_grace.assert_called_once_with(120, stop_requested)
            server.shutdown.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX state directory modes")
    def test_node_first_boot_protects_shared_parent_before_identity(self):
        with TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=str(Path(temp).resolve())):
            node = NodeApp(adapters={}, drop_enabled=False)
            try:
                state = Path(temp).resolve() / "hyperade"
                for directory in (state, state / "nodes", node.data_dir):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            finally:
                node.close()
