"""Contracts for isolated unittest discovery, scheduling and reporting."""

import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from threading import Event, Lock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("run_all_tests", ROOT / "scripts/run_all_tests.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class RunnerTests(unittest.TestCase):
    def test_exports_and_suite_inventory(self):
        for name in ("ROOT", "PACKAGES", "NODE_CORE", "NODE_DX", "HUB_DX", "ADAPTERS",
                     "ADAPTER_FIXTURES", "SUITES", "Result", "EmbeddedHubSmoke", "run_suite", "main"):
            self.assertTrue(hasattr(runner, name), name)
        self.assertEqual(runner.PACKAGES, ROOT / "packages")
        self.assertEqual(len(runner.SUITES), 22)
        self.assertEqual(runner.discover_suites(ROOT), runner.SUITES.keys())
        self.assertEqual(unittest.TestLoader().loadTestsFromTestCase(runner.EmbeddedHubSmoke).countTestCases(), 1)

    def test_affected_reverse_closure_and_fallback(self):
        affected = runner.affected_suites
        self.assertEqual(affected(["docs/guide.md", "README.md", "packages/web-ui/src/app.ts"]), set())
        self.assertEqual(affected(["packages/mcp-server/tests/test_room_tools.py"]), {"mcp-server"})
        suites = affected(["packages/git-diff/file.py"])
        self.assertTrue({"git-diff", "git-ops", "node-agent", "hub-gateway", "adapters/agy-acp"} <= suites)
        self.assertNotIn("protocol", suites)
        self.assertIn("adapters/agy-acp", affected(["packages/adapters/acp/file.py"]))
        for path in ("scripts/check.py", ".github/workflows/ci.yml", "pyproject.toml", "packages/new/x", "config"):
            self.assertEqual(affected([path]), set(runner.SUITES), path)

    def test_changed_files_include_untracked_and_preserve_newlines(self):
        outputs = [b"docs/two\nlines.md\0", b"packages/mcp-server/new.py\0"]
        with patch.object(runner.subprocess, "check_output", side_effect=outputs) as git:
            files = list(runner.changed_files(ROOT, "HEAD"))
        self.assertEqual(files, ["docs/two\nlines.md", "packages/mcp-server/new.py"])
        self.assertEqual(git.call_args_list[0].args[0][-3:], ["--end-of-options", "HEAD", "--"])
        self.assertIn("--exclude-standard", git.call_args_list[1].args[0])

    def test_partition_preserves_class_fixtures_and_every_case(self):
        class Shared(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                pass

            def test_a(self):
                pass

            def test_b(self):
                pass

        class Independent(unittest.TestCase):
            test_a = Shared.test_a
            test_b = Shared.test_b

        loader = unittest.TestLoader()
        suite = unittest.TestSuite(loader.loadTestsFromTestCase(cls) for cls in (Shared, Independent))
        parts = [list(runner.partition(suite, i, 2)) for i in range(2)]
        self.assertCountEqual([case.id() for part in parts for case in part],
                              [case.id() for case in runner.cases(suite)])
        self.assertEqual(sorted(sum(isinstance(t, Shared) for t in p) for p in parts), [0, 2])
        self.assertEqual([sum(isinstance(t, Independent) for t in p) for p in parts], [1, 1])

    def test_file_tags_and_adaptive_plan(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            for name in ("hub-gateway", "protocol"):
                tests = repo / "packages" / name / "tests"
                tests.mkdir(parents=True)
                path = tests / "test_checkpoint.py"
                path.write_text("def test_one():\n    tempfile.TemporaryDirectory(dir=Path(__file__).parent)\n"
                                "def test_two():\n    build_modules()\n", encoding="utf-8")
            self.assertEqual(runner.inspect_file("protocol", path),
                             (2, {"repo_mutator", "repo_scanner", "git_heavy"}))
            path.write_text("mkdtemp(dir=_TEMP_PARENT)\n", encoding="utf-8")
            self.assertIn("repo_mutator", runner.inspect_file("protocol", path)[1])
            path.write_text("def test_a(): pass\ndef test_b(): pass\n", encoding="utf-8")
            history = {"protocol:test_checkpoint.py": {"ok": True, "wall": 35}}
            shards = list(runner.plan(repo, {"hub-gateway", "protocol"}, 4, history))
            self.assertEqual([s.key for s in shards if s.smoke_only], ["hub-gateway:smoke"])
            self.assertTrue(all("http_heavy" in s.tags for s in shards if s.name == "hub-gateway"))
            self.assertEqual([s.index for s in shards if s.name == "protocol"], [0, 1])
            self.assertEqual(len([s for s in shards if s.file and s.name == "hub-gateway"]), 2)

    def test_ops_dx_resource_tags(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test_example.py"
            for source, tag in (
                ('"package-win.ps1"', "repo_scanner"),
                ("build_node_pyz()", "repo_scanner"),
                ("HTTPConnection()", "http_heavy"),
                ("Gateway()", "http_heavy"),
            ):
                with self.subTest(source=source):
                    path.write_text(source, encoding="utf-8")
                    self.assertEqual(runner.inspect_file("ops-dx", path)[1], {tag})

    def test_hub_smoke_runs_once_in_direct_and_split_modes(self):
        def discover(*args, **kwargs):
            return unittest.TestSuite([unittest.FunctionTestCase(lambda: None)])

        with patch.object(unittest.TestLoader, "discover", discover), \
                patch.object(runner.EmbeddedHubSmoke, "test_real_node_app_handles_local_drop_listing", lambda self: None):
            for options, count in (({}, 2), ({"file": "test*.py"}, 1), ({"smoke_only": True}, 1)):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                    self.assertEqual(runner.run_suite("hub-gateway", **options), 0)
                markers = [line for line in out.getvalue().splitlines() if line.startswith(runner.MARKER)]
                self.assertEqual(len(markers), 1)
                self.assertEqual(json.loads(markers[0][len(runner.MARKER):]), {"ok": True, "count": count})

    def test_dispatch_exclusion_and_independent_caps(self):
        tags = ["repo_scanner", "repo_mutator", "git_heavy", "git_heavy"] + ["http_heavy"] * 3
        shards = [runner.Shard("protocol", str(i), tags=frozenset({tag})) for i, tag in enumerate(tags)]
        lock, ready = Lock(), Event()
        active, snapshots = [], []

        def execute(repo, shard):
            tag, = shard.tags
            with lock:
                active.append(tag)
                snapshots.append(active.copy())
                if len(active) == 4:
                    ready.set()
            self.assertTrue(ready.wait(5))
            with lock:
                active.remove(tag)

        with patch.object(runner, "execute", execute):
            done = list(runner.dispatch(ROOT, shards, {}, workers=6, max_git_workers=1, max_http_workers=2))
        self.assertCountEqual([shard for shard, _ in done], shards)
        self.assertIn("repo_mutator", snapshots[3])
        for snapshot in snapshots:
            self.assertFalse({"repo_mutator", "repo_scanner"} <= set(snapshot))
            self.assertLessEqual(snapshot.count("git_heavy"), 1)
            self.assertLessEqual(snapshot.count("http_heavy"), 2)

    def test_dispatch_prefers_failures_then_longer_files(self):
        shards = [runner.Shard("protocol", file) for file in ("short", "long", "failed")]
        history = {s.base: {"ok": ok, "wall": wall} for s, ok, wall in zip(shards, (True, True, False), (2, 5, 1))}
        with patch.object(runner, "execute", return_value=None):
            done = list(runner.dispatch(ROOT, shards, history, 1, 1, 1))
        self.assertEqual([s.file for s, _ in done], ["failed", "long", "short"])

    def test_timings_path_skips_repo_temp(self):
        with patch.object(tempfile, "gettempdir", return_value=str(ROOT / "tmp")):
            self.assertIsNone(runner.timings_path(ROOT))

    def test_timings_are_optional_and_atomic(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(runner.timings_path(Path(folder).resolve()).parent, Path(tempfile.gettempdir()).resolve())
            cache = Path(folder) / "cache.json"
            self.assertEqual(runner.read_timings(cache), {})
            for invalid in ("{", "[]", '{"x": null}', '{"x": {"ok": true, "wall": "bad"}}'):
                cache.write_text(invalid, encoding="utf-8")
                self.assertEqual(runner.read_timings(cache), {})
            data = {"test": {"ok": True, "wall": 1.5}}
            runner.write_timings(cache, data)
            with patch.object(os, "replace", side_effect=OSError("busy")), redirect_stderr(StringIO()) as err:
                runner.write_timings(cache, {})
            self.assertIn("busy", err.getvalue())
            self.assertEqual(runner.read_timings(cache), data)
            self.assertEqual(list(cache.parent.iterdir()), [cache])

    def test_worker_and_compliance_fail_closed(self):
        good = runner.MARKER + '{"ok": true, "count": 1}'
        argv = ["--affected", "--changed-files", "packages/mcp-server/file.py", "--serial", "--no-timings"]
        for audit, code, stdout, expected in (
                (0, 0, good, 0), (1, 0, good, 1), (0, 1, good, 1), (0, 0, "", 1),
                (0, 0, runner.MARKER + "{", 1), (0, 0, good.replace("true", "false"), 1),
                (0, 0, good.replace("1", "0"), 1)):
            processes = [CompletedProcess([], audit), CompletedProcess([], code, stdout, "")]
            with self.subTest(audit=audit, code=code, stdout=stdout), \
                    patch.object(runner.subprocess, "run", side_effect=processes) as run, \
                    redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                self.assertEqual(runner.main(argv), expected)
                self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["ok"], not expected)
                compliance, worker = run.call_args_list
                self.assertIn("-S", compliance.args[0])
                self.assertNotIn("PYTHONPATH", compliance.kwargs["env"])
                self.assertNotIn("PYTHONHOME", worker.kwargs["env"])
                self.assertEqual(worker.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
                self.assertEqual(worker.kwargs["env"]["PYTHONNOUSERSITE"], "1")


if __name__ == "__main__":
    unittest.main()
