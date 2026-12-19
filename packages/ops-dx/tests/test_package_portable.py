from contextlib import redirect_stderr
import hashlib
import importlib.util
from io import StringIO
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
AGENT_DIRS = tuple(f".{agent}" for agent in ("claude", "codex"))
PRIVATE_NAMES = ("BRIDGE.json", "Tracker.JSON", "channels.json", "auth.json", ".credentials.json",
                 "Credentials.json", "oauth_creds.json", "stt.json", "automations-secrets.json",
                 "secrets.json", "ssh-nodes.json", *(name + ".json" for name in AGENT_DIRS),
                 *(f"state_{version}.sqlite-wal" for version in (5, 17)))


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
        for name in ("notify.json", "NODES.JSON", "Peers.json", "workspaces.json", "state.db", "STATE.db-wal",
                     "state.db.bak", ".hyperade-drop-1.part.meta", ".hyperade-drop-1.tmp", *PRIVATE_NAMES):
            (self.web / "assets" / name).write_bytes(b"runtime only")
        for agent in AGENT_DIRS:
            folder = self.web / "assets" / agent.upper()
            folder.mkdir()
            (folder / "example.txt").write_bytes(b"runtime only")
        manifest = build_portable(ROOT, self.out, web_dist=self.web, commercial=True, archive="both")
        self.assertTrue(manifest["commercial"])
        self.assertEqual(json.loads((self.out / "manifest.json").read_text(encoding="utf-8")), manifest)
        self.assertFalse((self.out / "web-dist/theme/sprites").exists())
        self.assertTrue((self.out / "web-dist/assets/main.js").is_file())
        self.assertTrue((self.out / "packages/hub-gateway/hyperade_hub_gateway/demo-web/index.html").is_file())
        rows = manifest["files"]
        names = [row["path"] for row in rows]
        self.assertEqual([name for name in names if name.startswith("web-dist/assets/")], ["web-dist/assets/main.js"])
        node = "packages/hub-gateway/hyperade_hub_gateway/hyperade-node.pyz"
        self.assertTrue({node, node + ".sha256"} <= set(names))
        data = (self.out / node).read_bytes()
        self.assertEqual((self.out / (node + ".sha256")).read_bytes(),
                         (hashlib.sha256(data).hexdigest() + "\n").encode("ascii"))
        with zipfile.ZipFile(self.out / node) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("hyperade_node_agent/__main__.py", archive.namelist())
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

        from hyperade_node_agent import __version__
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            import verify_release
        release = self.out / f"HyperADE-v{__version__}-commercial-portable.tar.gz"
        (self.out / "HyperADE-portable.tar.gz").rename(release)
        expected = verify_release.build_node_pyz_bytes()
        verify_release.check_bundle(release, __version__, expected)
        with self.assertRaisesRegex(ValueError, "Version mismatch"):
            verify_release.check_bundle(release, "wrong", expected)
        with self.assertRaisesRegex(ValueError, "SSH node archive"):
            verify_release.check_bundle(release, __version__, (b"tampered", expected[1]))
        # A matching filename must not hide stale versions inside the archive.
        renamed = release.rename(self.out / "HyperADE-v9.9.9-commercial-portable.tar.gz")
        with self.assertRaisesRegex(ValueError, r"Version mismatch: .*__init__\.py"):
            verify_release.check_bundle(renamed, "9.9.9", expected)

    def test_audit_rejects_tracked_secrets_before_reading_bytes(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            import audit_compliance as audit
        paths = {Path(name) for name in PRIVATE_NAMES} | {Path(name.upper()) / "example" for name in AGENT_DIRS}
        for path in paths:
            (self.root / path).parent.mkdir(exist_ok=True)
            (self.root / path).touch()
        with (patch.object(audit, "ROOT", self.root), patch.object(audit, "git_files", return_value=paths),
              patch.object(sys, "argv", ["audit_compliance.py"]), patch.object(Path, "read_bytes") as read,
              redirect_stderr(StringIO()) as err):
            self.assertEqual(audit.main(), 1)
            self.assertEqual(err.getvalue().count("tracked secret/runtime path"), len(paths))
            read.assert_not_called()
        # check_bundle must also reject secret files before read_text().
        dist = self.root / "packages/web-ui/dist"
        (dist / ".vite").mkdir(parents=True)
        (dist / "a.js").write_text("console.log(1);", encoding="utf-8")
        (dist / "a.css").write_text("body{}", encoding="utf-8")
        (dist / "index.html").write_text('<script src="/a.js"></script><link rel="stylesheet" href="/a.css">', encoding="utf-8")
        keys = ("index.html", "src/views/TopologyView.tsx", "src/views/meshGraph.ts",
                "src/views/DesktopBoard.tsx", "src/views/MobileHome.tsx", "src/views/DesktopCloud.tsx",
                "src/i18n/zh-CN.ts",
                *(f"src/i18n/{d}/{loc}.ts" for d in ("shell", "mesh", "board") for loc in ("en", "zh-CN")))
        for k in keys:
            (dist / f"{Path(k).stem}.js").write_text("console.log(1);", encoding="utf-8")
        (dist / ".vite/manifest.json").write_text(json.dumps({k: {"file": f"{Path(k).stem}.js", "isEntry": k == "index.html"} for k in keys}), encoding="utf-8")
        secret_file = dist / "auth.json"
        secret_file.write_text('{"token":"secret"}', encoding="utf-8")
        orig_read_text = Path.read_text

        def guarded_read_text(path_self, *args, **kwargs):
            if path_self.name.lower() == "auth.json":
                raise AssertionError("check_bundle read auth.json")
            return orig_read_text(path_self, *args, **kwargs)

        findings = []
        with patch.object(audit, "ROOT", self.root), patch.object(Path, "read_text", guarded_read_text):
            audit.check_bundle(findings)
        self.assertTrue(any("forbidden secret/runtime file in bundle" in item and "auth.json" in item for item in findings), findings)
        # Entry asset matching SECRET must not be read by gzip sizing either.
        secret_file.unlink()
        secret_name = "state.db.js"
        (dist / secret_name).write_text("secret", encoding="utf-8")
        (dist / "index.html").write_text(f'<script src="/{secret_name}"></script><link rel="stylesheet" href="/a.css">', encoding="utf-8")
        orig_read_bytes = Path.read_bytes

        def guarded_read_bytes(path_self, *args, **kwargs):
            if path_self.name.lower() == secret_name:
                raise AssertionError("check_bundle read secret asset bytes")
            return orig_read_bytes(path_self, *args, **kwargs)

        findings2 = []
        with patch.object(audit, "ROOT", self.root), patch.object(Path, "read_bytes") as rb:
            audit.check_bundle(findings2)
            rb.assert_not_called()
        self.assertTrue(any(secret_name in item for item in findings2), findings2)
        # An in-dist link (HTML entry or manifest asset) is rejected before .resolve() deduplication or gzip reads.
        (dist / "index.html").write_text('<script src="/a.js"></script><link rel="stylesheet" href="/a.css">', encoding="utf-8")
        (dist / secret_name).unlink()
        orig_indirect = audit.indirect
        for linked_name in ("a.js", "TopologyView.js"):
            findings3 = []
            with (patch.object(audit, "ROOT", self.root),
                  patch.object(audit, "indirect", side_effect=lambda p, n=linked_name: p.name == n or orig_indirect(p)),
                  patch.object(Path, "read_bytes") as rb):
                audit.check_bundle(findings3)
                rb.assert_not_called()
            self.assertTrue(any(linked_name in item for item in findings3), findings3)

    def test_owned_private_files_and_legacy_issue_tracker_migration(self):
        from types import SimpleNamespace
        from hyperade_hub_gateway.extensions import HubExtensionContext, _migrate_legacy_private
        from hyperade_loopback_auth.fs import private_directory, read_private, write_private
        store = SimpleNamespace(_config_paths=lambda eid: (self.root / eid / "config.json",))
        policy = SimpleNamespace(store=store, lookup=lambda eid: (None, {"id": eid}))
        mg = HubExtensionContext("model-gateway", self.root, self.root, None, policy)
        other = HubExtensionContext("other-ext", self.root, self.root, None, policy)
        mg._store = other._store = store
        self.assertEqual(mg._private_file("channels.json", create=False)[1].name, "channels.json")
        for ctx, name in ((other, "channels.json"), (mg, "config.json"), (mg, "auth.json"), (mg, "tracker.json")):
            with self.assertRaises(ValueError):
                ctx._private_file(name, create=False)
        priv, leg_priv = self.root / "priv", self.root / "leg_priv"
        with private_directory(priv, create=True):
            _migrate_legacy_private(leg_priv, priv, "tracker.json")
            self.assertFalse((priv / "tracker.json").exists())
            with private_directory(leg_priv, create=True):
                write_private(leg_priv / "tracker.json", b'{"ok":1}')
            _migrate_legacy_private(leg_priv, priv, "tracker.json")
            self.assertEqual(read_private(priv / "tracker.json", max_bytes=64), b'{"ok":1}')
            self.assertTrue((leg_priv / "tracker.json").exists())
        # Unsafe legacy file fails closed without silent fallback or deleting legacy file.
        priv2, leg_bad = self.root / "priv2", self.root / "leg_bad"
        with private_directory(priv2, create=True), private_directory(leg_bad, create=True):
            write_private(leg_bad / "tracker.json", b"x" * 70000)
            with self.assertRaises(RuntimeError) as exc:
                _migrate_legacy_private(leg_bad, priv2, "tracker.json")
            self.assertIn("manual migration", str(exc.exception))
            self.assertFalse((priv2 / "tracker.json").exists())
            self.assertTrue((leg_bad / "tracker.json").exists())

    def test_benchmark_and_module_outputs_protect_existing_private_files(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            import bench_baseline as bench
            import build_modules as builder
            from hyperade_git_ops.runner import AGENT_DIRS as git_dirs
        self.assertEqual(set(git_dirs), set(AGENT_DIRS))
        with (patch.dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root), HOMEPATH="", HOMEDRIVE=""),
              patch.object(bench, "measure_hub") as measure, redirect_stderr(StringIO()) as err):
            for name in (*PRIVATE_NAMES, "cache.DB.backup", *(agent.upper() + "/report" for agent in AGENT_DIRS)):
                with self.subTest(name=name):
                    target = self.root / name
                    target.parent.mkdir(exist_ok=True)
                    target.write_bytes(b"unchanged")
                    self.assertEqual(bench.main(["--out", str(target)]), 2)
                    with self.assertRaises(ValueError):
                        builder._atomic_write(target, b"replacement")
                    self.assertEqual(target.read_bytes(), b"unchanged")
            self.assertIn("--out", err.getvalue())
            measure.assert_not_called()
            with (patch.object(builder, "_protected_agent_dirs", return_value=()),
                  patch.object(builder, "_canon_path", return_value=str(self.root / "CREDENTIALS.JSON")),
                  self.assertRaises(ValueError)):
                bench._validate_out(self.root / "alias.json")
            bench._validate_out(self.root / "report.json")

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
        self.assertFalse(any("hyperade-node.pyz" in item["path"] for item in manifest["files"]))

    def test_bundle_with_ssh_requires_notices(self):
        repo = self.root / "incomplete"
        hub = repo / "packages/hub-gateway/hyperade_hub_gateway"
        hub.mkdir(parents=True)
        (hub / "ssh_nodes.py").touch()
        (repo / "LICENSE").write_bytes(b"test license")
        with self.assertRaisesRegex(ValueError, "THIRD_PARTY_NOTICES.md is required"):
            build_portable(repo, self.out, web_dist=self.web)
        self.assertFalse(self.out.exists())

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


class ReleaseArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from hyperade_node_agent import __version__
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            import verify_release
        cls.verifier = verify_release
        cls.version = __version__
        cls.node = verify_release.build_node_pyz_bytes()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def _windows(self, *, commercial=True, marker=None, root=None, extra=None):
        kind = "commercial-full" if commercial else "full"
        path = self.folder / f"HyperADE-v{self.version}-win-x64-{kind}.zip"
        root = root or f"HyperADE-win-x64-{kind}"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(root + "/", b"")
            if marker is None:
                marker = json.dumps({"edition": "full", "commercial": commercial})
            archive.writestr(root + "/manifest.json", marker)
            archive.writestr(root + "/web-dist/index.html", b"UI")
            if not commercial:
                for i in range(28):
                    archive.writestr(f"{root}/web-dist/theme/sprites/{i}.webp", b"fixture")
            for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
                archive.write(ROOT / name, f"{root}/{name}")
            for module in ("hyperade_hub_gateway", "hyperade_node_agent", "hyperade_mcp_server"):
                archive.writestr(f"{root}/hub/{module}/__init__.py", f'__version__ = "{self.version}"')
            archive.writestr(f"{root}/hub/hyperade_mcp_server/server.py", f'SERVER_VERSION = "{self.version}"')
            pyz = f"{root}/hub/hyperade_hub_gateway/hyperade-node.pyz"
            archive.writestr(pyz, self.node[0])
            archive.writestr(pyz + ".sha256", self.node[1] + "\n")
            if extra is not None:
                archive.writestr(extra, b"fixture")
        self.verifier.check_bundle(path, self.version, self.node)

    def test_windows_manifest_rejects_duplicate_keys_extra_keys_and_numeric_booleans(self):
        for commercial in (True, False):
            self._windows(commercial=commercial)
            marker = json.dumps({"edition": "full", "commercial": int(commercial)})
            with self.assertRaisesRegex(ValueError, "Wrong edition manifest"):
                self._windows(commercial=commercial, marker=marker)
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            self._windows(marker='{"edition":"lite","edition":"full","commercial":true}')
        with self.assertRaisesRegex(ValueError, "Wrong edition manifest"):
            self._windows(marker='{"edition":"full","commercial":true,"extra":0}')

    def test_windows_rejects_foreign_roots_paths_and_non_regular_members(self):
        root = "HyperADE-win-x64-commercial-full"
        with self.assertRaisesRegex(ValueError, "Expected archive root"):
            self._windows(root="HyperADE-win-x64-full")
        with self.assertRaisesRegex(ValueError, "Expected archive root"):
            self._windows(extra="foreign/file")
        for path in ("C:relative", "C:/absolute", "//host/share", r"\\host\share", f"{root}/../outside"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Unsafe release member"):
                self._windows(extra=path)
        with self.assertRaisesRegex(ValueError, "Duplicate release member"):
            self._windows(extra=root + r"\WEB-DIST\index.html")
        for attrs in (stat.S_IFLNK << 16, stat.S_IFIFO << 16, stat.FILE_ATTRIBUTE_REPARSE_POINT):
            info = zipfile.ZipInfo(root + "/special")
            info.external_attr = attrs
            with self.subTest(attrs=attrs), self.assertRaisesRegex(ValueError, "Unsafe ZIP member type"):
                self._windows(extra=info)

    def test_portable_rejects_wrapper_links_and_devices_before_reading_contents(self):
        path = self.folder / f"HyperADE-v{self.version}-portable.tar.gz"
        for kind in (tarfile.REGTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE):
            regular = kind == tarfile.REGTYPE
            member = tarfile.TarInfo("wrapper/LICENSE" if regular else "packages/special")
            member.type = kind
            if member.issym() or member.islnk():
                member.linkname = "LICENSE"
            with tarfile.open(path, "w:gz") as archive:
                archive.addfile(member)
            error = "Unexpected portable root" if regular else "Unsafe tar member type"
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, error):
                self.verifier.check_bundle(path, self.version, self.node)
