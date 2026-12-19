"""Standalone Node state and SSH parent lifecycle."""

import os
import stat
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from hyperade_node_agent import NodeApp, __main__ as cli


class NodeStartupTests(unittest.TestCase):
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
