"""Exercise the release budget using an isolated synthetic Vite build."""

import ast
import importlib.util
import json
import os
import re
import sys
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
        with patch.object(sys, "path", [str(ROOT / "packages/mcp-server"), *sys.path]):
            import hyperade_mcp_server
            from hyperade_mcp_server.server import SERVER_VERSION

        project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version = "([^"]+)"$', project, re.M)[1]
        shell = ROOT / "packages/desktop-shell-win"
        shell_version = ElementTree.parse(shell / "HyperADEShell.csproj").findtext("PropertyGroup/Version")
        identity = ElementTree.parse(shell / "app.manifest").find("{*}assemblyIdentity")
        self.assertEqual({version, hub_version, node_version, shell_version}, {"1.4.0"})
        self.assertEqual(hyperade_mcp_server.__version__, "1.4.0")
        self.assertEqual(SERVER_VERSION, "1.4.0")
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
            "src/DesktopBoard.tsx": {"file": "DesktopBoard.js", "css": ["board.css"]},
            "src/MobileHome.tsx": {"file": "MobileHome.js", "imports": [graph, "index.html"]},
            "src/DesktopCloud.tsx": {"file": "DesktopCloud.js", "css": ["cloud.css"], "imports": [graph]},
            "src/i18n/zh-CN.ts": {"file": "zh-CN.js"},
            graph: {"name": "meshGraph", "file": "meshGraph-hash.js", "imports": ["shared"]},
            "unrelated": {"file": "unrelated.js"},
        }
        for locale in ("en", "zh-CN"):
            for scope in ("shell", "board", "mesh"):
                self.manifest[f"src/i18n/{scope}/{locale}.ts"] = {"file": f"{scope}-{locale}.js"}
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
        for total in ("3,000", "4,000", "8,000", "9,000", "10,000"):
            self.assertIn(f"(gzip): {total} bytes", output)
        self.assertNotIn("unrelated.js", output)

    def test_each_layout_enforces_strict_budget_including_css_and_shared_graph(self):
        views = [
            ("en DesktopBoard", 8000), ("en MobileHome + meshGraph", 8000),
            ("en DesktopCloud + meshGraph", 9000), ("zh-CN DesktopBoard", 9000),
            ("zh-CN MobileHome + meshGraph", 9000), ("zh-CN DesktopCloud + meshGraph", 10000),
        ]
        routes = [("Entry+Default-route (TopologyView)", 4000), *views]
        mobile = [views[1], views[4]]
        boundaries = [
            ("MobileHome.js", 53440, mobile),
            ("cloud.css", 52440, [views[2], views[5]]),
            ("board-en.js", 54440, [views[0]]),
            ("zh-CN.js", 53440, views[3:]),
            ("meshGraph-hash.js", 54440, [*views[1:3], *views[4:]]),
            ("TopologyView.js", 58440, routes),
            ("entry.js", 59440, [("Entry-only", 3000), *routes]),
        ]
        cases = [("MobileHome.js", 53439, mobile), *boundaries, ("MobileHome.js", 68799, mobile)]
        cases.extend((name, size + 15360, layouts) for name, size, layouts in boundaries)
        for name, size, layouts in cases:
            with self.subTest(name=name, size=size):
                path = self.dist / name
                path.write_text(str(size), encoding="ascii")
                findings, output = self.check()
                path.write_text("1000", encoding="ascii")
                warnings, blocked = [], []
                for label, base in layouts:
                    total = base - 1000 + size
                    bundle = f"packages/web-ui/dist/index.html: {label} bundle ({total:,} bytes)"
                    if total >= 76800:
                        blocked.append(f"{bundle} must be < 76,800 gzip bytes")
                    elif total >= 61440:
                        warnings.append(f"WARN: {bundle} exceeds 61,440 soft target (hard budget < 76,800 gzip bytes)")
                self.assertEqual(findings, blocked)
                self.assertEqual([line for line in output.splitlines() if line.startswith("WARN:")], warnings)
                if not warnings:
                    self.assertNotIn("WARN:", output)

    def test_missing_graph_is_not_a_smaller_budget(self):
        del self.manifest["_meshGraph-hash.js"]
        with self.assertRaisesRegex(ValueError, "meshGraph"):
            self.check()

    def test_missing_chinese_core_is_not_a_smaller_budget(self):
        del self.manifest["src/i18n/zh-CN.ts"]
        with self.assertRaisesRegex(ValueError, "zh-CN"):
            self.check()


class ModuleUiTests(unittest.TestCase):
    def test_module_stylesheet_rejects_left_accents_only(self):
        with TemporaryDirectory() as folder:
            path = Path("modules/sample/ui/style.css")
            css = Path(folder) / path
            css.parent.mkdir(parents=True)
            for rule, blocked in (
                ("border-left: 3px solid red", True),
                ("border-inline-start: 3px solid red", True),
                ("box-shadow: inset 3px 0 0 red", True),
                ("position: absolute; left: 0; width: 3px; background: red", True),
                ("background: white; border: 1px solid gray; padding-left: 8px", False),
            ):
                with self.subTest(rule=rule):
                    css.write_text(f"/* card */\n.card {{ {rule}; }}", encoding="utf-8")
                    findings = []
                    audit.check_text(path, css.read_text(encoding="utf-8"), findings)
                    self.assertEqual(findings, [f"{path}:2: left accent border/bar"] if blocked else [])

    def test_module_ui_scope_and_nested_sources(self):
        for ext in ("js", "mjs", "cjs", "ts", "tsx", "jsx", "html", "htm", "CSS"):
            with self.subTest(ext=ext):
                path = Path(f"modules/sample/ui/views/card.{ext}")
                findings = []
                audit.check_text(path, 'style = {borderLeft: "2px solid red"}', findings)
                self.assertEqual(findings, [f"{path}:1: left accent border/bar"])
        for path in ("modules/sample/example.css", "modules/sample/ui/README.md", "modules/sample/test/ui/card.js"):
            findings = []
            audit.check_text(Path(path), "border-left: 2px solid red", findings)
            self.assertEqual(findings, [])


