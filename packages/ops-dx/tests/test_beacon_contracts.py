"""Verify the adapter-to-ledger boundary and doctor launcher diagnostics without invoking a CLI."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_acp import ACP_PRESETS
from hyperade_adapter_acp.transport import _rpc_error
from hyperade_adapter_base import discovery
from hyperade_ops_dx import doctor
from hyperade_ops_dx.usage_ledger import classify_quota_failure

COMMANDS = {"gemini-cli": "gemini", "opencode": "opencode"}


class BeaconContracts(unittest.TestCase):
    def test_rpc_failure_links_to_online_quota_alternatives(self):
        for aid, other in (("gemini-cli", "opencode"), ("opencode", "gemini-cli")):
            for rpc in (dict(code=429, message="Retry later"),
                        dict(code=-32000, message="Provider failed", data={"status": "RESOURCE_EXHAUSTED"})):
                failure = _rpc_error(rpc)
                self.assertEqual((failure.status, failure.code), (429, "rate_limited"))
                hint = classify_quota_failure(failure.code, str(failure), current_adapter=aid,
                                              available_adapters=[aid, other, "codex", "claude-code"])
                self.assertEqual(hint.reason, "quota_error_code")
                self.assertEqual(hint.suggested_adapters, ("claude-code", "codex", other))
            failure = _rpc_error(dict(code=404, message="thread not found"))
            hint = classify_quota_failure(failure.code, str(failure), current_adapter=aid, available_adapters=[other])
            self.assertFalse(hint.is_quota_error)
            self.assertEqual(hint.suggested_adapters, ())

    def report(self, **kwargs):
        with TemporaryDirectory() as root:
            return doctor.run_doctor(repo_root=root, runner=Mock(side_effect=FileNotFoundError),
                                     port_probe=lambda *_: False, **kwargs)

    def check_paths(self, report, paths):
        rows = {row["id"]: row for row in report["adapters"]}
        for aid, command in COMMANDS.items():
            self.assertEqual(command, ACP_PRESETS[aid]["command"])
            self.assertEqual(rows[aid], dict(id=aid, command=command, available=True, path=paths[command]))
            self.assertIn(aid, report["dimensions"]["agents"]["available"])

    def test_windows_launcher_suffixes_even_when_pathext_omits_scripts(self):
        for suffix in (".exe", ".cmd", ".bat", ".ps1"):
            with self.subTest(suffix=suffix), TemporaryDirectory() as root:
                folder = Path(root).resolve()
                paths = {}
                for command in COMMANDS.values():
                    binary = folder / (command + suffix)
                    binary.touch(mode=0o700)
                    paths[command] = str(binary)
                # Exercise real find_cli search in a private directory, not the host PATH.
                with patch.object(discovery, "os", wraps=os) as platform, patch.object(doctor.shutil, "which", return_value=None):
                    platform.name, platform.path, platform.pathsep = "nt", os.path, ";"
                    platform.X_OK, platform.environ = os.X_OK, {"PATHEXT": ".EXE"}
                    platform.get_exec_path.return_value = [str(folder)]
                    self.check_paths(self.report(), paths)

    def test_posix_binaries_and_missing_cli_hints(self):
        paths = {name: "/opt/tools/" + name for name in COMMANDS.values()}
        self.check_paths(self.report(which=paths.get), paths)
        report = self.report(which={"codex": "/opt/tools/codex"}.get)
        hints = " ".join(report["dimensions"]["agents"]["hints"])
        for aid, command in COMMANDS.items():
            row = next(item for item in report["adapters"] if item["id"] == aid)
            self.assertFalse(row["available"])
            self.assertIsNone(row["path"])
            self.assertIn(command, hints)
        empty = self.report(which=lambda _: None)["dimensions"]["agents"]
        self.assertEqual(empty["status"], "none")
        self.assertIn("PATH", " ".join(empty["hints"]))
