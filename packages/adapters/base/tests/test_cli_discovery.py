import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_adapter_base.discovery import cli_fallbacks, find_cli, plain_executable


class DiscoveryTests(unittest.TestCase):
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
