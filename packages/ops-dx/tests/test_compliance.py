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


class WebI18nTests(unittest.TestCase):
    def test_cjk_in_code_strings_html_and_manifest_is_reported(self):
        fixtures = {
            "src/View.tsx": 'const notice = "https://example.test/中文";\nconst other = "/* 中文 */";',
            "index.html": "<!-- 注释 -->\n<p>中文</p>",
            "public/manifest.webmanifest": '{"name":"HyperADE 中文"}',
        }
        for name, code in fixtures.items():
            with self.subTest(name=name):
                findings = []
                audit.check_web_cjk(audit.WEB / name, code, findings)
                self.assertEqual(len(findings), 2 if name.endswith(".tsx") else 1)

    def test_comments_chinese_dictionaries_and_exact_endonym_are_exempt(self):
        findings = []
        audit.check_web_cjk(audit.WEB / "src/example.tsx", "// 注释\nconst x = 1; /* 注释 */", findings)
        audit.check_web_cjk(audit.WEB / "index.html", "<!-- 注释 -->", findings)
        audit.check_web_cjk(audit.I18N / "en.ts", "'settings.languageZhCN': '简体中文',", findings)
        for path in ("zh-CN.ts", "scopes/drop.zh-CN.ts"):
            audit.check_web_cjk(audit.I18N / path, "'label': '中文',", findings)
        self.assertEqual(findings, [])
        audit.check_web_cjk(audit.I18N / "en.ts", "'settings.languageZhCN': '切换至简体中文',", findings)
        self.assertEqual(len(findings), 1)

    def test_missing_keys_and_placeholder_mismatch_in_scoped_pair(self):
        dictionaries = {
            audit.I18N / "en.ts": "const en = {\n 'x.a': 'Hello {name}',\n};",
            audit.I18N / "zh-CN.ts": "export const zhCN = {\n 'x.a': '你好 {name}{name}',\n};",
            audit.I18N / "scopes/drop.en.ts": "const en = {\n 'x.a': 'Hello {name}',\n 'x.b': 'Bye',\n};",
            audit.I18N / "scopes/drop.zh-CN.ts": "export const zhCN = {\n 'x.a': '你好 {user}',\n};",
        }
        findings = []
        audit.check_i18n_parity(dictionaries, findings)
        self.assertEqual(len(findings), 2)
        self.assertIn("missing i18n key x.b", findings[0])
        self.assertIn("placeholder mismatch for x.a", findings[1])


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
        self.assertEqual({version, hub_version, node_version, shell_version}, {"0.4.1"})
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
