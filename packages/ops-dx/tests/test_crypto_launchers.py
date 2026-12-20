"""Exercise the generated portable entry point and the desktop shell's actual bootstrap."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest


ROOT = Path(__file__).resolve().parents[3]
PYTHON = [sys.executable, "-I", "-S", "-B", "-X", "utf8"]


class PortableLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.release = self.work / "release"
        repo = self.work / "source"
        (repo / "packages").mkdir(parents=True)
        (repo / "LICENSE").touch()
        (repo / "web-dist").mkdir()
        (repo / "web-dist/index.html").touch()
        packager = runpy.run_path(str(ROOT / "scripts/package_portable.py"))
        packager["build_portable"](repo, self.release)

    def test_crypto_help_and_status(self):
        # Import the real CLI and its workspace dependencies without packaging user data.
        bootstrap = """
import runpy, sys
from pathlib import Path
packages = Path(sys.argv.pop(1))
sys.path[:0] = [str(p) for p in packages.iterdir() if p.is_dir()]
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        env = {k: v for k, v in os.environ.items() if not k.startswith("HYPERADE_")}
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                    "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            env[key] = str(self.work)
        for arg in ("--help", "status"):
            with self.subTest(arg=arg):
                proc = subprocess.run(
                    [*PYTHON, "-c", bootstrap, str(ROOT / "packages"),
                     str(self.release / "hyperade.py"), "crypto", arg],
                    cwd=self.work, env=env, capture_output=True, encoding="utf-8", timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(proc.stdout.strip())
                if arg == "--help":
                    self.assertIn("status", proc.stdout)
                    self.assertIn("enable", proc.stdout)

    def test_hub_modes_pass_launcher_and_preserve_web_dist_arguments(self):
        # Stop at the relaunch boundary: no listener, browser or real Hub data.
        ops = self.release / "packages/ops-dx/hyperade_ops_dx"
        gateway = self.release / "packages/hub-gateway/hyperade_hub_gateway"
        for package in (ops, gateway):
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
        (ops / "crypto_env.py").write_text("""
import json, sys
from pathlib import Path

def relaunch_hub(*, launcher):
    assert isinstance(launcher, Path)
    print(json.dumps([str(launcher), sys.argv[1:]]))
    return 37
""", encoding="utf-8")
        for entry in (ops / "launcher.py", gateway / "__main__.py"):
            entry.write_text("from hyperade_ops_dx.crypto_env import relaunch_hub as main\n", encoding="utf-8")

        current = self.release
        if os.name != "nt":  # install.sh uses an atomic symlink on POSIX.
            current = self.work / "current"
            current.symlink_to(self.release, target_is_directory=True)
        script = current / "hyperade.py"
        dist = ["--web-dist", str(self.release / "web-dist")]
        args = ["--data-dir", "hub data"]
        for mode, extra in (("up", []), ("hub", dist), ("demo", [*dist, "--demo"])):
            with self.subTest(mode=mode):
                proc = subprocess.run([*PYTHON, str(script), mode, *args], cwd=self.work,
                                      capture_output=True, encoding="utf-8", timeout=15)
                self.assertEqual(proc.returncode, 37, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), [str(script), [*extra, *args]])


class DesktopBootstrapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.ops = self.work / "hub/hyperade_ops_dx"
        self.ops.mkdir(parents=True)
        (self.ops / "__init__.py").touch()
        self.imports = [str(self.ops.parent), str(self.work / "extra imports.zip")]
        self.data_dir = str(self.work / "hub data")
        self.args = ["--listen", "127.0.0.1:18089", "--parent-stdin", "--data-dir", self.data_dir,
                     "--web-dist", str(self.work / "web-dist")]
        source = (ROOT / "packages/desktop-shell-win/Backend.cs").read_text(encoding="utf-8")
        raw = source.split('const string bootstrap = """\n', 1)[1].split('""";', 1)[0]
        self.bootstrap = textwrap.dedent(raw)
        (self.ops / "launcher.py").write_text("""
import json, os, sys
from pathlib import Path

Path("ready").touch()
flags = sys.flags
print(json.dumps({
    "pid": os.getpid(), "imports": sys.path[:2], "args": sys.argv[1:],
    "flags": [flags.isolated, flags.no_site, flags.dont_write_bytecode, flags.utf8_mode],
    "stdin": sys.stdin.buffer.read().decode("ascii"),
}))
raise SystemExit(23)
""", encoding="utf-8")

    def test_no_launch_before_job_release(self):
        for signal in (b"", b"stop\n"):
            with self.subTest(signal=signal):
                proc = subprocess.run([*PYTHON, "-c", self.bootstrap, json.dumps(self.imports), *self.args],
                                      cwd=self.work, input=signal, capture_output=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertFalse((self.work / "ready").exists())

    def check_launch(self, *, crypto=False, demo=False, alternate_path=False):
        flags = ("-I", "-B") if crypto else ("-I", "-S", "-B")
        resolver = f"""
import json, os, sys
from pathlib import Path

def resolve_hub_python(data_dir):
    Path("resolved").write_text(json.dumps([os.getpid(), str(data_dir)]), encoding="utf-8")
    py = sys.executable
    if {alternate_path!r}:
        # Different spelling under normcase, same runnable interpreter on both platforms.
        py = os.path.join(os.path.dirname(py), ".", os.path.basename(py))
    return py, {flags!r}
"""
        if demo:
            resolver = 'raise AssertionError("demo must not even import crypto_env")'
            self.args.append("--demo")
        (self.ops / "crypto_env.py").write_text(resolver, encoding="utf-8")
        cmd = [*PYTHON, "-c", self.bootstrap, json.dumps(self.imports), *self.args]
        with subprocess.Popen(cmd, cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            proc.stdin.write(b"go\n")
            proc.stdin.flush()
            # Send the marker only after readline() has consumed "go". read() then waits for EOF.
            deadline = time.monotonic() + 15
            ready = self.work / "ready"
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            try:
                out, err = proc.communicate(b"after-go\n", timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
        self.assertEqual(proc.returncode, 23, err)
        report = json.loads(out)
        self.assertEqual(report["args"], self.args)
        self.assertEqual(report["imports"], self.imports)
        self.assertEqual(report["stdin"], "after-go\n")
        self.assertEqual(report["flags"], [1, int(not crypto), 1, 1])
        resolved = self.work / "resolved"
        if demo:
            self.assertFalse(resolved.exists())
        else:
            parent, data_dir = json.loads(resolved.read_text(encoding="utf-8"))
            self.assertEqual(data_dir, self.data_dir)
            self.assertEqual(report["pid"] != parent, crypto or alternate_path)

    def test_default_runs_in_process(self):
        self.check_launch()

    def test_verified_flags_spawn_child_and_propagate_eof_and_exit_code(self):
        self.check_launch(crypto=True)

    def test_changed_interpreter_also_spawns_with_no_site(self):
        self.check_launch(alternate_path=True)

    def test_demo_skips_resolution(self):
        self.check_launch(demo=True)


class WrapperTests(unittest.TestCase):
    def test_installer_keeps_v100_wrapper_bytes(self):
        wrapper = b'#!/bin/sh\nexec python3 -I -S -B "$HOME/.local/share/hyperade/current/hyperade.py" "$@"\n'
        installer = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        self.assertIn(f"    script = {wrapper!r}", installer.splitlines())

    def test_homebrew_wrapper_and_smoke_commands(self):
        formula = (ROOT / "packaging/homebrew/hyperade.rb.tmpl").read_text(encoding="utf-8")
        self.assertIn('exec #{Shellwords.join([python.to_s, "-I", "-S", "-B", launcher.to_s])} "$@"', formula)
        tests = formula.split("test do", 1)[1]
        self.assertIn('system bin/"hyperade", "desktop", "install", "--help"', tests)
        self.assertIn('system bin/"hyperade", "crypto", "--help"', tests)


if __name__ == "__main__":
    unittest.main()
