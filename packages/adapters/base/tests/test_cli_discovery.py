import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_adapter_base.discovery import (
    cli_fallbacks, find_cli, launch_executable, plain_executable, running_wsl_distros,
)


class DiscoveryTests(unittest.TestCase):
    def test_wsl_running_only_utf16le_and_utf8(self):
        text = "Ubuntu-24.04\r\n\r\n测试 Linux \r\n"
        wide = text.encode("utf-16-le")
        for raw in (wide, b"\xff\xfe" + wide + b"\0\0", text.encode("utf-8-sig"),
                    text.replace("\r", "\0\r").encode()):
            with self.subTest(raw=raw), patch("os.name", "nt"), \
                    patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=raw)) as run:
                self.assertEqual(running_wsl_distros(), ["Ubuntu-24.04", "测试 Linux"])
                run.assert_called_once()
                self.assertEqual(run.call_args.args, (["wsl.exe", "--list", "--quiet", "--running"],))
                self.assertIs(run.call_args.kwargs["shell"], False)
                self.assertEqual(run.call_args.kwargs["timeout"], 3)
                self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_wsl_unavailable_never_retries_or_enters_a_distro(self):
        with patch("os.name", "posix"), patch("subprocess.run") as run:
            self.assertEqual(running_wsl_distros(), [])
            run.assert_not_called()
        for result in (FileNotFoundError(), subprocess.TimeoutExpired("wsl.exe", 3),
                       SimpleNamespace(returncode=1, stdout=b"not installed"),
                       SimpleNamespace(returncode=0, stdout=b"\xff")):
            with self.subTest(result=result), patch("os.name", "nt"), \
                    patch("subprocess.run", side_effect=[result]) as run:
                self.assertEqual(running_wsl_distros(), [])
                run.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows VS Code launcher")
    def test_copilot_skips_vscode_shim_during_path_discovery(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            shim = root / "copilot-shim"
            shim.mkdir()
            (shim / "copilot.exe").touch()
            with patch("os.get_exec_path", return_value=[str(shim), str(root)]):
                self.assertIsNone(find_cli("copilot", windows_suffixes=(".exe",)))
                cli = root / "copilot.exe"
                cli.touch()
                self.assertEqual(find_cli("copilot", windows_suffixes=(".exe",)), str(cli))

    @unittest.skipUnless(os.name == "nt", "Windows short path")
    def test_short_and_long_names_validate_the_same_executable(self):
        from ctypes import create_unicode_buffer, windll

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve() / "Long Executable Fixture"
            root.mkdir()
            exe = root / "tool.exe"
            exe.touch()
            buf = create_unicode_buffer(32768)
            count = windll.kernel32.GetShortPathNameW(str(exe), buf, len(buf))
            if not count or count >= len(buf) or "~" not in buf.value:
                self.skipTest("No 8.3 alias is available on this volume")
            long_path = plain_executable(exe)
            short_path = plain_executable(buf.value)
            self.assertIsNotNone(long_path)
            self.assertIsNotNone(short_path)
            self.assertTrue(os.path.samefile(long_path, short_path))

    @unittest.skipUnless(os.name == "nt", "Windows reparse point policy")
    def test_reparse_ancestor_is_rejected_without_creating_links(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            exe = root / "tool.exe"
            exe.touch()
            exe.chmod(0o700)
            stat_path = Path.lstat

            def pretend_reparse(path):
                info = stat_path(path)
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400) if path == root else info

            self.assertEqual(find_cli("tool", exe), str(exe))
            with patch.object(Path, "lstat", pretend_reparse):
                self.assertIsNone(find_cli("tool", exe))

    def test_well_known_fallback_and_path_priority(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            local, roaming = root / "local", root / "roaming"
            if os.name == "nt":
                older = local / "OpenAI/Codex/bin/a/codex.exe"
                candidate = local / "OpenAI/Codex/bin/b/codex.exe"
                older.parent.mkdir(parents=True)
                older.touch()
                os.utime(older.parent, (1_000_000, 1_000_000))
            else:
                candidate = root / ".local/bin/codex"
            candidate.parent.mkdir(parents=True)
            candidate.touch()
            candidate.chmod(0o700)
            with patch.dict(os.environ, PATH=str(root / "empty"), PATHEXT=".EXE",
                            LOCALAPPDATA=str(local), APPDATA=str(roaming)), patch.object(Path, "home", return_value=root):
                fallback = cli_fallbacks("codex")
                self.assertEqual(find_cli("codex", fallback_paths=fallback), str(candidate))
                trusted = root / candidate.name
                trusted.touch()
                trusted.chmod(0o700)
                with patch.dict(os.environ, PATH=str(root)):
                    self.assertEqual(Path(find_cli("codex", fallback_paths=fallback)), trusted)
                self.assertEqual(find_cli("codex", candidate, fallback_paths=fallback), str(candidate))
                self.assertIsNone(find_cli("codex", candidate.name, fallback_paths=fallback))
                self.assertIsNone(find_cli("codex", candidate.parent / ".." / candidate.name))

    @unittest.skipUnless(os.name == "nt", "Windows reparse point policy")
    def test_link_and_reparse_paths_are_rejected(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            exe = root / "tool.exe"
            exe.touch()
            exe.chmod(0o700)
            link = root / "link.exe"
            try:
                link.symlink_to(exe)
            except OSError:
                self.skipTest("File symlinks not permitted")
            self.assertIsNone(find_cli("tool", link))
            with patch.dict(os.environ, PATH=str(root / "empty")):
                self.assertIsNone(find_cli("tool", fallback_paths=[link]))

    @unittest.skipIf(os.name == "nt", "POSIX executable permissions and links")
    def test_posix_links_validate_the_final_target(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            exe = root / "tool"
            exe.touch()
            exe.chmod(0o700)
            first = root / "first"
            first.symlink_to(exe.name)
            link = root / "link"
            link.symlink_to(first.name)
            self.assertEqual(plain_executable(link, allow_links=True), str(link))
            self.assertIsNone(find_cli("tool", link))
            self.assertIsNone(launch_executable(str(link), str(link)))
            with patch.dict(os.environ, PATH=str(root / "empty")):
                self.assertEqual(find_cli("tool", fallback_paths=[link]), str(link))
            with patch.dict(os.environ, PATH=str(root)):
                self.assertEqual(find_cli(link.name), str(link))
            root.chmod(0o777)
            self.assertIsNone(plain_executable(link, allow_links=True))
            root.chmod(0o1777)
            self.assertEqual(plain_executable(link, allow_links=True), str(link))
            for mode in (0o777, 0o600):
                with self.subTest(mode=oct(mode)):
                    exe.chmod(mode)
                    self.assertIsNone(plain_executable(link, allow_links=True))
            exe.unlink()
            self.assertIsNone(plain_executable(link, allow_links=True))
            exe.mkdir()
            self.assertIsNone(plain_executable(link, allow_links=True))
