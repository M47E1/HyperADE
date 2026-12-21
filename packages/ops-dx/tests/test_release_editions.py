"""Exercise the shell-owned updater and installers against local release files."""

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from hyperade_hub_gateway import updater as hub
from hyperade_ops_dx import launcher, updater

ROOT = Path(__file__).resolve().parents[3]
TAG = "v1.5.0"
OPS_ENTRIES = ("hub/hyperade_ops_dx/launcher.py", "hub/hyperade_ops_dx/updater.py")


def windows_files(kind):
    marker = {"edition": kind.split("-")[-1], "commercial": kind.startswith("commercial-")}
    files = {"manifest.json": json.dumps(marker).encode(), "HyperADEShell.exe": b"MZ",
             "hub/hyperade_hub_gateway/__main__.py": b"", "web-dist/index.html": b"UI"}
    files.update(dict.fromkeys(OPS_ENTRIES, b""))
    if marker["edition"] == "full":
        files.update({"python/python.exe": b"MZ", "coreclr.dll": b"MZ"})
    if not marker["commercial"]:
        files["web-dist/theme/sprites/LICENSE.md"] = b"fixture"
    return files


def windows_zip(kind, *, content=None, missing=None):
    data = io.BytesIO()
    folder = "HyperADE-win-x64" + ("" if kind == "lite" else "-" + kind)
    with zipfile.ZipFile(data, "w") as archive:
        for path, raw in windows_files(content or kind).items():
            if path != missing:
                archive.writestr(f"{folder}/{path}", raw)
    return data.getvalue()


def checksum(name, data):
    return f"{hashlib.sha256(data).hexdigest()}  {name}\r\n".encode("ascii")


class IsolatedRelease(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()


class DesktopUpdateTests(IsolatedRelease):
    def manager(self, kind):
        app = self.base / kind / "app"
        for path, data in windows_files(kind).items():
            (app / path).parent.mkdir(parents=True, exist_ok=True)
            (app / path).write_bytes(data)
        return updater.UpdateManager(app.parent / "hub-data", root=app, stage=app.parent / "updates")

    def release(self, assets):
        files = dict(assets)
        files[hub.MANIFEST] = b"".join(checksum(*item) for item in assets.items())
        metadata = dict(tag_name=TAG, draft=False, prerelease=False, assets=[
            dict(name=name, size=len(data), browser_download_url=f"{hub.RELEASES}/download/{TAG}/{name}")
            for name, data in files.items()])

        def fetch(url, limit, *, output=None, **kwargs):
            if url == hub.LATEST:
                return json.dumps(metadata).encode()
            data = files[url.rsplit("/", 1)[1]]
            if output is None:
                return data
            output.write(data)
            return hashlib.sha256(data).hexdigest()

        mocked = patch.object(hub, "_fetch", side_effect=fetch)
        mocked.start()
        self.addCleanup(mocked.stop)
        return files

    def setUp(self):
        super().setUp()
        windows = patch.object(hub, "os", SimpleNamespace(name="nt", environ=os.environ))
        windows.start()
        self.addCleanup(windows.stop)

    def test_each_build_only_stages_its_own_zip(self):
        kinds = ("lite", "full", "commercial-lite", "commercial-full")
        self.release({f"HyperADE-{TAG}-win-x64-{k}.zip": windows_zip(k) for k in kinds})
        for kind in kinds:
            with self.subTest(kind=kind):
                manager = self.manager(kind)
                expected = f"HyperADE-{TAG}-win-x64-{kind}.zip"
                self.assertEqual(manager.check()["asset"]["name"], expected)
                self.assertEqual(manager.prepare("1.5.0")["artifact_name"], expected)

    def test_no_fallback_to_standard_lite_or_setup(self):
        name = "HyperADE-1.5.0-win-x64-Full-Setup.exe"
        self.release({name: b"MZ", f"HyperADE-{TAG}-win-x64-lite.zip": windows_zip("lite"),
                      f"HyperADE-{TAG}-win-x64-full.zip": windows_zip("full")})
        standard = self.manager("full")
        (standard.root / "unins000.exe").touch()
        self.assertEqual(standard.check()["asset"]["name"], name)
        manager = self.manager("commercial-full")
        self.assertIsNone(manager.check()["asset"])
        (manager.root / "unins000.exe").touch()
        self.assertEqual(manager._deployment(), ("manual", None))

    def test_changed_missing_or_conflicting_marker_invalidates_cached_offer(self):
        manager = self.manager("commercial-full")
        self.release({f"HyperADE-{TAG}-win-x64-commercial-full.zip": windows_zip("commercial-full")})
        self.assertIsNotNone(manager.check()["asset"])
        path = manager.root / "manifest.json"
        original = path.read_bytes()
        path.unlink()
        self.assertIsNone(manager.check()["asset"])
        for raw in ('{"commercial":true,"edition":"lite"}', '{"commercial":"false","edition":"full"}',
                    '{"commercial":false,"edition":"full"}', '{"commercial":false,"commercial":true,"edition":"full"}'):
            path.write_text(raw)
            self.assertIsNone(manager.check()["asset"])
            with self.assertRaisesRegex(ValueError, "check_update_first"):
                manager.prepare("1.5.0")
        path.write_bytes(original)
        (manager.root / "python/python.exe").unlink()
        self.assertIsNone(manager.check()["asset"])
        self.assertFalse(manager.stage.exists())

    def test_tamper_and_correctly_hashed_wrong_edition_are_both_rejected(self):
        manager = self.manager("commercial-full")
        name = f"HyperADE-{TAG}-win-x64-commercial-full.zip"
        data = windows_zip("commercial-full", content="lite")
        files = self.release({name: data})
        manager.check()
        files[name] = b"tampered"
        with self.assertRaisesRegex(ValueError, "update_checksum_mismatch"):
            manager.prepare("1.5.0")
        files[name] = data
        with self.assertRaisesRegex(ValueError, "update_edition_mismatch"):
            manager.prepare("1.5.0")
        self.assertEqual(list(manager.stage.iterdir()), [])

    def test_shell_launcher_attaches_the_edition_aware_manager(self):
        with (patch("hyperade_hub_gateway.server.GatewayServer") as server,
              patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO())), redirect_stdout(io.StringIO())):
            server.return_value.server_port = 18089
            code = launcher.main(["--parent-stdin", "--data-dir", str(self.base), "--demo"])
            self.assertEqual(code, 0)
            self.assertIsInstance(server.call_args.args[1].updater, updater.UpdateManager)

    def test_incomplete_zip_never_reaches_the_shell(self):
        manager = self.manager("lite")
        name = f"HyperADE-{TAG}-win-x64-lite.zip"
        self.release({name: windows_zip("lite", missing=OPS_ENTRIES[0])})
        manager.check()
        with self.assertRaisesRegex(ValueError, "update_edition_mismatch"):
            manager.prepare("1.5.0")
        self.assertEqual(list(manager.stage.iterdir()), [])


