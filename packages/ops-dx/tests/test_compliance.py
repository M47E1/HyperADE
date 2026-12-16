"""Exercise the release budget using an isolated synthetic Vite build."""

import ast
import importlib.util
import json
import os
import re
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("audit_compliance", ROOT / "scripts/audit_compliance.py")
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


class ReleaseMetadataTests(unittest.TestCase):
    def test_setuptools_search_roots_cover_all_packages(self):
        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        section = re.search(r"(?ms)^\[tool\.setuptools\.packages\.find\]$(.*?)(?=^\[|\Z)", project)
        self.assertIsNotNone(section, "Missing setuptools package discovery")
        where = re.search(r"(?m)^[ \t]*where[ \t]*=[ \t]*(\[[^\]]*\])", section[1])
        self.assertIsNotNone(where, "Missing setuptools where list")
        configured = set(ast.literal_eval(where[1]))
        discovered = set()
        for folder, dirs, files in os.walk(ROOT / "packages"):
            dirs[:] = [name for name in dirs if name not in audit.SKIP]
            path = Path(folder)
            if path.name.startswith("hyperade_") and "__init__.py" in files:
                discovered.add(path.parent.relative_to(ROOT).as_posix())
                dirs.clear()  # Nested modules already belong to their top-level package.
        self.assertFalse(discovered - configured, f"Missing setuptools roots: {sorted(discovered - configured)}")

    def test_product_versions_match_without_changing_wire_versions(self):
        from hyperade_hub_gateway import __version__ as hub_version
        from hyperade_node_agent import __version__ as node_version

        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version = "([^"]+)"$', project, re.M)[1]
        shell = ROOT / "packages/desktop-shell-win"
        shell_version = ElementTree.parse(shell / "HyperADEShell.csproj").findtext("PropertyGroup/Version")
        identity = ElementTree.parse(shell / "app.manifest").find("{*}assemblyIdentity")
        self.assertEqual({version, hub_version, node_version, shell_version}, {"0.4.0"})
        self.assertEqual(identity.get("version"), version + ".0")

    def test_windows_release_verifies_all_source_modules_and_notices(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        modules = {p.parent.name for pattern in ("*/hyperade_*/__init__.py", "adapters/*/hyperade_*/__init__.py")
                   for p in (ROOT / "packages").glob(pattern)}
        self.assertEqual(set(re.findall(r"'(hyperade_[a-z_]+)'", workflow)), modules)
        packager = (ROOT / "scripts/package-win.ps1").read_text(encoding="utf-8")
        for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
            self.assertIn(name, packager)
            self.assertIn(name, workflow)


class BundleBudgetTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.dist = self.root / "packages/web-ui/dist"
        (self.dist / ".vite").mkdir(parents=True)
        (self.dist / "index.html").write_text(
            '<script src="/entry.js"></script><link rel="stylesheet" href="/entry.css">', encoding="utf-8")
        graph = "_meshGraph-hash.js"
        self.manifest = {
            "index.html": {"file": "entry.js", "css": ["entry.css"], "imports": ["shared"]},
            "shared": {"file": "shared.js"},
            "src/views/TopologyView.tsx": {"file": "TopologyView.js", "imports": ["shared", "index.html"],
                                          "dynamicImports": ["unrelated"]},
            "src/MobileHome.tsx": {"file": "MobileHome.js", "imports": [graph, "index.html"]},
            "src/DesktopCloud.tsx": {"file": "DesktopCloud.js", "css": ["cloud.css"], "imports": [graph]},
            graph: {"name": "meshGraph", "file": "meshGraph-hash.js", "imports": ["shared"]},
            "unrelated": {"file": "unrelated.js"},
        }
        for chunk in self.manifest.values():
            for name in [chunk["file"], *chunk.get("css", [])]:
                (self.dist / name).write_text("90000" if name == "unrelated.js" else "1000", encoding="ascii")

    def check(self):
        (self.dist / ".vite/manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        output, findings = StringIO(), []
        # The asset contents declare exact compressed sizes for boundary tests.
        with patch.object(audit, "ROOT", self.root), redirect_stdout(output), \
                patch.object(audit.gzip, "compress", side_effect=lambda data, **_: bytes(int(data))):
            audit.check_bundle(findings)
        return findings, output.getvalue()

    def test_static_imports_and_shared_css_count_once_per_layout(self):
        findings, output = self.check()
        self.assertEqual(findings, [])
        for total in ("3,000", "4,000", "6,000", "7,000"):
            self.assertIn(f"(gzip): {total} bytes", output)
        self.assertNotIn("unrelated.js", output)

    def test_each_layout_enforces_strict_budget_including_css_and_shared_graph(self):
        for name, size, labels in (
                ("MobileHome.js", 56439, []),
                ("MobileHome.js", 56440, ["MobileHome"]),
                ("cloud.css", 55440, ["DesktopCloud"]),
                ("meshGraph-hash.js", 56440, ["MobileHome", "DesktopCloud"]),
                ("TopologyView.js", 58440, ["Default-route", "MobileHome", "DesktopCloud"])):
            with self.subTest(name=name, size=size):
                path = self.dist / name
                path.write_text(str(size), encoding="ascii")
                findings, _ = self.check()
                self.assertEqual(len(findings), len(labels), findings)
                for label, finding in zip(labels, findings):
                    self.assertIn(label, finding)
                path.write_text("1000", encoding="ascii")

    def test_missing_graph_is_not_a_smaller_budget(self):
        del self.manifest["_meshGraph-hash.js"]
        with self.assertRaisesRegex(ValueError, "meshGraph"):
            self.check()
