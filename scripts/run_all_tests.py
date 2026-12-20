"""Run the HyperADE compliance smoke and unittest suites in stdlib-only processes."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ROOT / "packages"
NODE_CORE = ("protocol", "loopback-auth", "mesh-auth", "drop-v2", "artifact-sandbox", "adapters/base")
NODE_DX = ("git-diff", "git-ops", "ops-dx")
HUB_DX = (*NODE_DX, "notify", "qr-svg", "ephemeral-worker", "state-store")
ADAPTERS = ("adapters/acp", "adapters/agy-acp", "adapters/claude-code", "adapters/codex",
            "adapters/dsh", "adapters/pi-rpc")
ADAPTER_FIXTURES = ("adapters/base/tests",)
SUITES = {
    "protocol": (), "loopback-auth": (), "mesh-auth": (), "drop-v2": (),
    "artifact-sandbox": (), "adapters/base": (),
    "adapters/acp": ("adapters/base", "protocol", "drop-v2", "ops-dx", *ADAPTER_FIXTURES),
    "adapters/agy-acp": ("adapters/base", "adapters/acp", "protocol", "drop-v2", "ops-dx"),
    "adapters/claude-code": ("adapters/base",),
    "adapters/codex": ("adapters/base",),
    "adapters/dsh": ("adapters/base", "drop-v2", "protocol", *ADAPTER_FIXTURES),
    "adapters/pi-rpc": ("adapters/base", "drop-v2", "protocol", *ADAPTER_FIXTURES),
    "node-agent": (*NODE_CORE, *NODE_DX, *ADAPTERS, *ADAPTER_FIXTURES, *(p + "/tests" for p in ADAPTERS)),
    "hub-gateway": (*NODE_CORE, *HUB_DX, "node-agent", *ADAPTERS, *ADAPTER_FIXTURES),
    "notify": (),
    "ephemeral-worker": (),
    "git-diff": (),
    "git-ops": ("git-diff",),
    "state-store": (),
    "qr-svg": (),
    "ops-dx": (*NODE_CORE, *HUB_DX, "node-agent", "hub-gateway", *ADAPTERS),
    "mcp-server": ("protocol", "loopback-auth", "drop-v2", "artifact-sandbox"),
}


class Result(unittest.TextTestResult):
    passed = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1


class EmbeddedHubSmoke(unittest.TestCase):
    def test_real_node_app_handles_local_drop_listing(self):
        import json

        from hyperade_hub_gateway.gateway import Gateway
        from hyperade_hub_gateway.local import EmbeddedNode
        from hyperade_node_agent import NodeApp

        # Use isolated state and no server or adapter CLI processes.
        with TemporaryDirectory() as folder:
            hub = Gateway(data_dir=folder)
            try:
                self.assertIsInstance(hub.local, EmbeddedNode)
                self.assertIsInstance(hub.local.app, NodeApp)
                node, path = hub.route_node("GET", f"/api/nodes/{hub.local_id}/drop/recent", "")
                self.assertIs(node, hub.local)
                status, _, body = node.request("GET", path, {}, None)
                self.assertEqual((status, json.loads(body)), (200, {"files": [], "truncated": False}))
            finally:
                hub.close()


def run_suite(name):
    suite = unittest.defaultTestLoader.discover(str(PACKAGES / name / "tests"))
    if name == "hub-gateway":
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(EmbeddedHubSmoke))
    result = unittest.TextTestRunner(verbosity=1, resultclass=Result).run(suite)
    print(f"{name}: {result.passed}/{result.testsRun} passed, "
          f"{len(result.skipped)} skipped, {len(result.expectedFailures)} expected failures", flush=True)
    return 0 if result.testsRun and result.wasSuccessful() else 1


def main():
    discovered = {
        folder.parent.relative_to(PACKAGES).as_posix()
        for pattern in ("*/tests", "adapters/*/tests")
        for folder in PACKAGES.glob(pattern) if folder.is_dir() and any(folder.glob("test_*.py"))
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
    base_env = os.environ.copy()
    base_env.pop("PYTHONHOME", None)
    base_env.pop("PYTHONPATH", None)
    base_env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    command = [sys.executable, "-B", "-X", "utf8", "-S"]
    print("\n== compliance smoke ==", flush=True)
    compliance = subprocess.run([*command, str(ROOT / "scripts/audit_compliance.py")], cwd=ROOT, env=base_env)
    for name, deps in SUITES.items():
        env = base_env.copy()
        env["PYTHONPATH"] = os.pathsep.join(str(PACKAGES / p) for p in (name, *deps))
        before = perf_counter()
        print(f"\n== {name} ==", flush=True)
        # -S keeps preinstalled site-packages out of the test process.
        result = subprocess.run(
            [*command, __file__, "--suite", name],
            cwd=PACKAGES / name, env=env,
        )
        status = "FAILED" if result.returncode else "OK"
        print(f"{name}: {status} ({perf_counter() - before:.2f}s)", flush=True)
        if result.returncode:
            failed.append(name)
    print(f"\n{len(SUITES) - len(failed)}/{len(SUITES)} suites passed in {perf_counter() - start:.2f}s")
    if failed:
        print("Failed suites: " + ", ".join(failed), file=sys.stderr)
    if compliance.returncode:
        print("Failed: compliance smoke", file=sys.stderr)
    return int(bool(failed) or compliance.returncode != 0)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--suite" and sys.argv[2] in SUITES:
        raise SystemExit(run_suite(sys.argv[2]))
    if len(sys.argv) != 1:
        raise SystemExit("Usage: run_all_tests.py")
    raise SystemExit(main())
