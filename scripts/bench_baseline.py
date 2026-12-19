"""Measure the offline Hub, search and Lite baselines; print one JSON document."""

import argparse
from contextlib import closing
import gzip
import json
from math import ceil
import os
from pathlib import Path
import platform
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from audit_compliance import EntryAssets
from build_modules import _atomic_write, _canon_path, _reject_protected_path, _reject_sensitive_path
from hyperade import add_package_paths
from package_portable import _read as open_regular, build_portable

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "packages/web-ui/dist"
DEMO = ROOT / "packages/hub-gateway/hyperade_hub_gateway/demo-web"
LITE_BUDGET = 2_621_440
SOFT_BUDGET = 61_440
EXPECTED = {"tasks": 1_000, "messages": 10_000}
QUERIES = ("checkpoint", "任务索引", "review 通过")
MESSAGES = (
    "Open workspace 打开工作区", "Workspace ready 工作区已就绪",
    "Build 任务索引", "Index complete 索引完成",
    "Save checkpoint 保存检查点", "Snapshot saved 快照已保存",
    "Run tests 执行测试", "Tests passed 测试通过",
    "Request review 请求复核", "Final review 通过",
)


def elapsed_ms(start):
    return (perf_counter() - start) * 1000


def measure_hub(root):
    add_package_paths()
    from hyperade_hub_gateway.gateway import Gateway
    from hyperade_state_store import StateStore, search, tasks

    # Demo skips the embedded agent, listeners, extensions and persistent store.
    # Include a real, freshly migrated store in the cold measurement explicitly.
    cold = root / "cold"
    start = perf_counter()
    with closing(StateStore(cold)), closing(Gateway(data_dir=cold, demo=True)):
        pass
    cold_ms = elapsed_ms(start)

    with closing(StateStore(root / "search")) as store:
        start = perf_counter()
        # Fix persisted task timestamps only, never the measurement clock.
        with patch.object(tasks, "time", lambda: 1_700_000_000.0), store.transaction() as db:
            for i in range(EXPECTED["tasks"]):
                tid = f"thread-{i:04d}"
                tasks.create(db, "local", "sample", tid)
                messages = [{"role": "assistant" if j % 2 else "user", "text": f"{text} #{i}:{j}"}
                            for j, text in enumerate(MESSAGES)]
                search.index_thread(db, "local", "sample", {"id": tid, "title": f"Task {i}", "messages": messages})
        index_ms = elapsed_ms(start)

        timings = []
        hits = 0
        with store.transaction() as db:
            version = db.execute("SELECT max(version) FROM schema_version").fetchone()[0]
            dataset = {
                "tasks": db.execute("SELECT count(*) FROM tasks").fetchone()[0],
                # The title is also indexed, but is not a conversation message.
                "messages": db.execute("SELECT count(*) FROM messages_index WHERE slot != 'meta'").fetchone()[0],
            }
            for _ in range(10):
                for query in QUERIES:
                    start = perf_counter()
                    results = search.query(db, query)
                    timings.append(elapsed_ms(start))
                    hits += len(results)
    return {
        "schema_version": version,
        "dataset": dataset,
        "hub_cold_start_ms": round(cold_ms, 3),
        "search_index_ms": round(index_ms, 3),
        "search_query_ms": {
            "queries": len(timings),
            "median_ms": round(median(timings), 3),
            "p95_ms": round(sorted(timings)[ceil(0.95 * len(timings)) - 1], 3),
            "total_hits": hits,
        },
    }


def entry_gzip_bytes(dist):
    """Count each initial JS/CSS asset once, not lazy routes or the demo page."""
    def read(path):
        # Use the packager's link and regular-file checks even for manifest-only builds.
        with open_regular(path) as stream:
            return stream.read()

    parser = EntryAssets()
    if (dist / "index.html").is_file():
        parser.feed(read(dist / "index.html").decode("utf-8-sig"))
        parser.close()
    refs = parser.refs
    for path in (dist / ".vite/manifest.json", dist / "manifest.json"):
        if not path.is_file():
            continue
        manifest = json.loads(read(path))
        pending = (["index.html"] if "index.html" in manifest else
                   [k for k, chunk in manifest.items() if isinstance(chunk, dict) and chunk.get("isEntry")])
        visited = set()
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            chunk = manifest[key]
            refs.add(chunk["file"])
            refs.update(chunk.get("css", []))
            pending.extend(chunk.get("imports", []))
        break

    assets = set()
    for ref in refs:
        url = urlsplit(ref or "")
        name = unquote(url.path).lstrip("/")
        if url.scheme or url.netloc or "\\" in name or ":" in name or ".." in Path(name).parts:
            raise ValueError("Non-local bundle entry")
        asset = dist / name
        if asset.suffix not in {".js", ".mjs", ".css"}:
            raise ValueError("Invalid bundle entry")
        assets.add(asset)
    if assets:
        return sum(len(gzip.compress(read(p), compresslevel=6, mtime=0)) for p in assets)
    return None


