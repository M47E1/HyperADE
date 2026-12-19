import errno
import os
import stat
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_loopback_auth import create, current, fs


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
    def test_posix_dir_verification_checks_pinned_fd_fresh_walk_and_current_name(self):
        original = SimpleNamespace(st_dev=3, st_ino=5)
        changed = SimpleNamespace(st_dev=3, st_ino=7)
        lock = fs._InstanceLock(PurePosixPath("/state/.hub.lock"))
        lock.parent, lock.identity = 42, (3, 5)

        @contextmanager
        def walk(*args, **kwargs):
            yield 43

        for wrong in (None, 42, 43, "name"):
            def info(key):
                return changed if key == wrong else original

            posix = SimpleNamespace(name="posix", path=os.path, fstat=info, lstat=lambda _: info("name"))
            with self.subTest(wrong=wrong), patch.object(fs, "os", posix), patch.object(fs, "_posix_parent", walk):
                if wrong is None:
                    lock.verify_dir(lock.path.parent)
                else:
                    with self.assertRaisesRegex(PermissionError, "directory changed"):
                        lock.verify_dir(lock.path.parent)
        lock.close()
        with self.assertRaises(PermissionError):
            lock.verify_dir(lock.path.parent)

    def test_posix_anchor_requires_a_traversable_alias_of_the_locked_directory(self):
        lock = fs._InstanceLock(PurePosixPath("/state/.hub.lock"))
        lock.parent, lock.identity = 42, (3, 5)
        wrong = SimpleNamespace(st_dev=3, st_ino=6)
        right = SimpleNamespace(st_dev=3, st_ino=5)
        posix = SimpleNamespace(name="posix", stat=Mock(side_effect=[wrong, right, wrong, NotADirectoryError()]))
        with patch.object(fs, "os", posix), patch.object(fs, "Path", PurePosixPath):
            self.assertEqual(lock.anchored_dir(), PurePosixPath("/dev/fd/42"))
            with self.assertRaisesRegex(PermissionError, "fd anchor"):
                lock.anchored_dir()

    @unittest.skipUnless(os.name == "nt", "Windows handle sharing")
    def test_instance_directory_and_marker_deny_share_delete(self):
        from hyperade_loopback_auth import _windows

        with tempfile.TemporaryDirectory() as temp:
            data = fs.ensure_state_dir(Path(temp).resolve() / "hub")
            marker = data / ".hub.lock"
            with (patch.object(_windows, "_open", wraps=_windows._open) as opened,
                  fs.instance_lock(marker) as lock):
                self.assertEqual(lock.anchored_dir(), data)
                for entry in (data, marker):
                    shares = [c.args[2] for c in opened.call_args_list if c.args[0] == entry]
                    self.assertTrue(shares)
                    self.assertFalse(any(share & 4 for share in shares))  # FILE_SHARE_DELETE
                    with self.assertRaises(OSError):
                        entry.rename(entry.with_name("moved"))
                lock.verify_dir(data)

    def test_unsupported_directory_flock_never_falls_back_to_marker(self):
        released = []

        @contextmanager
        def parent(*args, **kwargs):
            try:
                yield 42
            finally:
                released.append(42)

        posix = SimpleNamespace(name="posix", open=Mock(), fstat=lambda _: SimpleNamespace(st_dev=3, st_ino=5))
        for code in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
            api = SimpleNamespace(flock=Mock(side_effect=OSError(code, "unsupported")), LOCK_EX=2, LOCK_NB=4)
            with (self.subTest(error=code), patch.dict(sys.modules, fcntl=api),
                  patch.object(fs, "_posix_parent", parent), patch.object(fs, "Path", PurePosixPath),
                  patch.object(fs, "os", posix), self.assertRaisesRegex(PermissionError, "directory flock")):
                fs.instance_lock("/state/.hub.lock")
            api.flock.assert_called_once_with(42, 6)
            posix.open.assert_not_called()
            self.assertEqual(released, [42])
            released.clear()

    def test_shared_credential_entrypoints_refuse_protected_parents(self):
        with tempfile.TemporaryDirectory() as temp:
            for agent in ("CODEX", "claude"):
                protected = Path(temp).resolve() / ("." + agent)
                with patch.dict(os.environ, LOCALAPPDATA=str(protected), XDG_STATE_HOME=str(protected)):
                    for operation in (create, current):
                        with self.assertRaisesRegex(PermissionError, "Protected startup"):
                            operation()
                    with self.assertRaisesRegex(PermissionError, "Protected startup"):
                        fs.ensure_state_dir(fs.default_token_path().parent)
                self.assertFalse(protected.exists())

    @unittest.skipUnless(os.name == "nt", "Windows normalized handle names")
    def test_short_agent_alias_denied_before_mkdir_lock_and_credential_io(self):
        from hyperade_loopback_auth import _windows

        with tempfile.TemporaryDirectory() as temp:
            alias = Path(temp).resolve() / "AGENT~1"
            alias.mkdir()
            original = _windows._long_child

            def expand(handle, child):
                actual = original(handle, child)
                return actual.with_name("." + "codex") if child == alias else actual

            with (patch.object(_windows, "_long_child", side_effect=expand),
                  patch.object(_windows, "_mkdir_private") as mkdir,
                  patch.object(_windows, "_open", wraps=_windows._open) as opened,
                  patch.dict(os.environ, LOCALAPPDATA=str(alias))):
                for operation, args in ((fs.ensure_state_dir, (alias / "new",)),
                                        (fs.instance_lock, (alias / ".hub.lock",)),
                                        (create, ()), (current, ()), (create, (alias / "explicit",))):
                    with self.subTest(operation=operation), self.assertRaisesRegex(PermissionError, "Protected"):
                        operation(*args)
                mkdir.assert_not_called()
                self.assertFalse(any(alias in call.args[0].parents for call in opened.call_args_list))
                self.assertEqual(list(alias.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows short directory names")
    def test_native_short_name_enforces_long_component_policy_and_allows_safe_alias(self):
        import ctypes as c

        with tempfile.TemporaryDirectory() as temp:
            long = Path(temp).resolve() / "HyperADE long alias fixture"
            long.mkdir()
            buf = c.create_unicode_buffer(32768)
            size = c.windll.kernel32.GetShortPathNameW(str(long), buf, len(buf))
            if not 0 < size < len(buf) or Path(buf.value).name == long.name:
                self.skipTest("8.3 name creation disabled on this volume")
            short = Path(buf.value)
            with patch.object(fs, "_PROTECTED", fs._PROTECTED | {long.name.casefold()}):
                with self.assertRaisesRegex(PermissionError, "Protected startup"):
                    fs.ensure_state_dir(short / "child")
                with self.assertRaisesRegex(PermissionError, "Protected startup"):
                    fs.instance_lock(short / ".hub.lock")
                self.assertEqual(list(long.iterdir()), [])
            with fs.instance_lock(short / ".hub.lock") as lock:
                lock.verify_dir(short)
            path = short / "private"
            fs.write_private(path, b"test")
            self.assertEqual(fs.read_private(path, max_bytes=8), b"test")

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
