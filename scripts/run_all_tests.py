"""Run the HyperADE compliance smoke and unittest suites in stdlib-only processes."""

import argparse
import ast
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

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


COMMAND = [sys.executable, "-B", "-X", "utf8", "-S"]
MARKER = "__SHARD_STATS__ "


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def partition(suite, index, total):
    groups = {}
    units = []
    for test in cases(suite):
        cls = type(test)
        if any(hook in base.__dict__ for base in cls.__mro__ if base is not unittest.TestCase
               for hook in ("setUpClass", "tearDownClass")):
            groups.setdefault(cls, []).append(test)
        else:
            units.append([test])
    units.extend(groups.values())
    units.sort(key=lambda unit: unit[0].id())
    return unittest.TestSuite(test for unit in units[index::total] for test in unit)


def run_suite(name, *, repo=ROOT, file=None, index=0, total=1, smoke_only=False):
    loader = unittest.TestLoader()
    if smoke_only:
        suite = loader.loadTestsFromTestCase(EmbeddedHubSmoke)
    else:
        suite = loader.discover(str(repo / "packages" / name / "tests"), pattern=file or "test*.py")
        if name == "hub-gateway" and not file:
            suite.addTests(loader.loadTestsFromTestCase(EmbeddedHubSmoke))
    # A grouped class can leave an empty slice, but discovery itself must not be empty.
    discovered = suite.countTestCases()
    if total > 1:
        suite = partition(suite, index, total)
    result = unittest.TextTestRunner(verbosity=1, resultclass=Result).run(suite)
    print(f"{name}: {result.passed}/{result.testsRun} passed, "
          f"{len(result.skipped)} skipped, {len(result.expectedFailures)} expected failures")
    ok = discovered > 0 and result.wasSuccessful()
    print(MARKER + json.dumps({"ok": ok, "count": result.testsRun}), flush=True)
    return int(not ok)


def discover_suites(repo):
    packages = repo / "packages"
    return {path.parents[1].relative_to(packages).as_posix()
            for pattern in ("*/tests/test_*.py", "adapters/*/tests/test_*.py")
            for path in packages.glob(pattern) if path.is_file()}


def changed_files(repo, since):
    for command in (["diff", "--name-only", "--no-renames", "-z", "--end-of-options", since, "--"],
                    ["ls-files", "--others", "--exclude-standard", "-z"]):
        output = subprocess.check_output(["git", *command], cwd=repo)
        yield from filter(None, output.decode("utf-8", "surrogateescape").split("\0"))


def affected_suites(files):
    selected = set()
    for file in files:
        path = str(file).replace("\\", "/").removeprefix("./")
        if path.startswith(("docs/", "packages/web-ui/")) or ("/" not in path and path.endswith((".md", ".rst"))):
            continue
        owner = next((name for name in SUITES if path.startswith(f"packages/{name}/")), None)
        if not owner:
            return set(SUITES)
        selected.add(owner)
    pending = list(selected)
    while pending:
        changed = pending.pop()
        for name, deps in SUITES.items():
            if changed in deps and name not in selected:
                selected.add(name)
                pending.append(name)
    return selected


def timings_path(repo):
    temp = Path(tempfile.gettempdir()).resolve()
    if temp.is_relative_to(repo):
        return None
    key = hashlib.sha256(str(repo).encode("utf-8")).hexdigest()[:12]
    return temp / f"hyperade-test-timings-{key}.json"


def read_timings(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: row for key, row in data.items()
            if isinstance(row, dict) and type(row.get("ok")) is bool
            and type(row.get("wall")) in (int, float) and 0 <= row["wall"] <= sys.float_info.max}


def write_timings(path, data):
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as out:
            temp = Path(out.name)
            json.dump(data, out, sort_keys=True)
        os.replace(temp, path)
    except OSError as error:
        print(f"Warning: cannot save test timings: {error}", file=sys.stderr)
        if temp:
            with suppress(OSError):
                temp.unlink()


