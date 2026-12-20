"""Offline crypto selection tests. No interpreter, package install or browser is launched."""

from contextlib import redirect_stderr, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hyperade_hub_gateway import __main__ as hub_cli
from hyperade_hub_gateway.setup import SetupStore, validate_setup
from hyperade_loopback_auth import ENV_TOKEN, fs
from hyperade_ops_dx import crypto_env as crypto, launcher


DEFAULT = ("-I", "-S", "-B")
ENABLED = ("-I", "-B")
PYTHON = "python.exe" if os.name == "nt" else "python"
OK = subprocess.CompletedProcess([], 0, stdout=b"crypto-ok\n")


class CryptoEnvTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "hub"
        self.venv = self.data / "crypto-venv"
        self.exe = self.venv / ("Scripts" if os.name == "nt" else "bin") / PYTHON
        self.setup = self.data / ".hyperade-private" / "setup.json"
        self.legacy = self.data / "setup.json"
        run = patch.object(subprocess, "run", return_value=OK)
        self.run = run.start()
        self.addCleanup(run.stop)

    def executable(self, path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
        path.chmod(0o700)
        return path

    def private_venv(self):
        fs.ensure_state_dir(self.data)
        fs.ensure_state_dir(self.venv)
        (self.venv / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
        return self.executable(self.exe)

    def fallback(self):
        self.assertEqual(crypto.resolve_hub_python(self.data, "default"), ("default", DEFAULT))

    def test_missing_environment_and_status_are_read_only(self):
        self.fallback()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(crypto.main(["status", "--data-dir", str(self.data)]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"crypto_available": False, "source": "default"})
        self.assertFalse(self.data.exists())
        self.run.assert_not_called()

    def test_source_cli_forwards_crypto_arguments_without_launching_hub(self):
        script = Path(__file__).resolve().parents[3] / "scripts" / "hyperade.py"
        spec = spec_from_file_location("hyperade_test_cli", script)
        entry = module_from_spec(spec)
        spec.loader.exec_module(entry)
        for action in ("status", "enable"):
            options = [action, "--data-dir", str(self.data)]
            with (patch.object(sys, "argv", [str(script), "crypto", *options]),
                  patch.object(sys, "dont_write_bytecode", True), patch.object(entry, "add_package_paths"),
                  patch.object(crypto, "main", return_value=0) as command):
                self.assertEqual(entry.main(), 0)
                command.assert_called_once_with(options)
        self.run.assert_not_called()

    def test_private_venv_is_probed_in_isolation_and_rechecked(self):
        self.private_venv()
        with patch.dict(os.environ, {ENV_TOKEN: "fixture"}):
            self.assertEqual(crypto.resolve_hub_python(self.data), (str(self.exe), ENABLED))
        command = self.run.call_args.args[0]
        self.assertEqual(command[:4], [str(self.exe), "-I", "-B", "-c"])
        self.assertIn("cryptography", command[4])
        self.assertNotIn(ENV_TOKEN, self.run.call_args.kwargs["env"])
        self.assertFalse(self.run.call_args.kwargs["shell"])
        for failure in (OSError(), subprocess.CalledProcessError(1, []), subprocess.TimeoutExpired([], 8)):
            self.run.side_effect = failure
            self.fallback()
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=b"not a capability\n")
        self.fallback()

    def test_incomplete_or_system_site_venv_is_not_executed(self):
        self.private_venv()
        cfg = self.venv / "pyvenv.cfg"
        for raw in ("", "include-system-site-packages = true", "include-system-site-packages = false\n"
                    "include-system-site-packages = true"):
            cfg.write_text(raw, encoding="utf-8")
            self.fallback()
        cfg.unlink()
        self.fallback()
        self.run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX mode and ownership")
    def test_bad_modes_and_owner_never_reach_the_probe(self):
        self.private_venv()
        for path in (self.venv, self.exe.parent, self.exe):
            with self.subTest(path=path.name):
                path.chmod(0o777)
                self.fallback()
                path.chmod(0o700)
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self.fallback()
        self.run.assert_not_called()

    def test_linked_venv_or_executable_is_not_followed(self):
        self.private_venv()
        target = self.data / "other"
        self.venv.rename(target)
        try:
            self.venv.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Symlinks are unavailable")
        self.fallback()
        self.venv.unlink()
        target.rename(self.venv)
        self.exe.unlink()
        self.exe.symlink_to(self.executable(self.root / PYTHON))
        self.fallback()
        self.run.assert_not_called()

    def test_reparse_parent_is_rejected_even_when_it_looks_like_a_directory(self):
        self.private_venv()
        original = Path.lstat

        def reparse(path):
            if path == self.exe.parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700,
                                       st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)

        with patch.object(Path, "lstat", reparse):
            self.fallback()
        self.run.assert_not_called()

    def test_explicit_python_is_one_argument_and_preserves_private_setup(self):
        fs.ensure_state_dir(self.data)
        legacy = b'{"ext_dirs":[],"host_node":{"enabled":false,"port":19091}}'
        fs.write_private(self.legacy, legacy)
        path = self.executable(self.root / "with spaces & %1" / PYTHON)
        with redirect_stdout(StringIO()) as output:
            args = ["enable", "--data-dir", str(self.data), "--python", str(path)]
            self.assertEqual(crypto.main(args), 0)
        self.assertEqual(json.loads(output.getvalue()), {"crypto_available": True, "source": "crypto_python"})
        saved = fs.read_private(self.setup, max_bytes=4096)
        self.assertEqual(json.loads(saved), dict(validate_setup(json.loads(legacy)), crypto_python=str(path)))
        self.assertEqual(self.legacy.read_bytes(), legacy)
        self.assertEqual(self.run.call_args.args[0][:4], [str(path), "-I", "-B", "-c"])
        self.assertFalse(self.run.call_args.kwargs["shell"])
        self.assertEqual(crypto.resolve_hub_python(self.data), (str(path), ENABLED))
        self.assertFalse(self.venv.exists())
        self.run.side_effect = subprocess.CalledProcessError(1, ["private-input"])
        with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit):
            crypto.main(args)
        self.assertNotIn("private-input", stderr.getvalue())
        self.assertEqual(fs.read_private(self.setup, max_bytes=4096), saved)
        self.fallback()

    def test_explicit_interpreter_survives_an_ordinary_setup_save(self):
        path = self.executable(self.root / "runtime with spaces" / PYTHON)
        crypto.enable_crypto_env(self.data, python_path=path)
        self.assertFalse(self.legacy.exists())
        settings = SetupStore(self.data).load()
        self.assertEqual(settings.pop("crypto_python"), str(path))
        settings["host_node"]["port"] = 19092
        saved = SetupStore(self.data).save(settings)
        self.assertEqual(saved, dict(settings, crypto_python=str(path)))
        self.assertEqual(SetupStore(self.data).load(), saved)
        self.assertEqual(crypto.resolve_hub_python(self.data), (str(path), ENABLED))

    def test_legacy_interpreter_is_read_only_and_private_settings_take_precedence(self):
        fs.ensure_state_dir(self.data)
        path = self.executable(self.root / PYTHON)
        legacy = json.dumps({"crypto_python": str(path)}).encode()
        fs.write_private(self.legacy, legacy)
        self.assertEqual(crypto.resolve_hub_python(self.data), (str(path), ENABLED))
        self.assertFalse(self.setup.exists())
        self.private_venv()
        crypto.enable_crypto_env(self.data)
        self.assertNotIn("crypto_python", SetupStore(self.data).load())
        self.assertEqual(self.legacy.read_bytes(), legacy)
        self.assertEqual(crypto.resolve_hub_python(self.data), (str(self.exe), ENABLED))

    def test_crypto_python_is_optional_bounded_and_printable(self):
        self.assertNotIn("crypto_python", validate_setup({}))
        for value in (None, 0, False, [], "", "  ", "a\nb", "x\x00", "a" * 4097):
            with self.subTest(value=repr(value)[:20]), self.assertRaises(ValueError):
                validate_setup({"crypto_python": value})
        self.assertEqual(validate_setup({"crypto_python": "x" * 4096})["crypto_python"], "x" * 4096)

    def test_setup_rejects_untrusted_paths_and_never_overwrites_bad_json(self):
        fs.ensure_state_dir(self.data)
        for name in ("python", "-c", "python;cmd", str(self.root / "python.cmd"),
                     str(self.root / ".." / PYTHON), str(self.root / "bad\npath" / PYTHON)):
            with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                crypto.enable_crypto_env(self.data, python_path=name)
            self.assertFalse(self.setup.exists())
        legacy = json.dumps({"crypto_python": str(self.executable(self.root / PYTHON))}).encode()
        fs.write_private(self.legacy, legacy)
        fs.ensure_state_dir(self.setup.parent)
        for raw in (b"[]", b'{"crypto_python":1}', b'{"crypto_python":"python"}',
                    b'{"crypto_python":"x","crypto_python":"y"}'):
            fs.write_private(self.setup, raw)
            self.fallback()
        with self.assertRaises(ValueError):
            crypto.enable_crypto_env(self.data, python_path=str(self.executable(self.root / PYTHON)))
        self.assertEqual(fs.read_private(self.setup, max_bytes=4096), raw)
        self.assertEqual(self.legacy.read_bytes(), legacy)
        self.run.assert_not_called()

    def test_enable_retries_an_empty_venv_but_never_rebuilds_a_populated_tree(self):
        self.run.side_effect = subprocess.CalledProcessError(1, [])
        for attempt in range(2):
            with self.assertRaises(subprocess.CalledProcessError):
                crypto.enable_crypto_env(self.data)
            self.assertEqual(self.run.call_count, attempt + 1)
            self.assertEqual(self.run.call_args.args[0][-3:], ["venv", "--copies", str(self.venv)])
            self.assertFalse(any(self.venv.iterdir()))
        marker = self.venv / "unrelated"
        marker.write_bytes(b"preserve")
        self.run.reset_mock()
        with self.assertRaises((OSError, ValueError)):
            crypto.enable_crypto_env(self.data)
        self.run.assert_not_called()
        self.assertEqual(marker.read_bytes(), b"preserve")

    def test_enable_creates_private_copies_and_installs_only_pinned_wheels(self):
        def simulate(command, **kwargs):
            self.assertFalse(kwargs["shell"])
            if os.name == "posix":
                self.assertEqual(kwargs["umask"], 0o077)
            else:
                self.assertNotIn("umask", kwargs)
            if "venv" in command:
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(self.venv.stat().st_mode), 0o700)
                self.private_venv()
            return OK

        self.run.side_effect = simulate
        status = crypto.enable_crypto_env(self.data)
        self.assertEqual(status, {"crypto_available": True, "source": "crypto-venv"})
        create, install, probe = [c.args[0] for c in self.run.call_args_list]
        self.assertEqual(create, [sys.executable, *DEFAULT, "-m", "venv", "--copies", str(self.venv)])
        self.assertEqual(install[:5], [str(self.exe), *ENABLED, "-m", "pip"])
        self.assertIn("--only-binary=:all:", install)
        self.assertEqual(install[-1], "cryptography>=42,<45")
        self.assertEqual(probe[:4], [str(self.exe), *ENABLED, "-c"])
        self.assertEqual(crypto.resolve_hub_python(self.data), (str(self.exe), ENABLED))

    def test_hub_and_up_dispatch_preserve_args_and_return_child_exit(self):
        script = self.root / "hyperade.py"
        args = ["--data-dir", str(self.data), "--parent-stdin", "--isolated-token", "--listen", "127.0.0.1:0"]
        with (patch.object(crypto, "relaunch_hub", return_value=7) as launch,
              patch.object(launcher, "run_up") as start, patch.object(hub_cli, "_run") as run):
            self.assertEqual(launcher.main(args, launcher=script), 7)
            launch.assert_called_once_with(self.data, script, ["up", *args])
            with patch.object(sys, "argv", ["hub", "--demo", *args]):
                self.assertEqual(hub_cli.main(launcher=script), 7)
            launch.assert_called_with(self.data, script, ["hub", "--demo", *args])
            run.assert_not_called()
            start.assert_not_called()

    def test_relaunch_only_once_with_verified_flags(self):
        script = self.root / "script with spaces.py"
        args = ["up", "--app", "--data-dir", str(self.data)]
        flags = SimpleNamespace(isolated=1, dont_write_bytecode=1, no_site=1)
        with (patch.object(crypto, "resolve_hub_python", return_value=(sys.executable, DEFAULT)) as resolve,
              patch.object(sys, "flags", flags), patch.object(os, "execv") as execute):
            self.assertIsNone(crypto.relaunch_hub(self.data, script, args))
            execute.assert_not_called()
            self.run.assert_not_called()
            resolve.return_value = (str(self.exe), ENABLED)
            crypto.relaunch_hub(self.data, script, args)
            call = self.run if os.name == "nt" else execute
            command = [str(self.exe), *ENABLED, "-X", "utf8", str(script), *args]
            self.assertEqual(call.call_args.args[-1], command)
            flags.no_site = 0
            with patch.object(sys, "executable", str(self.exe)):
                self.assertIsNone(crypto.relaunch_hub(self.data, script, args))
            call.assert_called_once()

    def test_default_policy_keeps_site_enabled_same_interpreter_in_process(self):
        script = self.root / "hyperade.py"
        args = ["hub", "--data-dir", str(self.data)]
        flags = SimpleNamespace(isolated=0, dont_write_bytecode=1, no_site=0)
        with (patch.object(crypto, "resolve_hub_python", return_value=(sys.executable, DEFAULT)),
              patch.object(sys, "flags", flags), patch.object(os, "execv") as execute):
            self.assertIsNone(crypto.relaunch_hub(self.data, script, args))
            execute.assert_not_called()
            self.run.assert_not_called()