class ZeroIntrusionTests(unittest.TestCase):
    def scan(self, rel_path: str, content: str) -> list[str]:
        findings: list[str] = []
        audit.check_zero_intrusion(Path(rel_path), content, findings)
        return findings

    def test_blocks_intrusive_patterns(self):
        cases = (
            ("packages/core/loader.py", 'from pathlib import Path\np = Path.home() / ".claude/projects"\n', "ZI_AGENT_HOME"),
            ("packages/core/loader.py", 'import os\np = os.path.expanduser("~/.codex/config.toml")\n', "ZI_AGENT_HOME"),
            ("packages/core/db.py", 'import sqlite3\nsqlite3.connect("state_1.sqlite3")\n', "ZI_SENSITIVE_STATE"),
            ("packages/core/auth.py", 'from pathlib import Path\np = Path.home() / ".codex" / "auth.json"\n', "ZI_SENSITIVE_STATE"),
            ("packages/core/inject.py", 'import os\nos.environ["LD_PRELOAD"] = "/tmp/libevil.so"\n', "ZI_DYLIB_INJECT"),
            ("packages/core/inject_mac.py", 'import subprocess\nsubprocess.run(["ls"], env={"DYLD_INSERT_LIBRARIES": "/tmp/a.dylib"})\n', "ZI_DYLIB_INJECT"),
            ("packages/core/shim.py", 'import os\nos.environ["PATH"] = "/tmp/shim:" + os.environ["PATH"]\n', "ZI_PATH_SHIM"),
            ("scripts/bootstrap.sh", '#!/usr/bin/env bash\nexport PATH="/tmp/hyperade-shim:$PATH"\n', "ZI_PATH_SHIM"),
            ("scripts/bootstrap.ps1", '$env:PATH = "C:\\shim;$env:PATH"\n', "ZI_PATH_SHIM"),
            ("packages/core/hooks.py", 'from pathlib import Path\n(Path(".git/hooks/pre-commit")).write_text("#!/bin/sh\\n")\n', "ZI_GIT_HOOK_WRITE"),
            ("scripts/install.sh", 'echo "exit 0" > .git/hooks/post-checkout\n', "ZI_GIT_HOOK_WRITE"),
        )
        for rel_path, code, rule_id in cases:
            with self.subTest(rel_path=rel_path, rule_id=rule_id):
                findings = self.scan(rel_path, code)
                self.assertTrue(any(f"[{rule_id}]" in item for item in findings), findings)

    def test_exempts_self_docs_denylists_and_configs(self):
        cases = (
            ("scripts/audit_compliance.py", 'PATTERN = "LD_PRELOAD|~/.claude|.git/hooks/"\n'),
            ("AGENTS.md", "No ~/.claude, state_*.sqlite*, LD_PRELOAD, or .git/hooks/.\n"),
            ("docs/architecture.md", "Blocks state_5.sqlite* and DYLD_INSERT_LIBRARIES.\n"),
            (".gitignore", "state_5.sqlite*\n"),
            ("packages/artifact-sandbox/hyperade_artifact_sandbox/policy.py",
             '_PRIVATE = frozenset({".git", ".claude"})\n'
             'def check(name):\n    return name.startswith(("state_5.sqlite",))\n'),
            ("packages/artifact-sandbox/tests/test_artifact_sandbox.py",
             'SAMPLES = ("state_5.sqlite", "state_5.sqlite-wal")\n'),
            ("packages/adapters/base/hyperade_adapter_base/workspaces.py",
             '_SENSITIVE = {".codex", ".claude"}\n'),
            (".github/workflows/release.yml", 'exclude: state_5.sqlite*\n'),
            ("scripts/package-win.ps1", '$ex = "state_5.sqlite*"\n'),
        )
        for rel_path, content in cases:
            with self.subTest(rel_path=rel_path):
                self.assertEqual(self.scan(rel_path, content), [])

    def test_sandbox_and_legacy_allowlist_still_block_real_intrusion(self):
        findings = self.scan(
            "packages/artifact-sandbox/hyperade_artifact_sandbox/runner.py",
            'import os\nos.environ["LD_PRELOAD"] = "/tmp/x.so"\n',
        )
        self.assertTrue(any("[ZI_DYLIB_INJECT]" in item for item in findings), findings)

        self.assertEqual(
            self.scan(
                "packages/adapters/claude-code/hyperade_adapter_claude_code/__init__.py",
                'from pathlib import Path\np = Path.home() / ".claude/projects"\n',
            ),
            [],
        )
        self.assertTrue(any(
            "[ZI_AGENT_HOME_WRITE]" in item for item in self.scan(
                "packages/adapters/claude-code/hyperade_adapter_claude_code/__init__.py",
                'from pathlib import Path\n(Path.home() / ".claude/projects/x.jsonl").write_text("{}")\n',
            )
        ))
        self.assertTrue(any(
            "[ZI_SENSITIVE_STATE]" in item for item in self.scan(
                "packages/adapters/codex/hyperade_adapter_codex/adapter.py",
                'from pathlib import Path\np = Path.home() / ".codex" / "auth.json"\n',
            )
        ))
        self.assertTrue(any(
            "[ZI_SENSITIVE_STATE]" in item for item in self.scan(
                "packages/adapters/codex/hyperade_adapter_codex/adapter.py",
                'from pathlib import Path\np = Path.home() / ".codex" / "state_5.sqlite"\n',
            )
        ))
