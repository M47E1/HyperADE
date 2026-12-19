import os
import stat
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_loopback_auth import fs


class ReservedNames(unittest.TestCase):
    def test_windows_without_path_method(self):
        check = Mock(return_value=True)
        win = SimpleNamespace(name="nt", path=SimpleNamespace(isreserved=check))
        with (patch.object(fs, "os", win), patch.object(fs, "Path", PureWindowsPath),
              patch.object(PureWindowsPath, "is_reserved", property(), create=True)):
            with self.assertRaises(ValueError):
                fs._path("C:/blocked")
            check.assert_called_once_with("blocked")
            del win.path.isreserved
            for name in ("CON", "prn.log", "Aux .txt", "nul", "COM1", "com9.txt", "LPT1", "lpt9",
                         "conin$", "conout$.txt", "lpt²", "com³", "file.", "file ", "alternate:stream"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    fs._path(f"C:/{name}/token")
            self.assertEqual(fs._path("C:/COM10/context").name, "context")

    def test_posix_never_consults_windows_rules(self):
        posix = SimpleNamespace(name="posix", path=SimpleNamespace(isreserved=Mock(side_effect=AssertionError)))
        with (patch.object(fs, "os", posix), patch.object(fs, "Path", PurePosixPath),
              patch.object(PurePosixPath, "is_reserved", property(), create=True)):
            self.assertEqual(fs._path("/state/CON").name, "CON")


class StateDirectory(unittest.TestCase):
    def test_instance_lock_excludes_a_second_opener_and_can_be_reacquired(self):
        with tempfile.TemporaryDirectory() as temp:
            path = fs.ensure_state_dir(Path(temp).resolve() / "hub") / ".hub.lock"
            with fs.instance_lock(path):
                with self.assertRaises(fs.InstanceBusy):
                    fs.instance_lock(path)
            with fs.instance_lock(path):
                self.assertTrue(path.is_file())

    @unittest.skipUnless(os.name == "posix", "POSIX permissions and owner")
    def test_shared_parent_created_privately_without_chmod_of_existing_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "xdg"
            root.mkdir()
            root.chmod(0o755)
            with patch.dict(os.environ, XDG_STATE_HOME=str(root)):
                state = root / "hyperade"
                leaf = fs.ensure_state_dir(state / "nodes" / "test")
                for directory in (state, leaf.parent, leaf):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o755)
                state.chmod(0o755)
                with self.assertRaises(PermissionError):
                    fs.ensure_state_dir(state / "hub-data")
                self.assertFalse((state / "hub-data").exists())
                self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o755)

    @unittest.skipUnless(os.name == "posix", "POSIX no-follow and private files")
    def test_links_wrong_owners_and_nonprivate_lock_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaises(PermissionError):
                fs.ensure_state_dir(alias / "child")
            self.assertFalse((root / "child").exists())
            with patch.object(os, "geteuid", return_value=os.geteuid() + 1), self.assertRaises(PermissionError):
                fs.ensure_state_dir(root)
            lock = root / ".hub.lock"
            lock.touch()
            lock.chmod(0o644)
            with self.assertRaises(PermissionError):
                fs.instance_lock(lock)
            linked = root / "linked"
            linked.symlink_to(lock)
            with self.assertRaises(OSError):
                fs.instance_lock(linked)
