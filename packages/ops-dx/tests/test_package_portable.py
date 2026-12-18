import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("package_portable", ROOT / "scripts/package_portable.py")
portable = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(portable)
build_portable = portable.build_portable


class BundleBuilderTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.web = self.root / "prebuilt"
        (self.web / "theme/sprites").mkdir(parents=True)
        (self.web / "assets").mkdir()
        (self.web / "index.html").write_text("<html>Test bundle</html>", encoding="utf-8")
        (self.web / "theme/sprites/sample.png").write_bytes(b"fixture sprite")
        (self.web / "assets/main.js").write_text("void 0;", encoding="utf-8")
        self.out = self.root / "output"

    def test_commercial_manifest_launchers_and_both_archives(self):
        for name in ("notify.json", "NODES.JSON", "Peers.json", "workspaces.json", "state.db", "STATE.db-wal", "state.db.bak"):
            (self.web / "assets" / name).write_bytes(b"runtime only")
        manifest = build_portable(ROOT, self.out, web_dist=self.web, commercial=True, archive="both")
        self.assertTrue(manifest["commercial"])
        self.assertEqual(json.loads((self.out / "manifest.json").read_text(encoding="utf-8")), manifest)
        self.assertFalse((self.out / "web-dist/theme/sprites").exists())
        self.assertTrue((self.out / "web-dist/assets/main.js").is_file())
        self.assertTrue((self.out / "packages/hub-gateway/hyperade_hub_gateway/demo-web/index.html").is_file())
        rows = manifest["files"]
        names = [row["path"] for row in rows]
        self.assertEqual([name for name in names if name.startswith("web-dist/assets/")], ["web-dist/assets/main.js"])
        for legal in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
            self.assertIn(legal, names)
            self.assertEqual((self.out / legal).read_bytes(), (ROOT / legal).read_bytes())
        self.assertEqual(names, sorted(set(names)))
        self.assertEqual(manifest["file_count"], len(rows))
        self.assertEqual(manifest["total_bytes"], sum(row["size"] for row in rows))
        self.assertFalse(any(set(Path(name).parts) & {"tests", "ts", "web-ui", "desktop-shell-win", "__pycache__"}
                             or name.endswith(".pyc") for name in names))
        for package in ("node-agent", "hub-gateway", "adapters/codex", "notify", "git-diff", "state-store", "qr-svg", "ops-dx"):
            self.assertTrue(any(name.startswith(f"packages/{package}/") for name in names), package)
        for row in rows:
            raw = (self.out / row["path"]).read_bytes()
            self.assertEqual(row["size"], len(raw))
            self.assertEqual(row["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertIn("sys.path[:0]", (self.out / "hyperade.py").read_text(encoding="utf-8"))
        self.assertIn(b'"%~dp0hyperade.py" %*\r\n', (self.out / "hyperade.cmd").read_bytes())
        self.assertTrue((self.out / "hyperade").read_bytes().startswith(b"#!/usr/bin/env sh\n"))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.out / "hyperade").stat().st_mode), 0o755)

        members = sorted(names + ["manifest.json"])
        checksums = (self.out / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
        for line, suffix in zip(checksums, ("zip", "tar.gz")):
            digest, name = line.split("  ")
            self.assertEqual(name, f"HyperADE-portable.{suffix}")
            self.assertEqual(digest, hashlib.sha256((self.out / name).read_bytes()).hexdigest())
        self.assertEqual(len(checksums), 2)
        with zipfile.ZipFile(self.out / "HyperADE-portable.zip") as bundle:
            self.assertIsNone(bundle.testzip())
            self.assertEqual(bundle.namelist(), members)
            self.assertTrue({"LICENSE", "THIRD_PARTY_NOTICES.md"} <= set(bundle.namelist()))
            self.assertEqual((bundle.getinfo("hyperade").external_attr >> 16) & 0o777, 0o755)
            for name in members:
                self.assertEqual(bundle.read(name), (self.out / name).read_bytes())
        with tarfile.open(self.out / "HyperADE-portable.tar.gz") as bundle:
            self.assertEqual(bundle.getnames(), members)
            self.assertTrue({"LICENSE", "THIRD_PARTY_NOTICES.md"} <= set(bundle.getnames()))
            self.assertEqual(bundle.getmember("hyperade").mode, 0o755)
            for name in members:
                with bundle.extractfile(name) as stream:
                    self.assertEqual(stream.read(), (self.out / name).read_bytes())
        self.assertEqual({path.name for path in self.root.iterdir()}, {"output", "prebuilt"})

    def test_deterministic_manifest_and_standard_sprite_copy(self):
        first = build_portable(ROOT, self.out, web_dist=self.web)
        other = self.root / "second"
        second = build_portable(ROOT, other, web_dist=self.web)
        self.assertFalse(first["commercial"])
        self.assertEqual((self.out / "web-dist/theme/sprites/sample.png").read_bytes(), b"fixture sprite")
        self.assertEqual(first, second)
        self.assertEqual((self.out / "manifest.json").read_bytes(), (other / "manifest.json").read_bytes())
        with self.assertRaisesRegex(ValueError, "new or empty"):
            build_portable(ROOT, self.out, web_dist=self.web)

    def test_portable_launcher_dispatch_without_pythonpath(self):
        build_portable(ROOT, self.out, web_dist=self.web)
        env = {k: v for k, v in os.environ.items() if k.upper() not in {"PYTHONPATH", "PYTHONHOME"}}
        entry = [sys.executable, "-B", "-X", "utf8", "-S", str(self.out / "hyperade.py")]
        for mode in ("hub", "node", "demo", "up", "doctor"):
            with self.subTest(mode=mode):
                proc = subprocess.run([*entry, mode, "--help"], env=env, cwd=self.root,
                                      capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage:", proc.stdout)
        actual = subprocess.run([*entry, "doctor", "--json", "--listen", "127.0.0.1:0"], env=env,
                                cwd=self.root, capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(actual.returncode, 0, actual.stderr)
        self.assertEqual(json.loads(actual.stdout)["web_ui"]["index_html"], str(self.out / "web-dist/index.html"))

    def test_demo_only_is_opt_in(self):
        (self.web / "index.html").unlink()
        with self.assertRaisesRegex(ValueError, "Web UI is not built"):
            build_portable(ROOT, self.out, web_dist=self.web)
        self.assertFalse(self.out.exists())
        result = build_portable(ROOT, self.out, web_dist=self.web, allow_demo_only=True)
        self.assertGreater(result["file_count"], 3)
        self.assertFalse((self.out / "web-dist").exists())

    def test_license_is_required_and_notices_are_optional(self):
        repo = self.root / "minimal"
        (repo / "packages").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "LICENSE is required"):
            build_portable(repo, self.out, web_dist=self.web)
        self.assertFalse(self.out.exists())
        (repo / "LICENSE").write_bytes(b"test license")
        manifest = build_portable(repo, self.out, web_dist=self.web)
        self.assertIn("LICENSE", {item["path"] for item in manifest["files"]})
        self.assertFalse((self.out / "THIRD_PARTY_NOTICES.md").exists())

    def test_symlinked_source_or_output_is_rejected(self):
        link = self.web / "assets/link.js"
        try:
            link.symlink_to(self.web / "assets/main.js")
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks are not available to this test user")
        with self.assertRaisesRegex(ValueError, "Symlink or reparse point"):
            build_portable(ROOT, self.out, web_dist=self.web)
        self.assertFalse(self.out.exists())
        link.unlink()
        existing = self.root / "existing"
        existing.mkdir()
        for path in (self.out, self.root / "parent"):
            path.symlink_to(existing, target_is_directory=True)
        for path in (self.out, self.root / "parent/child"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Symlink or reparse point"):
                build_portable(ROOT, path, web_dist=self.web)
        self.assertFalse(any(existing.iterdir()))

    def test_lstat_reparse_flag_is_rejected_even_when_not_a_symlink(self):
        probe = self.root / "reparse"
        with patch.object(Path, "lstat") as lstat:
            lstat.return_value.st_mode = stat.S_IFDIR
            lstat.return_value.st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT
            with self.assertRaisesRegex(ValueError, "reparse point"):
                portable._entry(probe)