@unittest.skipUnless(os.name == "nt", "Windows installer")
class WindowsInstallTests(IsolatedRelease):
    def install(self, flags="", *, error=None, setup="", shortcut=False):
        command = r"""
            $ErrorActionPreference = 'Stop'
            $env:LOCALAPPDATA = $env:FIXTURE
            function Invoke-RestMethod { @{tag_name='v1.5.0'} }
            function Invoke-WebRequest([switch]$UseBasicParsing, $Uri, $OutFile) {
                if (!$Uri.StartsWith('https://github.com/M47E1/HyperADE/releases/download/v1.5.0/')) { throw $Uri }
                Copy-Item -LiteralPath (Join-Path $env:FIXTURE ($Uri.Split('/')[-1])) -Destination $OutFile
            }
            $installer = [scriptblock]::Create((Get-Content scripts/install.ps1 -Raw))
            [Environment]::CurrentDirectory = $env:FIXTURE
            Set-Location -LiteralPath $env:FIXTURE
        """ + setup + "\n& $installer " + flags + ("" if shortcut else " -SkipShortcut")
        # Let Windows PowerShell discover its own modules, not the parent pwsh's.
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        env.update(FIXTURE=str(self.base), USERPROFILE=str(self.base))
        result = subprocess.run([shutil.which("powershell") or "pwsh", "-NoProfile", "-NonInteractive",
                                 "-Command", command], cwd=ROOT, env=env,
                                capture_output=True, timeout=30)
        message = result.stderr.decode(errors="replace")
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, message)
        else:
            self.assertEqual(result.returncode, 0, message)
        return result.stdout.decode(errors="replace")

    def publish(self, kind, *, content=None, missing=None):
        name = f"HyperADE-{TAG}-win-x64-{kind}.zip"
        data = windows_zip(kind, content=content, missing=missing)
        (self.base / name).write_bytes(data)
        (self.base / hub.MANIFEST).write_bytes(checksum(name, data))
        return self.base / name

    def test_relative_install_uses_powershell_location_and_native_modules(self):
        self.publish("lite")
        (self.base / "chosen").mkdir()
        with patch.dict(os.environ, {"PSModulePath": str(self.base / "foreign-modules")}):
            self.install(r"-InstallDir .\app", setup="Set-Location chosen")
        self.assertEqual(updater.windows_variant(self.base / "chosen/app"), "Lite")
        self.assertFalse((self.base / "app").exists())

    def test_protected_ancestors_are_rejected_before_any_write(self):
        for path in (r"$HOME\.codex\new\app", r"$HOME\.claude\new\app", r"custom\HUB-DATA\new\app"):
            with self.subTest(path=path):
                self.install(f'-InstallDir "{path}"', error="protected data directory")
        self.install(r"-InstallDir HyperADE\hub-data\new\app", error="Only the app subdirectory")
        # Windows PowerShell can initialize AppData/Roaming under the fixture profile.
        self.assertEqual([p for p in self.base.iterdir() if p.name != "AppData"], [])

    def test_junction_cannot_redirect_a_missing_parent_or_lock(self):
        data = self.base / "HyperADE/hub-data"
        data.mkdir(parents=True)
        self.install(r"-InstallDir alias\new\app", error="linked path", setup=r"""
            $null = New-Item -ItemType Junction -Path alias -Target "$env:FIXTURE\HyperADE\hub-data"
        """)
        self.install(r"-InstallDir .\app", error="linked path", setup=r"""
            $null = New-Item -ItemType Junction -Path app.install.lock -Target "$env:FIXTURE\HyperADE\hub-data"
        """)
        self.assertEqual(list(data.iterdir()), [])

    def test_missing_desktop_entry_does_not_replace_the_old_app(self):
        self.publish("lite")
        self.install()
        app = self.base / "HyperADE/app"
        for missing in OPS_ENTRIES:
            with self.subTest(missing=missing):
                self.publish("full", missing=missing)
                self.install("-Edition full", error="Incomplete HyperADE app")
                self.assertEqual(updater.windows_variant(app), "Lite")

    def test_keeps_shortcut_to_another_installation(self):
        self.publish("lite")
        link = self.base / "HyperADE.lnk"
        link.write_text("another installation")
        output = self.install(shortcut=True, setup=r"""
            function New-Object($ComObject) {
                $shell = [pscustomobject]@{ SpecialFolders = @{ Desktop = $env:FIXTURE } }
                $shell | Add-Member ScriptMethod CreateShortcut {
                    param($path)
                    [pscustomobject]@{ TargetPath = (Get-Content -LiteralPath $path -Raw) }
                }
                $shell
            }
        """)
        self.assertIn("Keeping HyperADE.lnk", output)
        self.assertEqual(link.read_text(), "another installation")

    def test_first_install_flags_and_reinstall_preserve_both_axes_and_data(self):
        self.publish("lite")
        self.install()
        app = self.base / "HyperADE/app"
        self.assertEqual(updater.windows_variant(app), "Lite")
        data = app.parent / "hub-data"
        data.mkdir()
        (data / "keep").write_bytes(b"untouched")
        self.publish("commercial-full")
        self.install("-Version v1.5.0 -Edition full -Commercial")
        self.install()
        self.assertEqual(updater.windows_variant(app), "Commercial-Full")
        self.publish("full")
        self.install("-Commercial:$false")
        self.assertEqual(updater.windows_variant(app), "Full")
        self.assertEqual((data / "keep").read_bytes(), b"untouched")

    def test_reject_bad_digest_duplicate_and_mislabeled_zip_before_swap(self):
        name = self.publish("lite")
        name.write_bytes(b"not a zip")
        self.install(error="SHA-256 mismatch")
        sums = self.base / hub.MANIFEST
        sums.write_bytes(sums.read_bytes() * 2)
        self.install(error="duplicate SHA-256")
        self.publish("lite", content="commercial-full")
        self.install(error="wrong edition")
        self.assertFalse((self.base / "HyperADE/app").exists())

    def test_conflicting_installed_runtime_is_not_treated_as_lite(self):
        self.publish("commercial-full")
        self.install("-Commercial -Edition full")
        app = self.base / "HyperADE/app"
        (app / "python/python.exe").unlink()
        self.publish("lite")
        self.install(error="conflicting edition markers")
        self.assertTrue((app / "coreclr.dll").is_file())
        self.assertTrue(json.loads((app / "manifest.json").read_bytes())["commercial"])


