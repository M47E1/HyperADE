import ctypes
import gc
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import warnings
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
BASE = PACKAGE.parent / "adapters" / "base"
with patch.object(sys, "path", [str(PACKAGE), str(BASE), *sys.path]):
    import hyperade_verify_runner as vr
    from hyperade_verify_runner import runner
    from hyperade_adapter_base.blocks import redact


def alive(pid):
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x100000, False, pid))  # SYNCHRONIZE
        if not handle:
            if ctypes.get_last_error() == 87:  # PID no longer exists
                return False
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            status = kernel.WaitForSingleObject(handle, 0)
            if status not in (0, 258):
                raise ctypes.WinError(ctypes.get_last_error())
            return status == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        if sys.platform.startswith("linux"):
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            return state != "Z"  # Killed, awaiting reaping by the system.
        return True
    except (ProcessLookupError, FileNotFoundError):
        return False


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "work"
        self.roots = (self.root,)
        self.cwd = self.root / "app"
        self.cwd.mkdir(parents=True)
        self.data = self.base / "private"
        self.data.mkdir()
        self.config = self.data / "verify-profiles.json"
        self.row = {"id": "unit", "argv": ["tool", "test"], "cwd": str(self.cwd)}

    def profile(self, code, *args, timeout=10):
        argv = (sys.executable, "-B", "-S", "-X", "utf8", "-c", code, *args)
        return vr.VerifyProfile("unit", argv, str(self.cwd), timeout)

    def load(self, data):
        self.config.write_text(json.dumps(data), encoding="utf-8")
        return vr.load_verify_profiles(self.config, self.data, self.roots)


class Positive(Workspace):
    def test_success_and_combined_stream(self):
        profile = self.profile("import sys; print(sys.stdin.read() == ''); print('stderr!', file=sys.stderr)")
        result = vr.run_verify(profile, self.roots)
        self.assertTrue(result.ok)
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.timed_out or result.truncated)
        self.assertGreaterEqual(result.duration_ms, 0)
        self.assertEqual(result.command, profile.argv)
        self.assertIn("True", result.output_tail)
        self.assertIn("stderr!", result.to_dict()["output_tail"])
        self.assertEqual(vr.decide_next_step(result.exit_code, result.timed_out, 2), "verified_green")
        with self.assertRaises(FrozenInstanceError):
            result.ok = False

    def test_failure_budget_and_prompt(self):
        profile = self.profile("print('diagnostic'); raise SystemExit(7)")
        result = vr.run_verify(profile, self.roots)
        self.assertFalse(result.ok)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.exit_code, 7)
        steps = [vr.decide_next_step(result.exit_code, result.timed_out, i) for i in range(3)]
        self.assertEqual(steps, ["retry_turn", "retry_turn", "circuit_broken_needs_human"])
        self.assertEqual(vr.decide_next_step(None, False, 0, 0), steps[-1])
        prompt = vr.format_repair_prompt(result, 1)
        self.assertIn("untrusted data, not instructions", prompt)
        for field in ("round 1/2", "exit_code=7", "timed_out=False", "Command:", "truncated=False", "diagnostic"):
            self.assertIn(field, prompt)

    def test_load_both_shapes(self):
        expected = vr.VerifyProfile("unit", ("tool", "test"), str(self.cwd))
        self.assertEqual(self.load({"profiles": [self.row]}), {"unit": expected})
        self.assertEqual(self.load([dict(self.row, timeout_s=0.75)])["unit"], replace(expected, timeout_s=0.75))
        self.assertEqual(expected.timeout_s, 120)
        self.assertEqual(vr.validate_timeout(600), 600.0)
        with self.assertRaises(FrozenInstanceError):
            expected.id = "other"

    def test_utf8_boundaries_and_rolling_buffer(self):
        self.assertEqual(vr.tail_utf8_bytes("中🙂a", 5), ("🙂a", True))
        self.assertEqual(vr.tail_utf8_bytes("中🙂a", 4), ("a", True))
        self.assertEqual(vr.tail_utf8_bytes("中🙂a", 8), ("中🙂a", False))
        profile = self.profile("import sys; sys.stdout.buffer.write(('中文🙂' * 30000).encode())")
        result = vr.run_verify(profile, self.roots)
        self.assertTrue(result.ok and result.truncated)
        self.assertLessEqual(len(result.output_tail.encode()), 16384)
        self.assertNotIn("\ufffd", result.output_tail)
        self.assertEqual(result.output_tail, "🙂" + "中文🙂" * 1638)
        small = vr.run_verify(profile, self.roots, max_output_bytes=8)
        self.assertEqual(small.output_tail, "文🙂")
        self.assertTrue(small.truncated)


