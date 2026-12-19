import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_adapter_base import discovery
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
    def test_windows_link_and_reparse_checks_without_creating_links(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            exe = root / "tool.exe"
            exe.touch()
            exe.chmod(0o700)
            stat_path = Path.lstat

            def pretend_link(path):
                if path != linked:
                    return stat_path(path)
                if kind == "symlink":
                    return SimpleNamespace(st_mode=stat.S_IFLNK | 0o755)
                return SimpleNamespace(st_mode=stat_path(path).st_mode, st_file_attributes=0x400)

            self.assertEqual(find_cli("tool", exe), str(exe))
            for linked in (root, exe):
                for kind in ("symlink", "reparse"):
                    with self.subTest(linked=linked, kind=kind), patch.object(Path, "lstat", pretend_link):
                        self.assertIsNone(plain_executable(exe, allow_links=True))
                        self.assertIsNone(find_cli("tool", exe))
                        self.assertIsNone(launch_executable(str(exe), str(exe)))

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
            self.assertIsNone(launch_executable(str(link), str(link)))
            with patch.dict(os.environ, PATH=str(root / "empty")):
                self.assertIsNone(find_cli("tool", fallback_paths=[link]))

    @unittest.skipIf(os.name == "nt", "POSIX executable permissions and links")
    def test_posix_links_validate_the_final_target(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            exe = root / "tool"
            exe.touch()
            exe.chmod(0o700)
            first = root / "first"
            first.symlink_to(exe.name)
            link = root / "link"
            link.symlink_to(first.name)
            self.assertEqual(plain_executable(link, allow_links=True), str(link))
            self.assertEqual(find_cli("tool", link), str(exe))
            self.assertEqual(launch_executable(str(exe), str(exe)), str(exe))
            self.assertIsNone(launch_executable(str(link), str(link)))
            with patch.dict(os.environ, PATH=str(root / "empty")):
                self.assertEqual(find_cli("tool", fallback_paths=[link]), str(link))
            with patch.dict(os.environ, PATH=str(root)):
                self.assertEqual(find_cli(link.name), str(link))
            root.chmod(0o777)
            self.assertIsNone(plain_executable(link, allow_links=True))
            self.assertIsNone(find_cli("tool", link))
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


class PosixLinkTests(unittest.TestCase):
    link = "/opt/homebrew/bin/codex"
    target = "/opt/homebrew/Cellar/codex/1/bin/codex"

    def check_link(self, *, accepted, link=link, target=target, links=None, modes=None, executable=True, missing=False):
        # Keep path syntax and filesystem calls local to discovery, even on Windows.
        if links is None:
            links = {link: target}
        entries = {name: stat.S_IFLNK | 0o777 for name in links}
        entries[target] = stat.S_IFREG | 0o755
        entries.update(modes or {})
        for name in tuple(entries):
            for parent in PurePosixPath(name).parents:
                entries.setdefault(str(parent), stat.S_IFDIR | 0o755)

        class PosixPath(PurePosixPath):
            def lstat(self):
                mode = entries.get(str(self))
                if mode is None:
                    raise FileNotFoundError
                if isinstance(mode, OSError):
                    raise mode
                return SimpleNamespace(st_mode=mode)

        def readlink(path):
            destination = links[str(path)]
            if isinstance(destination, OSError):
                raise destination
            return destination

        def access(path, mode):
            self.assertEqual((str(path), mode), (target, os.X_OK))
            return executable

        posix = SimpleNamespace(name="posix", fsdecode=os.fsdecode, readlink=readlink,
                                access=access, X_OK=os.X_OK)
        with patch.object(discovery, "Path", PosixPath), patch.object(discovery, "os", posix):
            self.assertIsNone(plain_executable(link))
            rejected = set()
            expected = target if accepted else None
            self.assertEqual(find_cli("tool", link, rejected=rejected), expected)
            self.assertEqual(rejected, set() if accepted or missing else {"unsafe_permissions"})
            self.assertIsNone(launch_executable(link, link))
            if accepted:
                self.assertEqual(launch_executable(target, target), target)
                self.assertIsNone(launch_executable(target, link))

    def test_explicit_homebrew_and_local_links_return_regular_target(self):
        self.check_link(accepted=True)
        self.check_link(accepted=True, link="/usr/local/bin/claude", target="/usr/local/lib/claude/cli")

    def test_broken_and_looping_links_are_not_permission_rejections(self):
        for links in ({self.link: "missing"}, {self.link: "codex"}, {self.link: "/other", "/other": self.link}):
            with self.subTest(links=links):
                self.check_link(accepted=False, links=links, missing=True)

    def test_hop_limit_includes_all_file_links(self):
        links = {f"/bin/tool{i}": f"tool{i + 1}" for i in range(39)}
        links["/bin/tool39"] = self.target
        self.check_link(accepted=True, link="/bin/tool0", links=links)
        links[self.link] = "/bin/tool0"
        self.check_link(accepted=False, links=links, missing=True)

    def test_permission_denied_is_distinct_from_broken_links(self):
        for path in ("/opt/homebrew/bin", self.link, "/opt/homebrew/Cellar", self.target):
            with self.subTest(path=path):
                self.check_link(accepted=False, modes={path: PermissionError()})
        self.check_link(accepted=False, links={self.link: PermissionError()})

    def test_cross_directory_file_links_check_each_hop(self):
        links = {self.link: "/usr/local/bin/wrapper", "/usr/local/bin/wrapper": "../../.." + self.target}
        self.check_link(accepted=True, links=links)
        self.check_link(accepted=False, links=links, modes={"/usr/local/bin": stat.S_IFDIR | 0o777})

    def test_directory_link_cannot_hide_an_unsafe_parent(self):
        links = {"/opt/shared/bin": "/usr/local/bin", "/usr/local/bin/tool": self.target}
        self.check_link(accepted=True, link="/opt/shared/bin/tool", links=links)
        self.check_link(accepted=False, link="/opt/shared/bin/tool", links=links,
                        modes={"/opt/shared": stat.S_IFDIR | 0o777})

    def test_dot_dot_does_not_skip_a_traversed_directory(self):
        links = {self.link: "/opt/cache/../homebrew/Cellar/codex/1/bin/codex"}
        self.check_link(accepted=True, links=links, modes={"/opt/cache": stat.S_IFDIR | 0o755})
        self.check_link(accepted=False, links=links, modes={"/opt/cache": stat.S_IFDIR | 0o777})

    def test_virtual_roots_are_forbidden_even_when_a_later_hop_leaves_them(self):
        for root in ("/proc", "/sys", "/dev"):
            with self.subTest(root=root):
                intermediate = root + "/bin/wrapper"
                self.check_link(accepted=False, links={self.link: intermediate, intermediate: self.target})
                self.check_link(accepted=False, links={self.link: root + "/.." + self.target})

    def test_target_must_be_a_regular_executable(self):
        self.check_link(accepted=False, modes={self.target: stat.S_IFDIR | 0o755})
        self.check_link(accepted=False, modes={self.target: stat.S_IFREG | 0o644}, executable=False)
        self.check_link(accepted=False, executable=False)

    def test_target_and_ancestors_must_be_safe(self):
        for path, mode in ((self.target, stat.S_IFREG | 0o777),
                           (self.target, stat.S_IFREG | 0o1777),
                           ("/opt/homebrew/Cellar", stat.S_IFDIR | 0o777)):
            with self.subTest(path=path, mode=oct(mode)):
                self.check_link(accepted=False, modes={path: mode})
        self.check_link(accepted=True, modes={"/opt/homebrew/Cellar": stat.S_IFDIR | 0o1777})

    def test_resolved_link_parent_and_ancestors_require_sticky_bit_if_world_writable(self):
        links = {"/tmp": "/private/tmp", "/private/tmp/bin/tool": self.target}
        for directory in ("/private/tmp/bin", "/private/tmp"):
            for mode in (0o777, 0o1777):
                with self.subTest(directory=directory, mode=oct(mode)):
                    self.check_link(accepted=mode == 0o1777, link="/tmp/bin/tool", links=links,
                                    modes={directory: stat.S_IFDIR | mode})

    def test_rejects_virtual_roots_and_invalid_resolved_paths(self):
        for target in ("/proc/self/exe", "/sys/bin/tool", "/dev/fd/1", "/opt/bad;name"):
            with self.subTest(target=target):
                self.check_link(accepted=False, target=target)
        self.check_link(accepted=True, target="/devices/bin/tool")
