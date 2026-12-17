"""Exercise release selection, integrity and installation with isolated file fixtures."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[3]
TAG = "v0.4.1+fixture"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_bytes(files, commercial):
    rows = [dict(path=name, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
            for name, data in sorted(files.items())]
    return json.dumps(dict(commercial=commercial, files=rows, file_count=len(rows),
                           total_bytes=sum(row["size"] for row in rows))).encode("utf-8")


def snapshot(directory):
    return {p.relative_to(directory).as_posix(): p.read_bytes() if p.is_file() else None
            for p in directory.rglob("*")}


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="hyperade fixture ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.release = self.root / "release files"
        self.release.mkdir()
        self.sums = self.release / "SHA256SUMS.txt"
        self.env = dict(os.environ, HYPERADE_RELEASE_BASE_URL=self.release.as_uri())

    def run_process(self, args):
        return subprocess.run(args, cwd=ROOT, env=self.env, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=60)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_blocked(self, command, directory, message):
        before = snapshot(directory)
        result = self.run_process(command)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertNotIn("SHA256SUMS.txt", result.stderr)
        self.assertEqual(snapshot(directory), before)

    def test_packaging_docs_pin_no_old_tag(self):
        docs = (ROOT / "docs/packaging.md").read_text(encoding="utf-8")
        self.assertNotIn("v0.4.1", docs)
        self.assertIn("--version <tag>", docs)
        self.assertIn("-Version <tag>", docs)
        self.assertRegex(docs, r"One-line installers require a release tag[^\n]+`manifest\.json`")

    def check_unknown_installed_files(self, command, directory):
        path = directory / "manifest.json"
        raw = path.read_bytes()
        path.unlink()
        self.assert_blocked(command, directory, "Missing manifest.json")
        path.write_bytes(raw)
        state = directory / "my-state"
        state.mkdir()
        self.assert_blocked(command, directory, "Unlisted file or directory")
        unknown = state / "app.db"
        unknown.write_bytes(b"user state")
        self.assert_blocked(command, directory, "Unlisted file or directory")
        unknown.unlink()
        state.rmdir()
        known = directory / "web-dist/index.html"
        original = known.read_bytes()
        known.write_bytes(b"local edits")
        self.assert_blocked(command, directory, "File differs from manifest.json")
        known.write_bytes(original)
        cache = directory / "__pycache__"
        cache.mkdir()
        (cache / "x.pyc").write_bytes(b"runtime cache")
        (directory / "web-dist/__pycache__").mkdir()

    def check_commercial_inheritance(self, command, directory):
        marker = directory / "edition.txt"
        manifest = directory / "manifest.json"
        for marker_only in (True, False):
            with self.subTest(commercial_signal="edition.txt" if marker_only else "manifest.json"):
                files = {p.relative_to(directory).as_posix(): p.read_bytes() for p in directory.rglob("*")
                         if p.is_file() and p != manifest}
                if not marker_only:
                    marker.unlink()
                    del files["edition.txt"]
                manifest.write_bytes(manifest_bytes(files, not marker_only))
                self.assert_ok(self.run_process(command))
                self.assertEqual(marker.read_bytes().strip(), b"commercial")
                self.assertTrue(json.loads(manifest.read_bytes())["commercial"])

    def test_commercial_portable_tarball_and_checksum(self):
        web = self.root / "prebuilt"
        sprites = web / "theme/sprites"
        sprites.mkdir(parents=True)
        (sprites / "sample.webp").write_bytes(b"fixture sprite")
        (web / "index.html").write_text("<html>Fixture</html>", encoding="ascii")
        for commercial in (False, True):
            with self.subTest(commercial=commercial):
                output = self.root / ("commercial" if commercial else "standard")
                options = ["--commercial"] if commercial else []
                self.assert_ok(self.run_process([sys.executable, "-I", "-B", "scripts/package_portable.py",
                                                 str(output), "--web-dist", str(web), "--archive", "tar.gz", *options]))
                archive = output / "HyperADE-portable.tar.gz"
                self.assertEqual((output / "SHA256SUMS.txt").read_text(encoding="ascii"),
                                 f"{digest(archive)}  {archive.name}\n")
                expected = [] if commercial else ["web-dist/theme/sprites/sample.webp"]
                self.assertEqual([p.relative_to(output).as_posix() for p in output.rglob("*.webp")
                                  if "theme/sprites/" in p.as_posix()], expected)
                with tarfile.open(archive, "r:gz") as bundle:
                    self.assertTrue(bundle.getmember("web-dist/index.html").isfile())
                    self.assertEqual(bundle.getmember("hyperade").mode, 0o755)
                    if commercial:
                        self.assertEqual((output / "edition.txt").read_bytes().strip(), b"commercial")
                        self.assertEqual(bundle.extractfile("edition.txt").read().strip(), b"commercial")
                    else:
                        self.assertNotIn("edition.txt", bundle.getnames())
                    self.assertEqual([n for n in bundle.getnames() if "theme/sprites/" in n and n.endswith(".webp")],
                                     expected)

    def test_posix_install_verify_update_and_reject_tampering(self):
        shell = None
        if os.name == "nt" and (git := shutil.which("git")):
            candidate = Path(git).resolve().parent.parent / "usr/bin/sh.exe"
            if candidate.is_file():
                shell = str(candidate)
        shell = shell or shutil.which("sh") or shutil.which("bash")
        if not shell and os.name == "nt":
            self.skipTest("No POSIX shell is available on Windows")
        self.assertIsNotNone(shell, "A POSIX shell is required on macOS/Linux")

        # Use the Python running this test even on Git for Windows and setup-python runners.
        tools = self.root / "test-bin"
        tools.mkdir()
        python = tools / "python3"
        python.write_bytes(f"#!/usr/bin/env sh\nexec {shlex.quote(Path(sys.executable).as_posix())} \"$@\"\n".encode())
        python.chmod(0o755)
        home = self.root / "test home"
        home.mkdir()
        self.env.update(HOME=str(home), PATH=os.pathsep.join((str(tools), str(Path(shell).parent), self.env.get("PATH", ""))))
        script = [shell, "scripts/install.sh"]
        self.assert_ok(self.run_process([shell, "-n", "scripts/install.sh"]))

        def bundle(variant, files, with_manifest=True):
            path = self.release / f"HyperADE-{TAG}-{variant}.tar.gz"
            if with_manifest:
                files = {**files, "manifest.json": manifest_bytes(files, variant == "commercial-portable")}
            with tarfile.open(path, "w:gz") as tar:
                for name, data in files.items():
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    info.mode = 0o755 if name == "hyperade" else 0o644
                    tar.addfile(info, BytesIO(data))
            return path

        files = {"hyperade.py": b"print('fixture')\n", "web-dist/index.html": b"fixture",
                 "hyperade": b"#!/usr/bin/env sh\nprintf 'portable fixture\\n'\n"}
        standard = bundle("portable", files)
        commercial = bundle("commercial-portable", {**files, "edition.txt": b"commercial\n"})
        sums = f"{digest(standard)}  {standard.name}\n{digest(commercial)}  {commercial.name}\n"
        self.sums.write_text(sums, encoding="ascii")
        # Default uses the one matching archive from the manifest; explicit tags pin the selection.
        self.assert_ok(self.run_process(script))
        current = home / ".local/share/hyperade/current"
        launcher = home / ".local/bin/hyperade"
        self.assertEqual((current / "hyperade.py").read_bytes(), files["hyperade.py"])
        self.assertFalse((current / "edition.txt").exists())
        lock = current.parent / ".hyperade-install.lock"
        self.assertFalse(lock.exists())
        lock.mkdir()
        try:
            self.assert_blocked([*script, "--commercial"], current, "Could not acquire HyperADE install lock")
            self.assertTrue(lock.is_dir(), "A waiter must not remove another installer's lock")
        finally:
            lock.rmdir()
        lock.mkdir()
        (lock / "pid").write_bytes(b"2147483647\n")  # Not a live PID on the supported runners.
        with ThreadPoolExecutor(max_workers=2) as pool:
            for result in pool.map(self.run_process, (script, script)):
                self.assert_ok(result)
        self.assertEqual({p.name for p in current.parent.iterdir()}, {"current"})
        launch = self.run_process([shell, str(launcher)])
        self.assert_ok(launch)
        self.assertEqual(launch.stdout.strip(), "fixture")
        if os.name != "nt":
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertEqual(stat.S_IMODE((current / "hyperade").stat().st_mode), 0o755)
            self.assert_ok(self.run_process([str(current / "hyperade")]))
        self.sums.unlink()
        self.check_unknown_installed_files(script, current)
        self.sums.write_text(sums, encoding="ascii")
        self.assert_ok(self.run_process([*script, "--commercial", "--version", TAG]))
        self.assertFalse((current / "__pycache__").exists())
        self.assertFalse((current / "web-dist/__pycache__").exists())
        self.assertEqual({p.name for p in current.parent.iterdir()}, {"current"})
        self.sums.unlink()
        self.assert_blocked([*script, "--standard"], current, "Cannot replace a commercial install")
        self.sums.write_text(sums, encoding="ascii")
        self.check_commercial_inheritance(script, current)
        before = launcher.read_bytes()
        self.assertIn(b"# HyperADE portable installer launcher", before)

        commercial.write_bytes(b"tampered; not a tar archive")
        mismatch = self.run_process([*script, "--version", TAG])
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("SHA-256 mismatch", mismatch.stderr)
        self.sums.write_text(sums + sums.splitlines()[1] + "\n", encoding="ascii")
        duplicate = self.run_process(script)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn("exactly one matching SHA-256 entry", duplicate.stderr)
        bad_tar = bundle("commercial-portable", {"../unexpected": b"must not extract"}, with_manifest=False)
        self.sums.write_text(f"{digest(bad_tar)}  {bad_tar.name}\n", encoding="ascii")
        invalid = self.run_process(script)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("Unsafe archive path", invalid.stderr)
        self.assertTrue((current / "edition.txt").is_file())
        self.assertEqual(launcher.read_bytes(), before)
        self.assertEqual({p.name for p in current.parent.iterdir()}, {"current"})
        self.assertFalse(any((home / name).exists() for name in (".bashrc", ".zshrc", ".gitconfig")))

        # No manifest exists: a preflight rejection must win over any download error.
        self.sums.unlink()
        for name in ("data", "hub-data"):
            with self.subTest(name=name):
                folder = current / name
                folder.mkdir()
                keep = folder / "keep.txt"
                keep.write_bytes(b"existing user data")
                rejected = self.run_process(script)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("User data in", rejected.stderr)
                self.assertNotIn("SHA256SUMS.txt", rejected.stderr)
                self.assertEqual(keep.read_bytes(), b"existing user data")
                keep.unlink()
                folder.rmdir()
        custom = b"#!/usr/bin/env sh\n# HyperADE unrelated wrapper\nexit 0\n"
        launcher.write_bytes(custom)
        rejected = self.run_process(script)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Refusing to overwrite a non-HyperADE launcher", rejected.stderr)
        self.assertNotIn("SHA256SUMS.txt", rejected.stderr)
        self.assertEqual(launcher.read_bytes(), custom)
        self.assertTrue((current / "edition.txt").is_file())

    def test_powershell_install_verify_update_and_reject_tampering(self):
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell and os.name != "nt":
            self.skipTest("PowerShell is not available on this non-Windows runner")
        self.assertIsNotNone(shell, "PowerShell is required on Windows")
        # A parent pwsh can export modules incompatible with the native 5.1 host.
        self.env = {key: value for key, value in self.env.items() if key.upper() != "PSMODULEPATH"}
        command = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
        parser = """
        $tokens = $null; $errors = $null
        $null = [System.Management.Automation.Language.Parser]::ParseFile(
            (Resolve-Path -LiteralPath 'scripts/install.ps1').Path, [ref]$tokens, [ref]$errors)
        if ($errors) { $errors | Out-String | Write-Error; exit 1 }
        """
        self.assert_ok(self.run_process([*command, "-Command", parser]))
        local = self.root / "local app data"
        self.env["LOCALAPPDATA"] = str(local)
        script = [*command, "-File", "scripts/install.ps1"]

        def bundle(variant, folder, *, embedded_python=True):
            path = self.release / f"HyperADE-{TAG}-{variant}.zip"
            files = {"HyperADEShell.exe": variant.encode("ascii"), "web-dist/index.html": b"fixture"}
            if variant.endswith("-full") and embedded_python:
                files["python/python.exe"] = b"embedded Python fixture"
            if "commercial" in variant:
                files["edition.txt"] = b"commercial\n"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(f"{folder}/manifest.json", manifest_bytes(files, "commercial" in variant))
                for name, data in files.items():
                    archive.writestr(f"{folder}/{name}", data)
            return path

        lite = bundle("win-x64-lite", "HyperADE-win-x64")
        disguised_lite = bundle("win-x64-full", "HyperADE-win-x64-full", embedded_python=False)
        commercial = bundle("win-x64-commercial-full", "HyperADE-win-x64-commercial-full")
        commercial_lite = bundle("win-x64-commercial-lite", "HyperADE-win-x64-commercial")
        sums = "".join(f"{digest(p)}  {p.name}\n" for p in (lite, disguised_lite, commercial, commercial_lite))
        self.sums.write_text(sums, encoding="ascii")
        self.assert_ok(self.run_process([*script, "-SkipShortcut"]))
        install = local / "Programs/HyperADE-portable"
        shell_exe = install / "HyperADEShell.exe"
        self.assertEqual(shell_exe.read_bytes(), b"win-x64-lite")
        self.assertFalse((install / "edition.txt").exists())
        self.assert_blocked([*script, "-Edition", "full", "-SkipShortcut"], install,
                            "Requested a Full package, but the archive contains Lite")
        self.sums.unlink()
        self.check_unknown_installed_files([*script, "-SkipShortcut"], install)
        self.sums.write_text(sums, encoding="ascii")
        self.assert_ok(self.run_process([*script, "-Edition", "full", "-Commercial", "-Version", TAG,
                                         "-InstallDir", str(install), "-BaseUrl", self.release.as_uri(), "-SkipShortcut"]))
        self.assertEqual(shell_exe.read_bytes(), b"win-x64-commercial-full")
        self.assertEqual((install / "edition.txt").read_bytes(), b"commercial\n")
        self.assertFalse((install / "__pycache__").exists())
        self.assertFalse((install / "web-dist/__pycache__").exists())
        lock = install.parent / ".HyperADE-portable.hyperade-install.lock"
        self.assertTrue(lock.is_file())
        self.env["HYPERADE_TEST_LOCK"] = str(lock)
        contended = """
        $ErrorActionPreference = 'Stop'
        $holder = [IO.File]::Open($env:HYPERADE_TEST_LOCK, 'OpenOrCreate', 'ReadWrite', 'None')
        try { & './scripts/install.ps1' -Edition lite -SkipShortcut }
        finally { $holder.Dispose() }
        """
        self.assert_blocked([*command, "-Command", contended], install, "Could not acquire HyperADE install lock")
        self.assertTrue(lock.is_file())
        self.sums.unlink()
        self.assert_blocked([*command, "-Command", "& './scripts/install.ps1' -Commercial:$false -SkipShortcut"],
                            install, "Cannot replace a commercial install")
        self.sums.write_text(sums, encoding="ascii")
        self.check_commercial_inheritance([*script, "-SkipShortcut"], install)
        self.assertEqual(shell_exe.read_bytes(), b"win-x64-commercial-full")
        self.assertTrue((install / "python/python.exe").is_file())
        self.assert_ok(self.run_process([*script, "-Edition", "lite", "-SkipShortcut"]))
        self.assertEqual(shell_exe.read_bytes(), b"win-x64-commercial-lite")
        self.assertFalse((install / "python/python.exe").exists())
        commercial_lite.write_bytes(b"tampered; not a zip archive")
        mismatch = self.run_process([*script, "-Version", TAG, "-SkipShortcut"])
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("SHA-256 mismatch", mismatch.stderr)
        # A verified but incomplete archive must also fail without changing the current app.
        with zipfile.ZipFile(commercial_lite, "w") as archive:
            archive.writestr("HyperADE-win-x64-commercial/unexpected.txt", "fixture")
        self.sums.write_text(f"{digest(commercial_lite)}  {commercial_lite.name}\n", encoding="ascii")
        incomplete = self.run_process([*script, "-Version", TAG, "-SkipShortcut"])
        self.assertNotEqual(incomplete.returncode, 0)
        self.assertIn("Missing Windows package file", incomplete.stderr)
        self.assertEqual(shell_exe.read_bytes(), b"win-x64-commercial-lite")
        self.assertTrue((install / "edition.txt").is_file())
        self.assertEqual({p.name for p in install.parent.iterdir()}, {"HyperADE-portable", lock.name})

        self.sums.unlink()
        for target in (local, local / "HyperADE", local / "HyperADE/app"):
            with self.subTest(target=target):
                rejected = self.run_process([*script, "-InstallDir", str(target), "-SkipShortcut"])
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("overlaps the HyperADE user data root", rejected.stderr)
                self.assertNotIn("SHA256SUMS.txt", rejected.stderr)
        for name in ("data", "hub-data"):
            with self.subTest(name=name):
                folder = install / name
                folder.mkdir()
                keep = folder / "keep.txt"
                keep.write_bytes(b"existing user data")
                rejected = self.run_process([*script, "-SkipShortcut"])
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("User data in", rejected.stderr)
                self.assertNotIn("SHA256SUMS.txt", rejected.stderr)
                self.assertEqual(keep.read_bytes(), b"existing user data")
        self.assertEqual(shell_exe.read_bytes(), b"win-x64-commercial-lite")

    def test_windows_packager_writes_manifest_matching_bundle_edition(self):
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell and os.name != "nt":
            self.skipTest("PowerShell is not available on this non-Windows runner")
        self.assertIsNotNone(shell)
        self.env = {k: v for k, v in self.env.items() if k.upper() != "PSMODULEPATH"}
        self.env["HYPERADE_TEST_ROOT"] = str(self.root)
        command = r"""
        $ErrorActionPreference = 'Stop'
        $source = Get-Content -LiteralPath 'scripts/package-win.ps1' -Raw
        $definition = [regex]::Match($source, '(?ms)^function Write-PackageManifest\(.*?^\}').Value
        if (!$definition) { throw 'Missing manifest writer' }
        $definition | Invoke-Expression
        foreach ($commercial in $false, $true) {
            $stage = Join-Path $env:HYPERADE_TEST_ROOT ([string]$commercial)
            $null = New-Item -ItemType Directory -Path (Join-Path $stage 'empty/nested') -Force
            $null = New-Item -ItemType Directory -Path (Join-Path $stage 'web-dist')
            Set-Content -LiteralPath (Join-Path $stage 'web-dist/index.html') -Value 'fixture' -Encoding Ascii
            if ($commercial) { Set-Content -LiteralPath (Join-Path $stage 'edition.txt') -Value 'commercial' -Encoding Ascii }
            Write-PackageManifest $stage $commercial
        }
        """
        self.assert_ok(self.run_process([shell, "-NoProfile", "-NonInteractive", "-Command", command]))
        for commercial in (False, True):
            stage = self.root / str(commercial)
            self.assertFalse((stage / "empty").exists())
            files = {p.relative_to(stage).as_posix(): p.read_bytes() for p in stage.rglob("*")
                     if p.is_file() and p.name != "manifest.json"}
            if commercial:
                self.assertEqual(files["edition.txt"].strip(), b"commercial")
            else:
                self.assertNotIn("edition.txt", files)
            self.assertEqual(json.loads((stage / "manifest.json").read_bytes()),
                             json.loads(manifest_bytes(files, commercial)))

    @unittest.skipUnless(os.name == "nt", "WScript.Shell is a Windows COM component")
    def test_powershell_shortcut_preserves_a_different_target(self):
        self.env = {k: v for k, v in self.env.items() if k.upper() != "PSMODULEPATH"}
        self.env["HYPERADE_TEST_ROOT"] = str(self.root)
        shell = shutil.which("powershell") or shutil.which("pwsh")
        self.assertIsNotNone(shell)
        command = r"""
        $ErrorActionPreference = 'Stop'
        $root = $env:HYPERADE_TEST_ROOT
        $desktop = Join-Path $root 'desktop'
        $app = Join-Path $root 'app'
        $null = New-Item -ItemType Directory -Path $desktop, $app
        $exe = Join-Path $app 'HyperADEShell.exe'
        $other = Join-Path $root 'Other.exe'
        Set-Content -LiteralPath $exe -Value 'fixture'
        Set-Content -LiteralPath $other -Value 'fixture'
        $path = Join-Path $desktop 'HyperADE.lnk'
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($path)
        $link.TargetPath = $other
        $link.Save()
        $before = (Get-FileHash -LiteralPath $path).Hash

        $source = Get-Content -LiteralPath 'scripts/install.ps1' -Raw
        $definition = [regex]::Match($source, '(?ms)^function Set-HyperadeShortcut\(.*?^\}').Value
        if (!$definition) { throw 'Missing inline shortcut function' }
        $definition | Invoke-Expression
        Set-HyperadeShortcut $app $desktop
        if ((Get-FileHash -LiteralPath $path).Hash -ne $before) { throw 'Inline installer overwrote the shortcut' }

        $package = Get-Content -LiteralPath 'scripts/package-win.ps1' -Raw
        $helper = [regex]::Match($package, '(?ms)^@''\r?\n(.*?)\r?\n''@ \| Set-Content[^\r\n]*''Create-DesktopShortcut\.ps1''').Groups[1].Value
        $helper = $helper.Substring($helper.LastIndexOf('[CmdletBinding()]'))
        $helper = $helper.Replace('$PSScriptRoot', '$app').Replace(
            '$desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)', '$desktop = $env:HYPERADE_TEST_DESKTOP')
        $env:HYPERADE_TEST_DESKTOP = $desktop
        & ([scriptblock]::Create($helper))
        if ((Get-FileHash -LiteralPath $path).Hash -ne $before) { throw 'Packaged helper overwrote the shortcut' }
        if ($shell.CreateShortcut($path).TargetPath -ine $other) { throw 'Shortcut target changed' }

        $second = Join-Path $root 'empty-desktop'
        $null = New-Item -ItemType Directory -Path $second
        Set-HyperadeShortcut $app $second
        if ($shell.CreateShortcut((Join-Path $second 'HyperADE.lnk')).TargetPath -ine $exe) { throw 'Shortcut not created' }
        """
        result = self.run_process([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Restricted", "-Command", command])
        self.assert_ok(result)
        self.assertEqual(result.stdout.count("points to another target"), 2)
