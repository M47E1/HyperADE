"""Run each HyperADE unittest suite in its own stdlib-only process."""

import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter
import unittest

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
NODE_CORE = ("protocol", "mesh-auth", "drop-v2", "artifact-sandbox", "adapters/base")
SUITES = {
    "protocol": (), "loopback-auth": (), "mesh-auth": (), "drop-v2": (),
    "artifact-sandbox": (), "adapters/base": (),
    "adapters/agy-acp": ("adapters/base",),
    "adapters/claude-code": ("adapters/base",),
    "adapters/codex": ("adapters/base",),
    "node-agent": NODE_CORE,
    "hub-gateway": (*NODE_CORE, "loopback-auth"),
}


class Result(unittest.TextTestResult):
    passed = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1


def run_suite(name):
    suite = unittest.defaultTestLoader.discover(str(PACKAGES / name / "tests"))
    result = unittest.TextTestRunner(verbosity=1, resultclass=Result).run(suite)
    print(f"{name}: {result.passed}/{result.testsRun} passed, "
          f"{len(result.skipped)} skipped, {len(result.expectedFailures)} expected failures", flush=True)
    return 0 if result.testsRun and result.wasSuccessful() else 1


def main():
    discovered = {
        folder.parent.relative_to(PACKAGES).as_posix()
        for pattern in ("*/tests", "adapters/*/tests")
        for folder in PACKAGES.glob(pattern) if folder.is_dir()
    }
    # Never silently omit new suites or guess their import roots.
    if discovered != SUITES.keys():
        for name in sorted(discovered - SUITES.keys()):
            print(f"{name}: missing explicit suite import configuration", file=sys.stderr)
        for name in sorted(SUITES.keys() - discovered):
            print(f"{name}: tests directory is missing", file=sys.stderr)
        return 1
    failed = []
    start = perf_counter()
    for name, deps in SUITES.items():
        env = os.environ.copy()
        env.pop("PYTHONHOME", None)
        env["PYTHONPATH"] = os.pathsep.join(str(PACKAGES / p) for p in (name, *deps))
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        before = perf_counter()
        print(f"\n== {name} ==", flush=True)
        # -S keeps preinstalled site-packages out of the test process.
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-S", __file__, "--suite", name],
            cwd=PACKAGES / name, env=env,
        )
        status = "FAILED" if result.returncode else "OK"
        print(f"{name}: {status} ({perf_counter() - before:.2f}s)", flush=True)
        if result.returncode:
            failed.append(name)
    print(f"\n{len(SUITES) - len(failed)}/{len(SUITES)} suites passed in {perf_counter() - start:.2f}s")
    if failed:
        print("Failed suites: " + ", ".join(failed), file=sys.stderr)
    return int(bool(failed))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--suite" and sys.argv[2] in SUITES:
        raise SystemExit(run_suite(sys.argv[2]))
    if len(sys.argv) != 1:
        raise SystemExit("Usage: run_all_tests.py")
    raise SystemExit(main())
