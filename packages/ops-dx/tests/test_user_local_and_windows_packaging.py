import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from hyperade_hub_gateway import __main__ as hub_cli
from hyperade_hub_gateway.paths import default_data_dir
from hyperade_ops_dx import launcher


class UserLocalHubDataTests(unittest.TestCase):
    def test_absolute_user_base_and_unsafe_relative_base_fallback(self):
        windows = os.name == "nt"
        key = "LOCALAPPDATA" if windows else "XDG_STATE_HOME"
        app = "HyperADE" if windows else "hyperade"
        fallback = "AppData/Local" if windows else ".local/state"
        home = Path.home()
        custom = home / "test-state"
        with patch.dict(os.environ, {key: str(custom)}):
            self.assertEqual(default_data_dir(), custom / app / "hub-data")
        for value in ("", "relative"):
            with patch.dict(os.environ, {key: value}):
                self.assertEqual(default_data_dir(), home / fallback / app / "hub-data")

    def test_both_parsers_default_to_user_local_and_preserve_explicit_path(self):
        default = str(default_data_dir())
        self.assertTrue(Path(default).is_absolute())
        for args, expected in (([], default), (["--data-dir", "explicit-data"], "explicit-data")):
            with self.subTest(args=args):
                hub = Mock(registry={"hub": {}})
                hub.closed.is_set.return_value = False
                with patch.object(hub_cli.sys, "argv", ["hub", *args]), \
                     patch.object(hub_cli, "Gateway", return_value=hub) as gateway, \
                     patch.object(hub_cli, "GatewayServer"), patch.object(launcher, "run_up") as up:
                    hub_cli.main()
                    self.assertEqual(launcher.main(args), 0)
                    self.assertEqual(gateway.call_args.kwargs["data_dir"], expected)
                    self.assertEqual(up.call_args.args[0].data_dir, expected)


class WindowsPackagingTests(unittest.TestCase):
    def test_lite_requires_nonempty_webview2_loader_at_root(self):
        with patch.object(sys, "path", [str(Path(__file__).resolve().parents[3]), *sys.path]):
            from scripts.verify.verify_release_bundle import check_windows

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("HyperADEShell.exe", "HyperADEShell.dll", "HyperADEShell.deps.json",
                         "HyperADEShell.runtimeconfig.json", "Microsoft.Web.WebView2.Core.dll",
                         "Microsoft.Web.WebView2.Wpf.dll", "hub/adapters.zip"):
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_bytes(b"fixture")
            loader = root / "WebView2Loader.dll"
            nested = root / "runtimes/win-x64/native" / loader.name
            nested.parent.mkdir(parents=True)
            nested.write_bytes(b"loader")
            for state in ("missing", "empty"):
                if state == "empty":
                    loader.touch()
                with self.subTest(state=state), self.assertRaisesRegex(ValueError, r"WebView2Loader\.dll"):
                    check_windows(root, "lite")
            nested.replace(loader)
            check_windows(root, "lite")

    def test_powershell_packager_parses(self):
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell:
            self.skipTest("PowerShell is not available")
        root = Path(__file__).resolve().parents[3]
        command = """
            $tokens = $null
            $errors = $null
            $script = (Resolve-Path -LiteralPath 'scripts/package-win.ps1').Path
            $ast = [System.Management.Automation.Language.Parser]::ParseFile($script, [ref]$tokens, [ref]$errors)
            if ($errors.Count) { $errors | Out-String | Write-Error; exit 1 }
            # The scripts embedded as here-strings are separate parser inputs.
            $ast.FindAll({ param($node)
                $node -is [System.Management.Automation.Language.StringConstantExpressionAst] -and
                $node.StringConstantType -eq 'SingleQuotedHereString'
            }, $true) | ForEach-Object {
                $null = [System.Management.Automation.Language.Parser]::ParseInput($_.Value, [ref]$tokens, [ref]$errors)
                if ($errors.Count) { $errors | Out-String | Write-Error; exit 1 }
            }
        """
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                                cwd=root, env=env, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
