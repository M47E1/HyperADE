import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from hyperade_node_agent.discovery import diagnostics


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for guard in (patch("os.get_exec_path", return_value=[str(self.root)]),
                      patch("hyperade_adapter_base.discovery.cli_fallbacks", return_value=[]),
                      patch("hyperade_adapter_dsh._discover", return_value=([], None))):
            guard.start()
            self.addCleanup(guard.stop)

    def row(self, aid, adapters=None, **kwargs):
        row = next(r for r in diagnostics(adapters or {}, (), **kwargs) if r["id"] == aid)
        self.assertNotIn(self.root.name, json.dumps(row))
        return row

    def test_claude_acp_is_a_builtin_optional_adapter(self):
        row = self.row("claude-acp")
        self.assertEqual((row["group"], row["display_name"], row["login_cmd"]), ("optional", "Claude ACP", "claude"))
        self.assertEqual(row["install_cmd"], "npm install -g @agentclientprotocol/claude-agent-acp")

    def test_missing_and_unusable_explicit_paths_are_distinct(self):
        offline = Mock(health=Mock(return_value={"online": False}))
        row = self.row("codex", {"codex": offline})
        self.assertEqual((row["status"], row["executable_found"], row["reason_code"]),
                         ("not_installed", False, "not_in_path"))
        exe = self.root / "fixture.exe"
        paths = {"codex": str(exe)}
        self.assertEqual(self.row("codex", adapter_paths=paths)["reason_code"], "path_unavailable")
        exe.touch()
        exe.chmod(0o700)
        with patch("os.access", return_value=False):
            denied = self.row("codex", {"codex": offline}, adapter_paths=paths)
            self.assertEqual(denied["reason_code"], "unsafe_permissions")
            self.assertTrue(denied["reason_text"])
        self.assertEqual(self.row("codex", adapter_paths=paths)["reason_code"], "adapter_unavailable")

    @unittest.skipUnless(os.name == "nt", "Windows VS Code launcher")
    def test_skipped_shim_does_not_mask_an_installed_cli(self):
        shim = self.root / "copilot-shim"
        shim.mkdir()
        (shim / "copilot.exe").touch()
        with patch("os.get_exec_path", return_value=[str(shim), str(self.root)]):
            self.assertEqual(self.row("copilot")["reason_code"], "shim_skipped")
            (self.root / "copilot.exe").touch()
            row = self.row("copilot")
            self.assertTrue(row["executable_found"])
            self.assertEqual(row["reason_code"], "adapter_unavailable")

    def test_unknown_probe_details_and_exception_paths_are_not_diagnostics(self):
        path = str(self.root / "private.exe")
        adapter = Mock(exe=path, health=Mock(return_value={"online": True}))
        meta = {"probe_status": "error", "probe_message": path, "reason_code": path, "reason_text": path}
        row = self.row("codex", {"codex": adapter}, metadata={"codex": meta})
        self.assertEqual(row["executable_path"], "private.exe")
        self.assertEqual(row["reason_code"], "probe_failed")
        with patch("hyperade_node_agent.discovery.find_cli", side_effect=PermissionError(path)):
            self.assertEqual(self.row("codex")["reason_code"], "unsafe_permissions")