def inspect_file(name, path):
    source = path.read_bytes()
    tags = set()
    if name in ("git-ops", "git-diff") or any(s in path.name for s in ("checkpoint", "worktree", "git_")):
        tags.add("git_heavy")
    if name in ("hub-gateway", "node-agent") or any(s in source for s in (
        b"HTTPConnection", b"ThreadingHTTPServer", b"HTTPServer", b"HubServer", b"Gateway(",
    )):
        tags.add("http_heavy")
    if any(s in source for s in (
        b"build_portable", b"package_portable", b"build_modules", b"audit_compliance",
        b"package-win", b"build_node_pyz",
    )):
        tags.add("repo_scanner")
    count = 0
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            count += 1
        if not isinstance(node, ast.Call):
            continue
        func = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        if func in ("TemporaryDirectory", "mkdtemp"):
            names = (part.id if isinstance(part, ast.Name) else getattr(part, "attr", None)
                     for kw in node.keywords if kw.arg == "dir" for part in ast.walk(kw.value))
            if any(n in ("__file__", "_TEMP_PARENT", "ROOT", "PACKAGES") for n in names):
                tags.add("repo_mutator")
    return count, frozenset(tags)


@dataclass(frozen=True)
class Shard:
    name: str
    file: str | None
    index: int = 0
    total: int = 1
    tags: frozenset = frozenset()

    @property
    def smoke_only(self):
        return self.file is None

    @property
    def base(self):
        return f"{self.name}:{self.file or 'smoke'}"

    @property
    def key(self):
        return self.base if self.total == 1 else f"{self.base}:{self.index + 1}/{self.total}"


def plan(repo, selected, workers, timings, serial=False):
    for name in SUITES:
        if name not in selected:
            continue
        if serial:
            yield Shard(name, "test*.py")
        else:
            for path in sorted((repo / "packages" / name / "tests").glob("test*.py")):
                count, tags = inspect_file(name, path)
                wall = timings.get(f"{name}:{path.name}", {}).get("wall", 0)
                total = 1
                if name in ("git-ops", "git-diff", "hub-gateway") or count >= 25 or wall >= 35:
                    total = max(1, min(workers, count, max(2, math.ceil(count / 20))))
                for index in range(total):
                    yield Shard(name, path.name, index, total, tags)
        if name == "hub-gateway":
            yield Shard(name, None, tags=frozenset({"http_heavy"}))


def environment(repo, name=None):
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    if name:
        roots = (name, *SUITES[name])
        env["PYTHONPATH"] = os.pathsep.join(str(repo / "packages" / p) for p in roots)
    return env


def execute(repo, shard):
    command = [*COMMAND, str(Path(__file__).resolve()), "--repo", str(repo), "--suite", shard.name,
               "--shard-index", str(shard.index), "--shard-total", str(shard.total)]
    command.extend(["--smoke-only"] if shard.smoke_only else ["--file", shard.file])
    start = perf_counter()
    process = subprocess.run(command, cwd=repo / "packages" / shard.name, env=environment(repo, shard.name),
                             capture_output=True, encoding="utf-8", errors="replace")
    markers = [line[len(MARKER):] for line in process.stdout.splitlines() if line.startswith(MARKER)]
    try:
        stats = json.loads(markers[0]) if len(markers) == 1 else {}
    except ValueError:
        stats = {}
    count = stats.get("count") if isinstance(stats, dict) else None
    valid = type(count) is int and count >= 0
    ok = (process.returncode == 0 and valid and stats.get("ok") is True
          and (not shard.smoke_only or count == 1))
    return {"ok": ok, "count": count if valid else 0, "wall": round(perf_counter() - start, 3),
            "output": "" if ok else process.stdout + process.stderr}


