"""Build a Python-only HyperADE portable folder from a prebuilt Web UI."""

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import stat
import sys
import tarfile
import zipfile

_ROOT = Path(__file__).resolve().parents[1]
_ARCHIVES = {"none": (), "zip": ("zip",), "tar.gz": ("tar.gz",), "both": ("zip", "tar.gz")}
_AGENT_DIRS = tuple(f".{agent}" for agent in ("codex", "claude"))
_SKIP = {"tests", "__pycache__", "web-ui", "desktop-shell-win", "ts", "node_modules",
         ".git", ".venv", ".ssh", ".gnupg", "data", ".hyperade-private", ".env",
         *_AGENT_DIRS, *(name + ".json" for name in _AGENT_DIRS),
         "auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
         "bridge.json", "tracker.json", "channels.json", "secrets.json", "automations-secrets.json",
         "stt.json", "ssh-nodes.json", "nodes.json", "notify.json", "setup.json", "peers.json", "workspaces.json"}

_PYTHON_LAUNCHER = '''"""Run HyperADE from this portable folder (Python 3.10+)."""

import argparse
from pathlib import Path
import sys


def main():
    if sys.version_info < (3, 10):
        sys.exit("HyperADE requires Python 3.10 or newer.")
    parser = argparse.ArgumentParser(usage="%(prog)s {hub,node,demo,up,doctor,ext,mcp,desktop,crypto} [args...]")
    parser.add_argument("mode", choices=("hub", "node", "demo", "up", "doctor", "ext", "mcp", "desktop", "crypto"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    sys.dont_write_bytecode = True
    root = Path(__file__).resolve().parent
    packages = root / "packages"
    sys.path[:0] = [str(path) for base in (packages, packages / "adapters") if base.is_dir()
                    for path in sorted(base.iterdir()) if path.is_dir()]
    extra = []
    if args.mode == "node":
        from hyperade_node_agent.__main__ import main as run
    elif args.mode == "up":
        from hyperade_ops_dx.launcher import main as run
    elif args.mode == "desktop":
        from hyperade_ops_dx.desktop_entry import main as run
        # Keep the installer's atomic "current" path across upgrades.
        return run(args.args, launcher=Path(__file__).absolute())
    elif args.mode == "crypto":
        from hyperade_ops_dx.crypto_env import main as run
        return run(args.args)
    elif args.mode == "doctor":
        from hyperade_ops_dx.doctor import main as run
    elif args.mode == "ext":
        from hyperade_ops_dx.ext_cli import main as run
    elif args.mode == "mcp":
        from hyperade_mcp_server.__main__ import main as run
    else:
        from hyperade_hub_gateway.__main__ import main as run
        dist = root / "web-dist"
        if (dist / "index.html").is_file():
            extra.extend(("--web-dist", str(dist)))
        if args.mode == "demo":
            extra.append("--demo")
    sys.argv = [f"{parser.prog} {args.mode}", *extra, *args.args]
    if args.mode in ("up", "hub", "demo"):
        return run(launcher=Path(__file__).absolute())
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
'''
_CMD = """@echo off
where py.exe >nul 2>nul
if errorlevel 1 goto use_python
py -3 "%~dp0hyperade.py" %*
exit /b %errorlevel%
:use_python
python "%~dp0hyperade.py" %*
exit /b %errorlevel%
"""
_SH = """#!/usr/bin/env sh
exec python3 "$(dirname "$0")/hyperade.py" "$@"
"""


