import subprocess
import sys
import unittest
from pathlib import PureWindowsPath
from queue import Queue
from threading import Lock, Thread
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, process
from hyperade_adapter_base.process import attach_process_tree, start_process_group, terminate_process, windows_command


class WindowsCommandTests(unittest.TestCase):
    system = PureWindowsPath(r"C:\Windows\System32")
    launchers = ("tool.cmd", "tool.bat", "tool.ps1")
    nonprinting = "".join(map(chr, range(32))) + "\x7f\xa0\u3000\u200b"

    def assert_invalid(self, argv):
        with self.subTest(argv=argv):
            with self.assertRaises(AdapterError) as error:
                windows_command(argv, self.system)
            self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_request"))

    def test_unicode_batch_paths_and_arguments(self):
        for suffix in (".cmd", ".bat"):
            cli = r"C:\用户\张三\AppData\Roaming\npm\agy" + suffix
            project = r"C:\用户\张三\我的 项目\demo"
            with self.subTest(suffix=suffix):
                command = windows_command([cli, "--cwd", project, "--model=@组织/模型+２"], self.system)
                self.assertEqual(command, f'{self.system}\\cmd.exe /d /v:off /s /c ""{cli}" '
                                          f'--cwd "{project}" --model=@组织/模型+２"')

    def test_parenthesized_install_path_and_model(self):
        cli = r"C:\Program Files (x86)\Claude\claude.cmd"
        command = windows_command([cli, "-p", "--model", "sonnet[1m]"], self.system)
        self.assertEqual(command, f'{self.system}\\cmd.exe /d /v:off /s /c ""{cli}" -p --model sonnet[1m]"')

    def test_unicode_powershell_paths_and_arguments(self):
        cli = r"C:\用户\张三\程序 目录\agy.ps1"
        args = ["--cwd", r"C:\用户\张三\我的 项目\demo", "模型１"]
        self.assertEqual(windows_command([cli, *args], self.system), [
            str(self.system / "WindowsPowerShell/v1.0/powershell.exe"),
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", cli, *args,
        ])

    def test_rejects_shell_characters_controls_and_unsafe_quoting(self):
        for cli in self.launchers:
            for char in self.nonprinting + "%!^&|<>()\"'$`;*?{}~,#":
                self.assert_invalid([cli, "--model", f"a{char}b"])
            for arg in ("", "   "):
                self.assert_invalid([cli, "--cwd", arg])

    def test_spaced_trailing_backslash_is_only_unsafe_for_batch_quoting(self):
        for arg in ("C:\\Program Files\\", "项目 目录\\"):
            for cli in ("tool.cmd", "tool.bat"):
                self.assert_invalid([cli, "--cwd", arg])
            command = windows_command(["tool.ps1", "--cwd", arg], self.system)
            self.assertEqual(command[-3:], ["tool.ps1", "--cwd", arg])

    def test_rejects_malformed_argv(self):
        for argv in (None, 42, {}, {"tool.cmd"}, iter(["tool.cmd"]), "tool.cmd", b"tool.cmd", [], (),
                     [None], [42], [object()], [b"\xff.cmd"], ["tool.cmd", None], ["tool.bat", 1],
                     ["tool.ps1", b"arg"], ["tool.exe", object()]):
            self.assert_invalid(argv)

    def test_rejects_unsafe_launcher_paths(self):
        self.assert_invalid([""])
        self.assert_invalid(["   "])
        for cli in self.launchers:
            for char in self.nonprinting + '"<>|*?:':
                self.assert_invalid([f"C:\\dir{char}name\\{cli}"])
                self.assert_invalid([f"name{char}{cli}"])
            for prefix in ("1:", "ab:", "D::", "C:\\apps\\name:"):
                self.assert_invalid([prefix + cli])

    def test_rejects_trailing_spaces_and_dots_in_any_script_path_component(self):
        for cli in self.launchers:
            for tail in (" ", ".", " .", ".  "):
                self.assert_invalid([cli.upper() + tail])
                self.assert_invalid([f"C:\\dir{tail}\\bin\\{cli}"])
                self.assert_invalid([f"dir/bin{tail}/{cli}"])

    def test_batch_only_shell_characters_are_valid_in_powershell_file_paths(self):
        for char in "%!^&":
            folder = PureWindowsPath(r"C:\Program Files (x86)") / f"工具{char}目录"
            for cli in ("tool.cmd", "tool.bat"):
                self.assert_invalid([folder / cli])
            script = folder / "tool.ps1"
            command = windows_command((script, "-p"), self.system)
            self.assertEqual(command[-3:], ["-File", str(script), "-p"])

    def test_native_executable_does_not_use_shell_quoting(self):
        argv = ["tool.exe", "a & b"]
        self.assertIs(windows_command(argv, self.system), argv)


class ProcessTreeTests(unittest.TestCase):
    def test_posix_killpg_permission_error_only_signals_live_child(self):
        for code, expected_calls in ((0, 0), (None, 1)):
            with self.subTest(code=code), patch.object(process, "os") as api, patch.object(process, "signal") as sig:
                api.name = "posix"
                api.killpg.side_effect = PermissionError
                child = subprocess.Popen.__new__(subprocess.Popen)
                child._hyperade_tree, child._hyperade_tree_lock = 123, Lock()
                child.poll = Mock(return_value=code)
                child.terminate, child.kill = Mock(), Mock()
                child.wait = Mock(return_value=0)
                if code is None:
                    child.wait.side_effect = [subprocess.TimeoutExpired("child", 1), -9]
                self.assertTrue(terminate_process(child, 1))
                self.assertEqual([c.args for c in api.killpg.call_args_list], [(123, sig.SIGTERM), (123, sig.SIGKILL)])
                self.assertEqual(child.terminate.call_count, expected_calls)
                self.assertEqual(child.kill.call_count, expected_calls)
                child.wait.assert_called_with(timeout=1)

    def test_stop_reaps_real_child_and_grandchild(self):
        # The grandchild holds stdout open and announces its own startup.
        parent = (
            "import subprocess,sys,time;"
            "subprocess.Popen([sys.executable,'-S','-c',"
            "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print(123,flush=True);time.sleep(15)']);"
            "time.sleep(15)"
        )
        child = start_process_group(subprocess.Popen, [sys.executable, "-S", "-c", parent],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        lines = Queue()

        def read():
            lines.put(child.stdout.readline())
            lines.put(child.stdout.readline())

        reader = Thread(target=read, daemon=True)
        reader.start()
        try:
            self.assertEqual(lines.get(timeout=5).strip(), b"123")
            self.assertIsNone(child.poll())
            self.assertTrue(terminate_process(child, 1))
            self.assertIsNotNone(child.poll())
            self.assertEqual(lines.get(timeout=4), b"")
        finally:
            terminate_process(child, 1)
            reader.join(16)
            child.stdout.close()
            child.stderr.close()

    def test_attach_does_not_read_mock_handle(self):
        attach_process_tree(object())
