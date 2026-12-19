"""Verify trusted HyperADE release candidates in fresh directories (imports execute bundle code)."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))
import audit_compliance as policy  # noqa: E402

PYTHON = [sys.executable, "-I", "-S", "-B", "-X", "utf8"]
NODE = "hyperade-node.pyz"
SUMS = "SHA256SUMS.txt"
EXCLUDE = {".git", ".ssh", ".gnupg", ".aws", ".venv", "node_modules", "__pycache__", "tests",
           "peers.json", "workspaces.json", "agent-config.json", "extensions.state.json", ".gitconfig",
           ".npmrc", ".netrc", "id_rsa", "id_ed25519"}
# SystemRoot fallbacks are OS constants, not build-host paths.
LOCAL = re.compile(r"(?i)(?<!\w)[a-z]:[/\\]+(?!windows\b)[\w.]|(?<![\w.-])/(?:mnt/[a-z]|private/tmp|tmp|Volumes)/[\w.]")
PREACT = re.compile(r"(?im)^\s*(?:>\s*)?Copyright\s+(?:\(c\)|©)?\s*\d{4}[^\n]*(?:Jason Miller|Preact)\b")
ARCHIVES = (".zip", ".tar.gz", ".pyz")
IMPORTS = """
import importlib, sys
from pathlib import Path
base = Path.cwd()
if sys.argv[1] == "node":
    paths = [base]
    names = ["hyperade_node_agent.__main__", "hyperade_protocol", "hyperade_adapter_codex"]
else:
    hub = base / "hub"
    packages = base / "packages"
    paths = [hub, hub / "adapters.zip"] if hub.is_dir() else [
        folder for parent in (packages, packages / "adapters") for folder in parent.iterdir() if folder.is_dir()]
    names = ["hyperade_hub_gateway.__main__", "hyperade_state_store.db", "hyperade_ops_dx.launcher",
             "hyperade_ops_dx.updater", "hyperade_ephemeral_worker", "hyperade_mcp_server.__main__",
             "hyperade_node_agent.__main__", "hyperade_adapter_codex"]
sys.path[:0] = list(map(str, paths))
for name in names:
    loaded = importlib.import_module(name)
    if not Path(loaded.__file__).resolve().is_relative_to(base):
        raise ImportError(name + " did not come from the extracted archive")