def _absolute(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError(f"Parent traversal is not allowed: {path}")
    return path


def _entry(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Symlink or reparse point is not allowed: {path}")
    return info


def _directory(path):
    # Inspect the spelling actually supplied. Resolving first would hide a linked component.
    for folder in (*reversed(path.parents), path):
        if not stat.S_ISDIR(_entry(folder).st_mode):
            raise NotADirectoryError(folder)


def _web_root(repo, explicit):
    candidates = [_absolute(explicit)] if explicit is not None else [repo / "web-dist", repo / "packages/web-ui/dist"]
    for path in candidates:
        try:
            _directory(path)
            if stat.S_ISREG(_entry(path / "index.html").st_mode):
                return path
        except FileNotFoundError:
            continue
    return None


def _excluded(name):
    name = name.rstrip(" .").casefold()
    return (name in _SKIP
            or name.startswith((".env.", "state.db")) or ".sqlite" in name
            or (name.startswith(".hyperade-drop-") and name.endswith((".part.meta", ".tmp")))
            or name.endswith((".pyc", ".pyo", ".token", ".key", ".pem", ".pfx", ".part", ".db", ".db-wal", ".db-shm")))


def _tree(root, *, commercial=False, prefix=Path()):
    for child in sorted((root / prefix).iterdir()):
        relative = prefix / child.name
        if child.name.casefold() in {"hyperade-node.pyz", "hyperade-node.pyz.sha256"}:
            continue  # Never copy a stale build into the bundle.
        if _excluded(child.name) or (commercial and tuple(p.casefold() for p in relative.parts[-2:]) == ("theme", "sprites")):
            continue
        info = _entry(child)
        if stat.S_ISDIR(info.st_mode):
            yield from _tree(root, commercial=commercial, prefix=relative)
        elif stat.S_ISREG(info.st_mode):
            yield relative, child
        else:
            raise ValueError(f"Expected a regular input file: {child}")


@contextmanager
def _read(path):
    _directory(path.parent)
    before = _entry(path)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, info):
            raise ValueError(f"Input changed while opening: {path}")
        yield stream


def _destination(output, relative):
    path = output / relative
    current = output
    _directory(current)
    for part in relative.parts[:-1]:
        current = current / part
        try:
            current.mkdir(mode=0o700)
        except FileExistsError:
            if not stat.S_ISDIR(_entry(current).st_mode):
                raise NotADirectoryError(current)
    return path


def _copy(src, dest):
    digest = hashlib.sha256()
    size = 0
    with _read(src) as source, dest.open("xb") as target:
        while chunk := source.read(1 << 20):
            target.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _write_builtin(path, data, *, executable=False):
    with path.open("xb") as stream:
        stream.write(data)
        if executable and os.name != "nt":
            os.fchmod(stream.fileno(), 0o755)
    return hashlib.sha256(data).hexdigest(), len(data)


def _make_archive(output, kind, members):
    name = f"HyperADE-portable.{kind}"
    path = _destination(output, Path(name))
    with path.open("xb") as target:
        if kind == "zip":
            with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for member in members:
                    entry = zipfile.ZipInfo(member)
                    entry.compress_type = zipfile.ZIP_DEFLATED
                    entry.create_system = 3  # Preserve the POSIX shim's executable bit on extraction.
                    entry.external_attr = (stat.S_IFREG | (0o755 if member == "hyperade" else 0o644)) << 16
                    with _read(output / member) as source, archive.open(entry, "w", force_zip64=True) as item:
                        shutil.copyfileobj(source, item)
        else:
            with gzip.GzipFile(fileobj=target, filename="", mode="wb", mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w") as archive:
                    for member in members:
                        with _read(output / member) as source:
                            entry = tarfile.TarInfo(member)
                            entry.size = os.fstat(source.fileno()).st_size
                            entry.mode = 0o755 if member == "hyperade" else 0o644
                            archive.addfile(entry, source)
    with _read(path) as source:
        digest = hashlib.sha256()
        while chunk := source.read(1 << 20):
            digest.update(chunk)
    return f"{digest.hexdigest()}  {name}\n"


def build_portable(repo_root, output_dir, *, web_dist=None, commercial=False,
                   archive="none", allow_demo_only=False) -> dict:
    """Write into a new or empty output folder; archives live inside that folder."""
    if archive not in _ARCHIVES:
        raise ValueError("archive must be none, zip, tar.gz, or both")
    repo, output = _absolute(repo_root), _absolute(output_dir)
    packages = repo / "packages"
    _directory(packages)
    dist = _web_root(repo, web_dist)
    if dist is None and not allow_demo_only:
        raise ValueError("Web UI is not built. Supply --web-dist with index.html, or use --allow-demo-only.")
    # Never discover an in-progress bundle as input or overwrite the sources.
    roots = [packages, repo / "web-dist", repo / "packages/web-ui/dist"]
    if dist is not None:
        roots.append(dist)
    if output == repo or any(output.is_relative_to(root) or root.is_relative_to(output) for root in roots):
        raise ValueError("Output must not overlap the source packages or Web UI")
    _directory(output.parent)
    try:
        output_info = _entry(output)
    except FileNotFoundError:
        output_info = None
    if output_info is not None and (not stat.S_ISDIR(output_info.st_mode) or any(output.iterdir())):
        raise ValueError("Use a new or empty output directory")

    files = {Path("packages") / rel: src for rel, src in _tree(packages, commercial=commercial)}
    if Path("packages/ops-dx/hyperade_ops_dx/desktop_entry.py") in files:
        for name in ("linux/hyperade.desktop", "linux/hyperade-hub.service", "macos/io.hyperade.hub.plist.tmpl"):
            rel = Path("packaging") / name
            files[rel] = repo / rel
    if dist is not None:
        files.update((Path("web-dist") / rel, src) for rel, src in _tree(dist, commercial=commercial))
    hub = Path("packages/hub-gateway/hyperade_hub_gateway")
    needs_node = (hub / "ssh_nodes.py") in files
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        source = repo / name
        try:
            info = _entry(source)
        except FileNotFoundError:
            if name == "LICENSE" or needs_node:
                raise ValueError(f"The repository {name} is required for a portable bundle") from None
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular distribution file: {source}")
        files[Path(name)] = source
    builtins = {
        Path("hyperade.py"): _PYTHON_LAUNCHER.encode("utf-8"),
        Path("hyperade.cmd"): _CMD.replace("\n", "\r\n").encode("ascii"),
        Path("hyperade"): _SH.encode("ascii"),
    }
    if needs_node:
        builder = runpy.run_path(str(_ROOT / "scripts/build_node_pyz.py"))
        data, digest = builder["build_node_pyz_bytes"](repo)
        builtins[hub / "hyperade-node.pyz"] = data
        builtins[hub / "hyperade-node.pyz.sha256"] = (digest + "\n").encode("ascii")
    if output_info is None:
        output.mkdir(mode=0o700)
    rows = []
    for rel in sorted(files.keys() | builtins.keys(), key=lambda p: p.as_posix()):
        target = _destination(output, rel)
        if rel in builtins:
            digest, size = _write_builtin(target, builtins[rel], executable=rel.name == "hyperade")
        else:
            digest, size = _copy(files[rel], target)
        rows.append({"path": rel.as_posix(), "sha256": digest, "size": size})
    manifest = {"edition": "portable", "commercial": bool(commercial), "file_count": len(rows),
                "total_bytes": sum(row["size"] for row in rows), "files": rows}
    _write_builtin(_destination(output, Path("manifest.json")),
                   (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    if _ARCHIVES[archive]:
        members = sorted([row["path"] for row in rows] + ["manifest.json"])
        sums = "".join(_make_archive(output, kind, members) for kind in _ARCHIVES[archive])
        _write_builtin(_destination(output, Path("SHA256SUMS.txt")), sums.encode("ascii"))
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", help="New or empty output folder (parent must exist)")
    parser.add_argument("--web-dist")
    parser.add_argument("--commercial", action="store_true")
    parser.add_argument("--archive", choices=tuple(_ARCHIVES), default="none")
    parser.add_argument("--allow-demo-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = build_portable(_ROOT, args.output_dir, web_dist=args.web_dist, commercial=args.commercial,
                                  archive=args.archive, allow_demo_only=args.allow_demo_only)
    except (OSError, ValueError) as exc:
        print(f"package_portable: {exc}", file=sys.stderr)
        return 2
    print(f"Portable bundle: {manifest['file_count']} files, {manifest['total_bytes']} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
