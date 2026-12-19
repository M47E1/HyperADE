import os
import stat
import sys
import tempfile
import unittest
from contextlib import contextmanager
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
    @unittest.skipUnless(os.name == "nt", "Windows protected DACL")
    def test_new_parents_are_private_and_existing_parents_untouched(self):
        from hyperade_loopback_auth import _windows

        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp).resolve() / "existing"
            parent.mkdir()
            leaf = parent / "nodes" / "node"
            with patch.object(_windows, "_mkdir_private", wraps=_windows._mkdir_private) as mkdir:
                fs.ensure_state_dir(leaf)
                fs.ensure_state_dir(leaf)
            self.assertEqual([call.args[0] for call in mkdir.call_args_list], [leaf.parent, leaf])
            for directory in (leaf.parent, leaf):
                with fs.private_directory(directory):  # Checks owner and exact protected DACL.
                    pass

    @unittest.skipUnless(os.name == "nt", "Windows CRT handle ownership")
    def test_fdopen_failure_closes_noninheritable_lock_fd(self):
        from hyperade_loopback_auth import _windows

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp).resolve() / ".hub.lock"
            crt = _windows.msvcrt
            with (patch.object(crt, "open_osfhandle", wraps=crt.open_osfhandle) as convert,
                  patch.object(os, "fdopen", side_effect=OSError("fdopen failed")) as wrap,
                  patch.object(os, "close", wraps=os.close) as close,
                  self.assertRaisesRegex(OSError, "fdopen failed")):
                fs.instance_lock(path)
            self.assertTrue(convert.call_args.args[1] & os.O_NOINHERIT)
            close.assert_called_once_with(wrap.call_args.args[0])
            with fs.instance_lock(path):
                pass

    def test_directory_flock_survives_marker_inode_change(self):
        # Model independent opens of one directory and different marker inodes on any host.
        locked = set()
        markers = iter((10, 11))
        parents = iter((1, 2, 3))

        @contextmanager
        def parent(*args, **kwargs):
            fd = next(parents)
            try:
                yield fd
            finally:
                locked.discard(fd)

        def flock(fd, flags):
            self.assertEqual(flags, 6)
            if fd < 10 and any(other < 10 for other in locked):
                raise BlockingIOError()
            locked.add(fd)

        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_uid=7, st_dev=1, st_ino=2)
        posix = SimpleNamespace(name="posix", O_RDWR=2, O_CREAT=64, O_NOFOLLOW=16, O_NONBLOCK=4,
                                open=Mock(side_effect=markers), fstat=Mock(return_value=info),
                                lstat=Mock(return_value=info), path=os.path, close=locked.remove, geteuid=lambda: 7)
        api = SimpleNamespace(flock=flock, LOCK_EX=2, LOCK_NB=4)
        with (patch.object(fs, "os", posix), patch.object(fs, "Path", PurePosixPath),
              patch.object(fs, "_posix_parent", parent), patch.dict(sys.modules, fcntl=api)):
            with fs.instance_lock("/state/.hub.lock"):
                with self.assertRaises(fs.InstanceBusy):
                    fs.instance_lock("/state/.hub.lock")
                self.assertEqual(locked, {1, 10})
            with fs.instance_lock("/state/.hub.lock"):
                self.assertEqual(locked, {3, 11})
            self.assertFalse(locked)

    @unittest.skipUnless(os.name == "posix", "native directory flock")
    def test_removing_or_replacing_held_marker_cannot_bypass_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            path = fs.ensure_state_dir(Path(temp).resolve() / "hub") / ".hub.lock"
            with fs.instance_lock(path):
                path.unlink()
                with self.assertRaises(fs.InstanceBusy):
                    fs.instance_lock(path)
                path.touch(mode=0o600)
                with self.assertRaises(fs.InstanceBusy):
                    fs.instance_lock(path)
            with fs.instance_lock(path):
                pass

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
