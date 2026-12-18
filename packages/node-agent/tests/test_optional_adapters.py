import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hyperade_node_agent import NodeApp


class OptionalAdaptersTest(unittest.TestCase):
    def test_node_only_attaches_installed_or_enabled_adapters(self):
        detected = {"opencode", "goose", "auggie", "cline", "copilot"}
        custom = '[{"id":"extra","display_name":"Extra","command":"extra-cli","args":["--acp"]}]'
        for installed in (False, True):
            with self.subTest(installed=installed), TemporaryDirectory() as folder, \
                    patch.dict(os.environ, {"HYPERADE_ENABLE_ADAPTERS": "kimi-code,extra" if installed else "",
                                           "HYPERADE_ACP_CUSTOM": custom}), \
                    patch("hyperade_adapter_acp.adapter.find_cli", side_effect=lambda n, *a, **k:
                          sys.executable if installed and n in detected else None), \
                    patch("hyperade_adapter_codex.adapter.find_cli", return_value=None), \
                    patch("hyperade_adapter_claude_code.find_cli", return_value=None), \
                    patch("hyperade_node_agent.discovery.find_cli", return_value=None), \
                    patch("hyperade_adapter_pi_rpc.find_cli", return_value=sys.executable if installed else None), \
                    patch("hyperade_adapter_dsh._discover", return_value=([], None)):
                root = Path(folder).resolve()
                app = NodeApp(data_dir=root, drop_enabled=False, adapters={}, auto_probe=False)
                try:
                    app.discover_adapters()
                    adapters = app.health()["adapters"]
                    self.assertEqual(list(adapters)[:3], ["codex", "agy-acp", "claude-code"])
                    expected = {"codex", "agy-acp", "claude-code"}
                    if installed:
                        expected |= detected | {"pi-rpc", "kimi-code", "extra"}
                        optional = {row["id"] for row in app.diagnose_adapters() if row["group"] == "optional"}
                        self.assertTrue(detected <= optional)
                        self.assertTrue(adapters["pi-rpc"]["online"])
                        self.assertFalse(adapters["extra"]["online"])
                    self.assertEqual(set(adapters), expected)
                finally:
                    app.close()