"""


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def private_text(text):
    return policy.PRIVATE.search(text) or policy.FORBIDDEN_WORD.search(text) or LOCAL.search(text)


def safe_name(name):
    # Use the same rules on all hosts, including NTFS aliases, alternate streams and device names.
    parts = name.replace("\\", "/").split("/")
    for part in parts:
        lower = part.casefold()
        require(part and part.rstrip(" .") == part and ":" not in part and not PureWindowsPath(part).is_reserved()
                and part.isprintable(), "unsafe archive or checksum path")
        require(lower not in EXCLUDE and not policy.SECRET.fullmatch(part) and not policy.ASSET.fullmatch(part)
                and ".sqlite" not in lower and not lower.endswith((".pyc", ".pyo", ".db", ".db-wal", ".db-shm")),
                "forbidden file/directory: " + part)
    require(not private_text(name), "machine-local or private path")
    return Path(*parts)


def scan(path, problems=None, label=""):
    if path.name.lower().endswith(ARCHIVES):
        return
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif b"\0" in raw and path.suffix.lower() in {".exe", ".dll", ".pyd", ".webp", ".png", ".ico", ".woff2"}:
        # Inspect string literals rather than interpreting random bytes as file paths.
        for pattern, encoding in ((rb"[ -~]{5,}", "ascii"), (rb"(?:[ -~]\x00){5,}", "utf-16-le")):
            for match in re.finditer(pattern, raw):
                require(not private_text(match[0].decode(encoding)), f"local or private text in {path.name}")
        return
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    # A sequence of digits inside a SHA-256 is not a machine name.
    text = re.sub(r"(?i)\b[0-9a-f]{64}\b", "<sha256>", text)
    require(not (policy.PRIVATE.search(text) or policy.FORBIDDEN_WORD.search(text)), f"private text in {path.name}")
    if LOCAL.search(text):
        if problems is None:
            raise ValueError(f"machine path in {path.name}")
        problems.append(f"absolute path in {label}")


@contextmanager
def extract(archive, problems=None):
    """Never delegate path handling, special files or link creation to an extractor."""
    with tempfile.TemporaryDirectory(prefix="extract-") as tmp:
        dest = Path(tmp).resolve()
        seen = set()
        total = 0
        zipped = archive.suffix.lower() in {".zip", ".pyz"}
        with (zipfile.ZipFile(archive) if zipped else tarfile.open(archive, "r:gz")) as src:
            for item in (src.infolist() if zipped else src):
                if zipped:
                    name, directory, size = item.orig_filename, item.is_dir(), item.file_size
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    require(mode in (0, stat.S_IFDIR if directory else stat.S_IFREG), "non-regular ZIP entry")
                else:
                    name, directory, size = item.name, item.isdir(), item.size
                    require(directory or item.isreg(), "non-regular tar entry")
                rel = safe_name(name.rstrip("/\\") if directory else name)
                key = rel.as_posix().casefold()
                require(key not in seen, f"duplicate archive entry: {rel}")
                seen.add(key)
                total += size
                require(0 <= size <= 256 << 20 and total <= 2 << 30 and len(seen) <= 50000,
                        "archive exceeds clean-room limits")
                path = dest / rel
                if directory:
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with (src.open(item) if zipped else src.extractfile(item)) as reader, path.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
                require(path.stat().st_size == size, f"unexpected extracted size: {rel}")
                scan(path, problems, f"{archive.name}/{rel.as_posix()}")
        require(total, "empty archive")
        yield dest, total


def isolated_env(home):
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "ProgramFiles",
                                     "ProgramFiles(x86)", "ProgramW6432", "DOTNET_ROOT") if k in os.environ}
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_STATE_HOME",
                "XDG_CONFIG_HOME", "TEMP", "TMP", "TMPDIR", "DOTNET_CLI_HOME", "npm_config_cache"):
        env[key] = str(home)
    env.update(DOTNET_CLI_TELEMETRY_OPTOUT="1", npm_config_offline="true", npm_config_update_notifier="false")
    return env


def run(cmd, cwd, env, timeout=120):
    result = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        tail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(f"{Path(cmd[0]).name} exit {result.returncode}: {tail[-1] if tail else 'no output'}")


def cold_start(root, kind):
    with tempfile.TemporaryDirectory(prefix="import-") as home:
        run([*PYTHON, "-c", IMPORTS, kind], root, isolated_env(home), 30)


def stage_windows(work, dest, env):
    require(os.name == "nt", "--include-win requires a Windows build host")
    # package-win.ps1 writes dist/, web-ui/dist and obj/ relative to itself.
    # Run a copy, never the live script in the working tree.
    copy = work / "build"
    deps = ROOT / "packages/web-ui/node_modules"
    require(deps.is_dir(), "Windows staging requires existing Web UI build dependencies")
    tracked = subprocess.check_output(["git", "ls-files", "-z", "scripts", "packages", "packaging",
                                       "LICENSE", "THIRD_PARTY_NOTICES.md", "pyproject.toml"], cwd=ROOT)
    for item in tracked.split(b"\0"):
        if not item:
            continue
        rel = Path(os.fsdecode(item))
        require(not policy._is_linked(ROOT / rel, len(rel.parts)), "indirect build input")
        (copy / rel.parent).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, copy / rel)
    require(not policy.indirect(deps) and not any(policy.indirect(p) for p in deps.rglob("*")),
            "linked build dependency")
    shutil.copytree(deps, copy / "packages/web-ui/node_modules")
    for commercial in (False, True):
        name = "HyperADE-win-x64-" + ("commercial-" if commercial else "") + "lite"
        run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", "scripts/package-win.ps1",
             "-OutputName", name, *(["-Commercial"] if commercial else [])], copy, env, 600)
        shutil.make_archive(str(dest / name), "zip", copy / "dist", name)


def stage(work, args, report):
    dest = work / "release"
    dest.mkdir()
    env = isolated_env(work)
    if args.include_win:
        stage_windows(work, dest, env)
    portable = work / "portable"
    cmd = [*PYTHON, ROOT / "scripts/package_portable.py", portable, "--archive", "tar.gz"]
    if args.include_win:
        cmd.extend(["--web-dist", work / "build/dist/HyperADE-win-x64-lite/web-dist"])
    elif args.allow_partial and not any((ROOT / sub / "index.html").is_file()
                                        for sub in ("web-dist", "packages/web-ui/dist")):
        cmd.append("--allow-demo-only")
        report["demo_only"] = True
        report["notes"].append("No built Web UI: portable smoke uses --allow-demo-only, not a Web UI release.")
    run(cmd, work, env)
    shutil.copyfile(portable / "HyperADE-portable.tar.gz", dest / "HyperADE-portable.tar.gz")
    run([*PYTHON, ROOT / "scripts/build_modules.py", "--modules-dir", ROOT / "modules",
         "--out-dir", dest, "--registry-out", dest / "registry.json"], work, env)
    # Keep the packager's own hash. Never replace it with a freshly computed expected value.
    sums = (portable / SUMS).read_text(encoding="ascii")
    for path in sorted(dest.iterdir()):
        if path.name != "HyperADE-portable.tar.gz":
            sums += f"{sha(path)}  {path.name}\n"
    (dest / SUMS).write_text(sums, encoding="ascii")
    return dest


def inventory(root):
    files = {}
    require(root.is_dir() and not policy.indirect(root), "expected a plain release directory")
    for path in root.rglob("*"):
        require(not policy.indirect(path), "linked release entry")
        name = path.relative_to(root).as_posix()
        safe_name(name)
        if not path.is_dir():
            require(path.is_file(), "not a regular release file")
            files[name] = path
    return files


def checksums(files, partial):
    if SUMS not in files:
        require(partial, f"missing {SUMS}")
        return None
    checked = set()
    for line in files[SUMS].read_text(encoding="utf-8-sig").splitlines():
        entry = re.fullmatch(r"([a-fA-F0-9]{64}) [ *](.+)", line)
        require(entry, "malformed SHA256SUMS entry")
        name = safe_name(entry[2]).as_posix()
        require(name != SUMS and name not in checked and name in files, f"missing or duplicate checksum target: {name}")
        require(sha(files[name]) == entry[1].lower(), "SHA-256 mismatch: " + name)
        checked.add(name)
    missing = sorted(set(files) - {SUMS} - checked)
    require(checked and not missing, f"incomplete SHA256SUMS: {missing[:4]}")
    return len(checked)


def registry(files):
    paths = [p for p in files.values() if p.name == "registry.json"]
    require(len(paths) == 1, "expected exactly one registry.json")
    raw = json.loads(paths[0].read_bytes())
    require(raw["schema"] == 1 and len(raw["modules"]) == 11, "expected registry schema 1 and 11 modules")
    expected = {p.parent.name for p in (ROOT / "modules").glob("*/extension.json")}
    entries = {}
    for row in raw["modules"]:
        mid, version = row["id"], row["version"]
        url = urlsplit(row["url"])
        name = f"hyperade-mod-{mid}-{version}.tar.gz"
        require(mid in expected and url.scheme == "https" and url.hostname and not url.username
                and not url.query and not url.fragment and url.path.endswith("/" + name),
                "invalid module ID or URL")
        entries[name] = row
        expected.remove(mid)
    actual = [p.name for p in files.values() if p.name.startswith("hyperade-mod-")]
    require(not expected and sorted(actual) == sorted(entries), "module set differs from registry")
    return entries


def check_module(path, root, row):
    require(row["sha256"] == sha(path), "module SHA-256 differs from registry")
    reject_nested_archives(root)
    directory = root / row["id"]
    require(list(root.iterdir()) == [directory], "module root mismatch")
    manifest = json.loads((directory / "extension.json").read_bytes())
    for field in ("id", "name", "version", "description", "author"):
        require(manifest.get(field, "") == row.get(field, ""), f"registry mismatch: {field}")
    slots = list(dict.fromkeys(slot["kind"] for slot in manifest.get("ui", {}).get("slots", [])))
    require(slots == row.get("slots", []), "registry mismatch: slots")
    require((directory / "LICENSE").is_file() and (directory / "LICENSE").read_bytes().strip(), "missing LICENSE")


def reject_nested_archives(root):
    require(not any(p.is_file() and p.name.lower().endswith(ARCHIVES) for p in root.rglob("*")),
            "unexpected deeper archive nesting")


def check_node(path, problems):
    sidecar = path.with_name(NODE + ".sha256")
    require(sidecar.is_file() and sidecar.read_text(encoding="ascii").strip() == sha(path),
            f"missing or mismatched {NODE}.sha256")
    with extract(path, problems) as (root, _):
        reject_nested_archives(root)
        require((root / "__main__.py").is_file(), "missing node entry point")
        cold_start(root, "node")


def verify_app(name, root, row, problems, demo_only):
    def check(condition, diagnostic):
        if not condition:
            problems.append(name + ": " + diagnostic)

    # Release ZIPs wrap the distribution once; portable archives are flat.
    top = list(root.iterdir())
    if len(top) == 1 and top[0].is_dir():
        root = top[0]
    manifest = json.loads((root / "manifest.json").read_bytes())
    edition = manifest["edition"]
    commercial = manifest["commercial"]
    require(edition in {"portable", "lite", "full"} and type(commercial) is bool, "unknown edition")
    row.update(edition=edition, commercial=commercial)
    if not demo_only:
        check((root / "web-dist/index.html").is_file(), "missing web-dist/index.html")
    check((root / "LICENSE").is_file(), "missing LICENSE")
    notices = root / "THIRD_PARTY_NOTICES.md"
    check(notices.is_file() and PREACT.search(notices.read_text(encoding="utf-8-sig")),
          "missing Preact copyright text in THIRD_PARTY_NOTICES.md")
    if edition == "portable":
        require((root / "hyperade.py").is_file(), "missing portable launcher")
        members = {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
        members.pop("manifest.json")
        require(len(members) == manifest["file_count"] == len(manifest["files"])
                and sum(p.stat().st_size for p in members.values()) == manifest["total_bytes"],
                "portable manifest totals differ")
        for entry in manifest["files"]:
            path = members.pop(entry["path"])
            require(entry["size"] == path.stat().st_size and entry["sha256"] == sha(path),
                    "portable manifest hash or size mismatch: " + path.name)
    else:
        require(name.lower().endswith(".zip") and (root / "HyperADEShell.exe").is_file(), "not a Windows ZIP")
        require(("commercial" in Path(name).name.lower()) == commercial and name.lower().endswith(edition + ".zip"),
                "Windows ZIP name differs from edition")
        if edition == "lite":
            require((root / "hub/adapters.zip").is_file(), "missing Lite adapters.zip")
    nodes = list(root.rglob(NODE))
    check(len(nodes) == 1, f"expected one prebuilt {NODE} with {NODE}.sha256, found {len(nodes)} node archives")
    for nested in root.rglob("*"):
        if nested.is_file() and nested.name != NODE and nested.name.lower().endswith(ARCHIVES):
            with extract(nested, problems) as (inner, _):
                reject_nested_archives(inner)
    cold_start(root, "hub")
    row["imports"] = "PASS"
    if len(nodes) == 1:
        check_node(nodes[0], problems)
        row["node"] = "PASS"


def verify(root, args, report):
    files = inventory(root)
    report["checksums"] = checksums(files, args.allow_partial)
    if report["checksums"] is None:
        report["notes"].append("No SHA256SUMS.txt supplied (partial mode).")
    for path in files.values():
        if not path.name.lower().endswith(ARCHIVES):
            scan(path)
    entries = registry(files)
    problems = report["errors"]
    for name, path in sorted(files.items()):
        if not name.lower().endswith(ARCHIVES):
            continue
        row = {"archive": name, "archive_bytes": path.stat().st_size}
        report["artifacts"].append(row)
        prior = len(problems)
        try:
            with extract(path, problems) as (directory, size):
                row["extracted_bytes"] = size
                if path.name in entries:
                    row["edition"] = "module"
                    check_module(path, directory, entries[path.name])
                else:
                    verify_app(name, directory, row, problems, report.get("demo_only", False))
        except (ValueError, OSError, KeyError, TypeError, tarfile.TarError, zipfile.BadZipFile,
                subprocess.SubprocessError) as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
        row["status"] = "FAIL" if len(problems) != prior else "PASS"
    apps = report["artifacts"]
    if not any(row.get("edition") == "portable" for row in apps):
        problems.append("missing portable archive")
    for commercial in (False, True):
        kind = "Commercial" if commercial else "Standard"
        lite = [row for row in apps if row.get("edition") == "lite" and row["commercial"] == commercial]
        if not lite and (not args.allow_partial or args.include_win):
            problems.append(f"missing Windows {kind} Lite ZIP")
        for row in lite:
            print(f"Windows {kind} Lite: {row['extracted_bytes']} extracted bytes; {row['archive_bytes']} ZIP bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bundle-dir", type=Path, help="Trusted release assets, not an unpacked installation")
    mode.add_argument("--stage-isolated", action="store_true")
    parser.add_argument("--include-win", action="store_true", help="Build both Windows Lite editions in a temporary copy")
    parser.add_argument("--allow-partial", action="store_true", help="Permit absent Windows ZIPs or checksum file only")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if args.include_win and not args.stage_isolated:
        parser.error("--include-win requires --stage-isolated")
    report = dict(artifacts=[], errors=[], notes=[])
    try:
        with tempfile.TemporaryDirectory(prefix="release-") as tmp:
            root = stage(Path(tmp).resolve(), args, report) if args.stage_isolated else args.bundle_dir.absolute()
            verify(root, args, report)
    except (ValueError, OSError, KeyError, TypeError, tarfile.TarError, zipfile.BadZipFile,
            subprocess.SubprocessError) as exc:
        report["errors"].append(f"{type(exc).__name__}: {exc}")
    for note in report["notes"]:
        print("NOTE:", note)
    for problem in report["errors"]:
        print("FAIL:", problem)
    report["status"] = "FAIL" if report["errors"] else "PASS"
    print(f"{report['status']}: {len(report['artifacts'])} archives, {report.get('checksums') or 0} checksums, "
          f"{len(report['errors'])} errors")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