def dispatch(repo, shards, timings, workers, max_git_workers, max_http_workers):
    def priority(shard):
        if shard.key in timings:
            row = timings[shard.key]
            return row["ok"], -row["wall"]
        row = timings.get(shard.base, {})
        return row.get("ok", True), -row.get("wall", 0) / shard.total

    pending = sorted(shards, key=priority)
    running = {}
    limits = {"git_heavy": max_git_workers, "http_heavy": max_http_workers}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while pending or running:
            writers = any("repo_mutator" in s.tags for s in pending)
            for shard in pending.copy():
                if len(running) == workers:
                    break
                tags = shard.tags
                active = running.values()
                if "repo_mutator" in tags and any("repo_scanner" in s.tags for s in active):
                    continue
                if "repo_scanner" in tags and ((writers and "repo_mutator" not in tags)
                                               or any("repo_mutator" in s.tags for s in active)):
                    continue
                if any(tag in tags and sum(tag in s.tags for s in active) >= cap for tag, cap in limits.items()):
                    continue
                pending.remove(shard)
                running[pool.submit(execute, repo, shard)] = shard
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                yield running.pop(future), future.result()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--affected", action="store_true")
    parser.add_argument("--since", default="HEAD")
    parser.add_argument("--changed-files", nargs="*")
    parser.add_argument("--serial", action="store_true")
    parser.add_argument("--workers", type=int, default=min(os.cpu_count() or 4, 6))
    parser.add_argument("--max-git-workers", type=int)
    parser.add_argument("--max-http-workers", type=int, default=2)
    parser.add_argument("--timings-file", type=Path)
    parser.add_argument("--no-timings", action="store_true")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--suite", choices=SUITES)
    parser.add_argument("--file")
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-total", type=int, default=1)
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    if not 0 <= args.shard_index < args.shard_total:
        parser.error("invalid shard index or total")
    if args.smoke_only and (args.suite != "hub-gateway" or args.file or args.shard_total != 1):
        parser.error("--smoke-only requires a single hub-gateway shard")
    if args.suite:
        return run_suite(args.suite, repo=repo, file=args.file, index=args.shard_index,
                         total=args.shard_total, smoke_only=args.smoke_only)
    workers = 1 if args.serial else args.workers
    if args.max_git_workers is None:
        args.max_git_workers = min(3, max(1, workers // 2))
    if min(workers, args.max_git_workers, args.max_http_workers) < 1:
        parser.error("worker limits must be positive")
    if workers > 15:
        parser.error("at most 15 concurrent workers are allowed")

    start = perf_counter()
    print("== compliance smoke ==", flush=True)
    audit = subprocess.run([*COMMAND, str(repo / "scripts/audit_compliance.py")], cwd=repo, env=environment(repo))
    discovered = discover_suites(repo)
    if discovered != SUITES.keys():
        print(f"Suite mismatch: unconfigured={sorted(discovered - SUITES.keys())}, "
              f"missing={sorted(SUITES.keys() - discovered)}", file=sys.stderr)
        return 1
    selected = set(SUITES)
    if args.affected:
        files = args.changed_files if args.changed_files is not None else changed_files(repo, args.since)
        selected = affected_suites(files)
    cache = None if args.no_timings else args.timings_file or timings_path(repo)
    timings = read_timings(cache) if cache else {}
    shards = plan(repo, selected, workers, timings, args.serial)
    suites = {name: {"ok": True, "count": 0} for name in SUITES if name in selected}
    results = {}
    history = {}
    for shard, stats in dispatch(repo, shards, timings, workers, args.max_git_workers, args.max_http_workers):
        output = stats.pop("output", "")
        if not stats["ok"]:
            print(f"FAILED: {shard.key}\n{output}", file=sys.stderr, flush=True)
        results[shard.key] = stats
        suite = suites[shard.name]
        suite["ok"] &= stats["ok"]
        suite["count"] += stats["count"]
        # Aggregate process times per file so estimates survive a change in worker count.
        row = history.setdefault(shard.base, {"ok": True, "wall": 0})
        row["ok"] &= stats["ok"]
        row["wall"] += stats["wall"]
        if shard.total > 1:
            history[shard.key] = {"ok": stats["ok"], "wall": stats["wall"]}
    if cache and history:
        write_timings(cache, timings | history)
    for name, suite in suites.items():
        suite["ok"] &= suite["count"] > 0
        print(f"{name}: {'OK' if suite['ok'] else 'FAILED'} ({suite['count']} tests)")
    passed = sum(s["ok"] for s in suites.values())
    count = sum(s["count"] for s in suites.values())
    elapsed = round(perf_counter() - start, 3)
    ok = passed == len(suites) and audit.returncode == 0
    if audit.returncode:
        print("Failed: compliance smoke", file=sys.stderr)
    print(f"{passed}/{len(suites)} suites passed, {count} tests in {elapsed:.2f}s")
    summary = json.dumps({"ok": ok, "compliance": audit.returncode == 0, "count": count,
                          "wall": elapsed, "suites": suites, "shards": results}, sort_keys=True)
    print(summary)
    if args.json_out:
        args.json_out.write_text(summary + "\n", encoding="utf-8")
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