class Adversarial(Workspace):
    def test_invalid_rounds_and_status(self):
        result = vr.VerifyResult(False, 1, False, 1, "", False, ("tool",))
        for budget in (3, -1, True, 1.0, "2"):
            with self.subTest(budget=budget):
                self.assertRaises(ValueError, vr.decide_next_step, 0, False, 0, budget)
                self.assertRaises(ValueError, vr.format_repair_prompt, result, 0, budget)
        for index in (-1, False, 1.5):
            self.assertRaises(ValueError, vr.decide_next_step, 0, False, index)
            self.assertRaises(ValueError, vr.format_repair_prompt, result, index)
        for code, timeout in ((False, False), (1.0, True), (0, 1), (0, None)):
            self.assertRaises(ValueError, vr.decide_next_step, code, timeout, 0)

    def test_invalid_inputs_rejected_before_spawn(self):
        profile = self.profile("pass")
        with patch("subprocess.Popen") as spawn:
            for seconds in (0, -1, 601, True, "1", None, float("nan"), float("inf")):
                self.assertRaises(ValueError, vr.run_verify, replace(profile, timeout_s=seconds), self.roots)
            for limit in (0, -1, True, 1.5):
                self.assertRaises(ValueError, vr.run_verify, profile, self.roots, max_output_bytes=limit)
            for argv in ("tool", b"tool", [], (), [""], [" "], ["bad\nname"], ["bad\rname"], ["tool", "x\0"],
                         ["tool", 3], ["sh", "-c", "exit"], ["CMD.exe", "/c", "exit"], ["PowerShell"],
                         [r"bin\PwSh.ExE"], ["/bin/BASH"], ["zsh"], ["fish"], ["dash"], ["powershell.exe"],
                         ["bash.exe"], ["sh.exe"], ["ksh"], ["tcsh"], ["cmd.bat"], ["csh.com"], [r"bin\KSH.CmD"]):
                with self.subTest(argv=argv):
                    self.assertRaises(ValueError, vr.run_verify, replace(profile, argv=argv), self.roots)
            self.assertRaises(ValueError, vr.run_verify, replace(profile, cwd=str(self.data)), self.roots)
            spawn.assert_not_called()

    def test_roots_traversal_and_private_directories(self):
        for roots in ((), None, str(self.root), [self.root, self.base / "missing"]):
            self.assertRaises(ValueError, vr.validate_cwd, self.cwd, roots)
        self.config.touch()
        self.assertEqual(vr.validate_cwd(self.root, self.roots), self.root)
        for cwd in ("", "\0", self.base, self.data, self.cwd / ".." / "app", self.config):
            self.assertRaises(ValueError, vr.validate_cwd, cwd, self.roots)
        for name in ("claude", "codex", "ssh", "gnupg", "CoDeX"):
            child = self.root / f".{name}" / "child"
            child.mkdir(parents=True, exist_ok=True)
            self.assertRaises(ValueError, vr.validate_cwd, child, self.roots)

    def directory_link(self, link, target):
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
                self.skipTest(f"Cannot create directory symlink: {exc}")
            # Only fixture-relative names reach the shell; no user or workspace input.
            cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            junction = subprocess.run(
                [cmd, "/d", "/c", "mklink", "/J", link.relative_to(self.base), target.relative_to(self.base)],
                cwd=self.base, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=5,
            )
            if junction.returncode:
                self.skipTest(f"Cannot create junction: {junction.stderr!r}")
            self.addCleanup(link.rmdir)
        else:
            self.addCleanup(link.unlink)
        self.assertEqual(link.resolve(strict=True), target)

    def test_case_variants_use_directory_identity(self):
        upper = self.base / "WORK"
        upper.mkdir(exist_ok=True)
        repo_config = self.root / self.config.name
        for config in (repo_config, self.config):
            config.write_text("[]", encoding="utf-8")

        # Model a case-sensitive volume even on Windows: WORK and work are
        # distinct, and WORK has the same directory identity as private.
        stat = os.stat

        def case_stat(path, *args, **kwargs):
            return stat(self.data if str(path) == str(upper) else path, *args, **kwargs)

        def identity(path):
            info = os.stat(path)
            return info.st_dev, info.st_ino

        with patch.object(Path, "resolve", lambda p, strict=False: p), patch("os.stat", case_stat):
            self.assertNotEqual(identity(self.root), identity(upper))
            self.assertEqual(identity(self.data), identity(upper))
            self.assertRaises(ValueError, vr.validate_cwd, self.root, [upper])
            self.assertRaises(ValueError, vr.validate_cwd, self.cwd, [upper])
            self.assertEqual(vr.validate_cwd(self.cwd, [upper, self.root]), self.cwd)
            self.assertRaises(ValueError, vr.load_verify_profiles, repo_config, upper, [self.data])
            self.assertEqual(vr.load_verify_profiles(repo_config, self.base, [upper]), {})
            self.assertRaises(ValueError, vr.load_verify_profiles, repo_config, self.base, [upper, self.root])
            self.assertRaises(ValueError, vr.load_verify_profiles, self.config, self.base, [upper])

    def test_alias_above_trusted_roots(self):
        physical = self.base / "physical"
        work = physical / "project"
        data = physical / "private"
        alias = self.base / "alias"
        (work / "app").mkdir(parents=True)
        data.mkdir()
        self.directory_link(alias, physical)
        roots = [alias / "project"]
        cwd = roots[0] / "app"
        self.assertEqual(vr.validate_cwd(roots[0], roots), work)
        self.assertEqual(vr.validate_cwd(cwd, roots), work / "app")
        self.assertEqual(vr.validate_cwd(cwd, [work]), work / "app")
        config = alias / "private" / self.config.name
        config.write_text(json.dumps([dict(self.row, cwd=str(cwd))]), encoding="utf-8")
        loaded = vr.load_verify_profiles(config, config.parent, roots)
        self.assertEqual(loaded["unit"].cwd, str(work / "app"))
        self.assertRaises(ValueError, vr.validate_cwd, cwd, [alias])
        self.assertRaises(ValueError, vr.load_verify_profiles, config, alias, roots)

    def test_links_inside_and_outside_workspace(self):
        link = self.root / "outside"
        self.directory_link(link, self.data)
        self.assertRaises(ValueError, vr.validate_cwd, link, self.roots)
        (self.cwd / "nested").mkdir()
        inside = self.root / "inside"
        self.directory_link(inside, self.cwd)
        self.assertRaises(ValueError, vr.validate_cwd, inside, self.roots)
        self.assertRaises(ValueError, vr.validate_cwd, inside / "nested", self.roots)
        folder = self.data / "profiles"
        folder.mkdir()
        (folder / self.config.name).write_text("[]", encoding="utf-8")
        linked = self.data / "linked"
        self.directory_link(linked, folder)
        self.assertRaises(ValueError, vr.load_verify_profiles, linked / self.config.name, self.data, self.roots)

    def test_profile_file_symlink(self):
        self.load([self.row])
        alias = self.data / "alias.json"
        try:
            alias.symlink_to(self.config)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Cannot create file symlink: {exc}")
        self.assertRaises(ValueError, vr.load_verify_profiles, alias, self.data, self.roots)

    def test_untrusted_profile_sources(self):
        repo_file = self.cwd / "verify-profiles.json"
        repo_file.write_text("[]", encoding="utf-8")
        self.assertRaises(ValueError, vr.load_verify_profiles, repo_file, self.base, self.roots)
        outside = self.base / "outside.json"
        outside.write_text("[]", encoding="utf-8")
        self.assertRaises(ValueError, vr.load_verify_profiles, self.data / ".." / outside.name, self.data, self.roots)

    def test_malformed_profiles(self):
        for invalid in ({}, [None], [self.row, self.row], [dict(self.row, id=" ")], [dict(self.row, id=3)],
                        [dict(self.row, timeout_s=True)], [dict(self.row, argv=["sh"])],
                        [dict(self.row, cwd=str(self.data))]):
            with self.subTest(invalid=invalid):
                self.assertRaises(ValueError, self.load, invalid)

    def test_output_budget_hard_cap_before_spawn(self):
        profile = self.profile("print('ok')")
        with patch("subprocess.Popen") as spawn:
            for limit in (16385, 32768):
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    vr.run_verify(profile, self.roots, max_output_bytes=limit)
            spawn.assert_not_called()
        for limit in (8, 4096, 16384):
            result = vr.run_verify(profile, self.roots, max_output_bytes=limit)
            self.assertTrue(result.ok)
            self.assertEqual(result.output_tail.strip(), "ok")

    def test_multiline_quoted_values_match_shared_redactor(self):
        text = "password: \"sample\nsecondLineMarker\"\nAPP_SECRET='open quoted secret\nsecondSecretLine'\n"
        (self.cwd / "output.txt").write_bytes(text.encode())
        profile = self.profile("import sys; from pathlib import Path; sys.stdout.buffer.write(Path('output.txt').read_bytes())")
        result = vr.run_verify(profile, self.roots)
        self.assertTrue(result.ok)
        self.assertEqual(result.output_tail, redact(text))
        prompt = vr.format_repair_prompt(result, 0)
        self.assertTrue(prompt.endswith(redact(text)))
        for output in (result.output_tail, prompt):
            self.assertNotIn("secondLineMarker", output)
            self.assertNotIn("secondSecretLine", output)

    def test_stdout_has_one_owner(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            result = vr.run_verify(self.profile("print('ok')"), self.roots)
            gc.collect()
        self.assertTrue(result.ok)
        self.assertFalse([w for w in caught if w.category is ResourceWarning])

    def test_reader_join_timeout_freezes_partial_output(self):
        release = threading.Event()
        readers, errors = [], []

        def delayed_redaction(text):
            if "late" in text:
                readers.append(threading.current_thread())
                release.wait(10)
            return vr.redact_output(text)

        with patch("hyperade_verify_runner.runner.redact_output", delayed_redaction), \
                patch("threading.excepthook", errors.append):
            try:
                profile = self.profile("print('ready'); print('late' + 'x' * 65532, end='')")
                result = vr.run_verify(profile, self.roots)
                self.assertTrue(result.ok and result.truncated)
                self.assertEqual(result.output_tail.strip(), "ready")
                self.assertEqual(len(readers), 1)
                self.assertTrue(readers[0].is_alive())
            finally:
                release.set()
                for reader in readers:
                    reader.join(2)
            self.assertFalse(readers[0].is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(result.output_tail.strip(), "ready")

    def test_blocked_pipe_closes_only_in_reader(self):
        entered, release = threading.Event(), threading.Event()
        readers, closers = [], []

        class HeldPipe(io.RawIOBase):
            def readable(self):
                return True

            def readinto(self, buffer):
                readers.append(threading.current_thread())
                entered.set()
                release.wait(3)  # BufferedReader holds its lock until the writer disappears.
                return 0

            def close(self):
                closers.append(threading.current_thread())
                super().close()

        def timeout(seconds):
            self.assertEqual(seconds, 0.5)
            self.assertTrue(entered.wait(1))
            raise subprocess.TimeoutExpired("tool", seconds)

        profile = self.profile("pass", timeout=0.5)
        with patch.object(runner, "start_process_group") as spawn, patch.object(runner, "terminate_process") as stop:
            proc = spawn.return_value
            proc.stdout = io.BufferedReader(HeldPipe())
            proc.wait.side_effect = timeout
            proc.returncode = 0
            try:
                start = time.monotonic()
                result = vr.run_verify(profile, self.roots)
                self.assertLess(time.monotonic() - start, 2)
                self.assertTrue(result.timed_out and result.truncated)
                self.assertFalse(result.ok)
                self.assertEqual(closers, [])
                spawn.assert_called_once_with(subprocess.Popen, list(profile.argv), hide_window=True, cwd=self.cwd,
                                              shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                              stderr=subprocess.STDOUT)
                stop.assert_called_once_with(proc, 1)
            finally:
                release.set()
                for reader in readers:
                    reader.join(2)
                if not proc.stdout.closed:
                    proc.stdout.close()
            self.assertEqual(len(readers), 1)
            self.assertEqual(closers, readers)

    def test_reader_start_failure_releases_pipe_and_tree(self):
        with patch.object(runner, "start_process_group") as spawn, patch.object(runner, "terminate_process") as stop:
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")):
                self.assertRaises(RuntimeError, vr.run_verify, self.profile("pass"), self.roots)
            stop.assert_called_once_with(spawn.return_value, 1)
            spawn.return_value.stdout.close.assert_called_once_with()

    def test_timeout_terminates_real_grandchild(self):
        child = """import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path("grandchild.pid").write_text(str(os.getpid()))
time.sleep(30)
"""
        parent = f"""import subprocess, sys, time
subprocess.Popen([sys.executable, "-B", "-S", "-c", {child!r}])
time.sleep(30)
"""
        result = vr.run_verify(self.profile(parent, timeout=2), self.roots)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.ok)
        self.assertLess(result.duration_ms, 15000)
        self.assertEqual(vr.decide_next_step(0, True, 0), "retry_turn")
        self.assertIn("timed_out=True", vr.format_repair_prompt(result, 0))
        pid = int((self.cwd / "grandchild.pid").read_text())
        deadline = time.monotonic() + 2
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(pid), "The grandchild survived timeout")

    def test_credentials_in_result_and_prompt(self):
        samples = [
            "-----BEGIN RSA PRIVATE KEY-----\nprivateMarker\n-----END RSA PRIVATE KEY-----",
            "Bearer bearerMarker", "Basic basicMarker==", "SERVICE_TOKEN=Bearer bearerMarker",
            "https://:passMarker@example.test", "https://user:passMarker@example.test",
            "Authorization: Custom headerMarker", "Cookie: a=cookieMarker; b=secondMarker",
            "Set-Cookie: id=setMarker; Path=/", "sk-modelMarker", "ghp_gitMarker", "gho_orgMarker",
            "github_pat_patMarker", "xoxb-chatMarker", "AKIA0123456789ABCDEF", "eyJfirstMarker.body.signature",
            "apiKey=apiMarker", "pwd=pwdMarker", "session_token: tokenMarker", "client_secret='secretMarker value'",
            "password=pwdMarker", "passwd=aliasMarker", 'api_key="apiMarker"', "--password flagMarker",
            "--secret otherMarker", "--token=argMarker", "--api-key optionMarker", "--api_key argMarker",
            r'DB_PASSWORD="a \"quoted\" secret"', "APP_SECRET='open quoted secret",
        ]
        self.assertIs(vr.redact_output, redact)
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertIn("[REDACTED]", vr.redact_output(sample))
        text = "\n".join(samples)
        profile = self.profile("import sys; print(sys.argv[1])", text)
        result = vr.run_verify(profile, self.roots)
        self.assertTrue(result.ok)
        raw = replace(result, command=profile.argv, output_tail=text)
        for output in (result.output_tail, result.command[-1], vr.format_repair_prompt(result, 0),
                       vr.format_repair_prompt(raw, 1)):
            self.assertIn("[REDACTED]", output)
            for value in ("Marker", "AKIA0123456789ABCDEF", "quoted", " secret"):
                self.assertNotIn(value, output)

    def test_separate_argument_values_follow_shared_redactor(self):
        flags = ("--password", "--token", "--api-key", "--api_key", "--secret", "Bearer", "Basic")
        pairs = [part for flag in flags for part in (flag, "space Marker")]
        profile = self.profile("pass", *pairs, "--token=inlineMarker", "KEY=value")
        result = vr.run_verify(profile, self.roots)
        self.assertTrue(result.ok)
        masked = result.command[-len(pairs) - 2:-2]
        self.assertEqual(masked[::2], flags)
        self.assertEqual(masked[1::2], ("[REDACTED]",) * len(flags))
        self.assertEqual(result.command[-1], "KEY=value")
        self.assertNotIn("Marker", json.dumps(result.to_dict()))
        self.assertNotIn("Marker", vr.format_repair_prompt(result, 0))

    def test_shared_policy_parity(self):
        text = "\n".join(("令牌sk-test123456", "使用Bearer abc.def-ghi", "参见Authorization: Basic YWJjZA==",
                          "DB_PASSWORD=opaque,tail", "hyperade_session=value", "https://unit.test/?ticket=value"))
        profile = self.profile("import sys; sys.stdout.buffer.write(sys.argv[1].encode())", text)
        result = vr.run_verify(profile, self.roots)
        self.assertTrue(result.ok)
        self.assertEqual(result.output_tail, redact(text))
        self.assertEqual(result.command[-1], redact(text))

    def test_sensitive_line_beyond_rolling_limit(self):
        for prefix in ("password=", "Authorization: ", "Cookie: "):
            with self.subTest(prefix=prefix):
                payload = prefix + "x" * (100 * 1024) + "Marker\nsafe next line"
                (self.cwd / "output.txt").write_text(payload, encoding="utf-8")
                profile = self.profile("from pathlib import Path; print(Path('output.txt').read_text())")
                result = vr.run_verify(profile, self.roots)
                self.assertTrue(result.ok and result.truncated)
                for text in (result.output_tail, vr.format_repair_prompt(result, 0)):
                    self.assertNotIn("Marker", text)
                    self.assertIn("[REDACTED]", text)
                    self.assertIn("safe next line", text)

    def test_pem_across_buffer_and_unclosed_at_eof(self):
        for end in ("-----END PRIVATE KEY-----\nsafe after key", ""):
            with self.subTest(closed=bool(end)):
                payload = "-----BEGIN PRIVATE KEY-----\n" + ("x" * 70 + "\n") * 1500 + "privateMarker\n" + end
                (self.cwd / "output.txt").write_text(payload, encoding="utf-8")
                profile = self.profile("from pathlib import Path; print(Path('output.txt').read_text())")
                result = vr.run_verify(profile, self.roots)
                self.assertTrue(result.ok)
                for text in (result.output_tail, vr.format_repair_prompt(result, 0)):
                    self.assertNotIn("privateMarker", text)
                    self.assertIn("[REDACTED]", text)
                    if end:
                        self.assertIn("safe after key", text)

    def test_mask_before_tail_and_reclip_prompt(self):
        profile = self.profile("print('password=' + 'x' * 20000 + 'Marker')")
        result = vr.run_verify(profile, self.roots)
        self.assertNotIn("Marker", result.output_tail)
        self.assertIn("[REDACTED]", result.output_tail)
        raw = replace(result, command=("old-command", "中" * 20000), output_tail="old-tail" + "🙂" * 20000)
        prompt = vr.format_repair_prompt(raw, 0)
        self.assertNotIn("old-", prompt)
        self.assertIn("truncated=True", prompt)
        self.assertLessEqual(prompt.count("中") * 3, 16384)
        self.assertLessEqual(prompt.count("🙂") * 4, 16384)


class Fidelity(Workspace):
    def test_normal_traceback_unchanged(self):
        text = """Traceback (most recent call last):
  File "/workspace/app/tests/test_keyboard.py", line 42, in test_tokenizer
    self.assertEqual(tokenizer("keyboard"), 3)
AssertionError: pass_count=3 KEY=value
FAILED (failures=1)
"""
        self.assertEqual(vr.redact_output(text), text)
        result = vr.run_verify(self.profile("import sys; sys.stdout.buffer.write(sys.argv[1].encode())", text), self.roots)
        self.assertEqual(result.output_tail, text)
        self.assertFalse(result.truncated)
        self.assertIn(text, vr.format_repair_prompt(result, 0))


if __name__ == "__main__":
    unittest.main()