class PortableInstallTests(IsolatedRelease):
    def install(self, *args, commercial=False, tamper=False, duplicate=False, extra=None):
        name = f"HyperADE-{TAG}-{'commercial-' if commercial else ''}portable.tar.gz"
        data = io.BytesIO()
        files = {"hyperade": b"#!/bin/sh\n", "hyperade.py": b"print('ready')", "web-dist/index.html": b"UI",
                 "manifest.json": json.dumps({"edition": "portable", "commercial": commercial}).encode()}
        if not commercial:
            files["web-dist/theme/sprites/LICENSE.md"] = b"fixture"
        files.update(extra or {})
        with tarfile.open(fileobj=data, mode="w:gz") as bundle:
            for path, raw in files.items():
                item = tarfile.TarInfo(path)
                item.size = len(raw)
                bundle.addfile(item, io.BytesIO(raw))
        responses = {"latest": json.dumps({"tag_name": TAG}).encode(),
                     hub.MANIFEST: checksum(name, data.getvalue()) * (2 if duplicate else 1),
                     name: b"not a tarball" if tamper else data.getvalue()}

        def fetch(url, timeout):
            return io.BytesIO(responses[url.rsplit("/", 1)[1]])

        # Run the one-line installer's Python payload without the network or a real user home.
        script = (ROOT / "scripts/install.sh").read_text(encoding="utf-8").split("<<'PY'\n")[1].rsplit("\nPY", 1)[0]
        fake = {"fcntl": SimpleNamespace(flock=lambda *_: None, LOCK_EX=2, LOCK_NB=4)} if os.name == "nt" else {}
        with (patch.object(Path, "home", return_value=self.base), patch("urllib.request.urlopen", side_effect=fetch),
              patch.dict(sys.modules, fake), patch.object(sys, "argv", ["install.sh", *args]), redirect_stdout(io.StringIO())):
            exec(compile(script, "install.sh", "exec"), {})

    def test_tamper_and_duplicate_fail_before_extraction(self):
        with self.assertRaisesRegex(SystemExit, "SHA-256"):
            self.install("--version", TAG, "--commercial", commercial=True, tamper=True)
        with self.assertRaisesRegex(SystemExit, "SHA-256"):
            self.install(duplicate=True)
        self.assertFalse((self.base / ".local/share/hyperade/current").exists())
        self.assertFalse((self.base / ".local/bin/hyperade").exists())

    def test_even_verified_tar_cannot_escape_staging_or_mix_editions(self):
        with self.assertRaisesRegex(SystemExit, "Unsafe portable archive"):
            self.install(extra={"../elsewhere": b"bad path"})
        with self.assertRaisesRegex(SystemExit, "conflicting edition"):
            self.install("--commercial", commercial=True, extra={"web-dist/theme/sprites/a.webp": b"sprite"})
        self.assertFalse((self.base / ".local/bin/hyperade").exists())

    def test_wrapper_replace_is_local_to_bin_and_cleans_up_on_failure(self):
        wrapper = self.base / ".local/bin/hyperade"

        def fail_replace(source, destination):
            self.assertEqual(destination, wrapper)
            self.assertEqual(source.parent, wrapper.parent)
            raise OSError("wrapper write failed")

        with patch.object(Path, "replace", fail_replace), self.assertRaisesRegex(SystemExit, "wrapper write failed"):
            self.install()
        self.assertEqual(list(wrapper.parent.iterdir()), [])

    @unittest.skipUnless(os.name == "posix", "POSIX atomic symlink switch")
    def test_atomic_reinstall_and_explicit_standard(self):
        self.install("--commercial", commercial=True)
        current = self.base / ".local/share/hyperade/current"
        old = current.resolve()
        self.install(commercial=True)
        self.assertNotEqual(current.resolve(), old)
        old = current.resolve()
        with self.assertRaisesRegex(SystemExit, "SHA-256"):
            self.install(commercial=True, tamper=True)
        self.assertEqual(current.resolve(), old)
        self.install("--standard", "--version", TAG)
        self.assertTrue((current / "web-dist/theme/sprites").is_dir())
        output = subprocess.check_output([self.base / ".local/bin/hyperade"], env=dict(os.environ, HOME=str(self.base)))
        self.assertEqual(output.strip(), b"ready")