def measure_package(output, web_dist):
    if web_dist is not None:
        dist, mode = web_dist, "explicit"
    elif (DIST / "index.html").is_file():
        dist, mode = DIST, "dist"
    else:
        dist, mode = DEMO, "demo-web"
    build_portable(ROOT, output, web_dist=dist, archive="zip")
    size = (output / "HyperADE-portable.zip").stat().st_size
    entry, status = None, "skipped_no_dist"
    # A Vite manifest can describe the entry even without a packagable index.html.
    source = DIST if mode == "demo-web" else output / "web-dist"
    if source.is_dir():
        try:
            entry = entry_gzip_bytes(source)
            status = "ok" if entry is not None else "skipped_no_assets"
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            status = "invalid_entry"
            print("WARNING: cannot measure the Web UI entry", file=sys.stderr)
        if entry is not None and entry >= SOFT_BUDGET:
            status = "over_soft_budget"
            print(f"WARNING: entry gzip {entry} bytes reaches the {SOFT_BUDGET}-byte soft budget", file=sys.stderr)
    return {
        "initial_bundle_gzip_bytes": entry,
        "status": status,
        "soft_budget_bytes": SOFT_BUDGET,
        "within_soft_budget": entry < SOFT_BUDGET if entry is not None else None,
        "lite_zip_bytes": size,
        "web_dist_mode": mode,
        "budget_bytes": LITE_BUDGET,
        "within_budget": size < LITE_BUDGET,
    }


def _validate_out(path: Path) -> None:
    from hyperade_artifact_sandbox.policy import sensitive_segment
    _reject_protected_path(path, "--out")
    _reject_sensitive_path(path, "--out")
    for candidate in (Path(os.path.abspath(os.fspath(path))), Path(_canon_path(path))):
        for part in candidate.parts:
            folded = part.casefold()
            if folded in {".git", ".ssh", ".gnupg", ".hyperade-private"}:
                raise ValueError(f"--out must not target protected directory segment: {part!r}")
        name = candidate.name.casefold()
        if (name in {"automations-secrets.json", "stt.json", "peers.json", "workspaces.json",
                     "setup.json", "nodes.json"} or sensitive_segment(candidate.name)
                or name.startswith("state.db") or name.endswith((".token", ".pfx", ".sqlite", ".db", ".db-wal", ".db-shm"))):
            raise ValueError(f"--out must not target a sensitive file: {candidate.name!r}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Enforce Lite size, dataset counts and nonzero hits")
    parser.add_argument("--out", type=Path, help="Also write the report to this file")
    parser.add_argument("--web-dist", type=Path, help="Prebuilt Web UI directory containing index.html")
    args = parser.parse_args(argv)
    if args.out is not None:
        try:
            _validate_out(args.out)
        except (ValueError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    report = {"python_version": platform.python_version(), "platform": sys.platform}
    try:
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            home = root / "home"
            home.mkdir()
            isolated = dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME",
                                      "XDG_CONFIG_HOME"), str(home))
            with patch.dict(os.environ, isolated, HYPERADE_EXT_DIRS="", HYPERADE_EPHEMERAL_ENDPOINT=""):
                report.update(measure_hub(root))
            report.update(measure_package(root / "lite", args.web_dist))
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    data = json.dumps(report, indent=2) + "\n"
    if args.out is not None:
        try:
            _validate_out(args.out)
            _atomic_write(args.out, data.encode("utf-8"))
        except (ValueError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    sys.stdout.write(data)
    return int(args.check and (not report["within_budget"] or report["dataset"] != EXPECTED
                               or report["search_query_ms"]["total_hits"] == 0))


if __name__ == "__main__":
    raise SystemExit(main())
