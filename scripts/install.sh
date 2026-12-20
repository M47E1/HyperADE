#!/bin/sh
set -eu
command -v python3 >/dev/null || { echo "HyperADE requires python3 >= 3.10." >&2; exit 1; }
exec python3 -I -S -B - "$@" <<'PY'
import sys
if sys.version_info < (3, 10):
    sys.exit("HyperADE requires python3 >= 3.10.")

import argparse
import fcntl
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
from urllib.request import urlopen


def download(url):
    with urlopen(url, timeout=60) as response:
        return response.read()


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        sys.exit("Duplicate field in portable manifest.")
    return fields


def commercial_build(app):
    marker = json.loads((app / "manifest.json").read_bytes(), object_pairs_hook=unique_fields)
    commercial = marker.get("commercial") if isinstance(marker, dict) else None
    sprites = app / "web-dist/theme/sprites"
    if (type(commercial) is not bool or marker.get("edition") != "portable"
            or (sprites.exists() if commercial else not (sprites / "LICENSE.md").is_file())
            or not (app / "hyperade.py").is_file() or not (app / "web-dist/index.html").is_file()):
        sys.exit("Invalid portable installation or conflicting edition markers.")
    return commercial


def install(root, wrapper):
    parser = argparse.ArgumentParser(prog="install.sh")
    edition = parser.add_mutually_exclusive_group()
    edition.add_argument("--commercial", action="store_true", default=None)
    edition.add_argument("--standard", dest="commercial", action="store_false")
    parser.add_argument("--version", metavar="TAG")
    parser.add_argument("--from-dir", type=Path, help="offline directory with the release tarball and SHA256SUMS.txt")
    args = parser.parse_args()
    if args.from_dir is not None and args.version is None:
        parser.error("--from-dir requires --version")

    current = root / "current"
    # Keep v1.0.0's -I -S -B wrapper; hyperade.py uses crypto_env.relaunch_hub for a verified crypto-venv (-I -B) on demand.
    script = b'#!/bin/sh\nexec python3 -I -S -B "$HOME/.local/share/hyperade/current/hyperade.py" "$@"\n'
    if wrapper.is_symlink() or (wrapper.exists() and wrapper.read_bytes() != script):
        sys.exit(f"Refusing to replace an unrelated command: {wrapper}")
    if current.exists() and not current.is_symlink():
        sys.exit(f"Refusing to replace an unmanaged directory: {current}")
    previous = commercial_build(current) if current.is_symlink() else False
    commercial = previous if args.commercial is None else args.commercial
    tag = args.version
    if tag is None:
        tag = json.loads(download("https://api.github.com/repos/M47E1/HyperADE/releases/latest"))["tag_name"]
    if not re.fullmatch(r"v[A-Za-z0-9._+-]+", tag) or tag.endswith("."):
        sys.exit("Expected a release tag such as v1.0.0.")
    name = f"HyperADE-{tag}-{'commercial-' if commercial else ''}portable.tar.gz"
    base = f"https://github.com/M47E1/HyperADE/releases/download/{tag}/"

    def asset(filename):
        if args.from_dir is None:
            return download(base + filename)
        path = args.from_dir.absolute() / filename
        protected = {"." + agent for agent in ("claude", "codex")}
        for folder in reversed(path.parents):
            if (folder.name == ".." or folder.name.casefold() in protected
                    or ".sqlite" in folder.name.casefold() or folder.is_symlink()):
                sys.exit("Unsafe offline release directory.")
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            sys.exit(f"Expected a regular offline file: {filename}")
        return path.read_bytes()

    sums = asset("SHA256SUMS.txt").decode("ascii").splitlines()
    expected = [m[1].lower() for line in sums
                if (m := re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+\*?" + re.escape(name), line))]
    if len(expected) != 1:
        sys.exit(f"Missing or duplicate SHA-256 for {name}.")
    data = asset(name)
    if hashlib.sha256(data).hexdigest() != expected[0]:
        sys.exit(f"SHA-256 mismatch for {name}.")

    with tempfile.TemporaryDirectory(dir=root) as tmp:
        work = Path(tmp)
        app = work / "app"
        # The packager emits only regular files. Do not restore links or archive ownership.
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for item in archive:
                path = Path(item.name)
                if not item.isfile() or path.is_absolute() or ".." in path.parts:
                    sys.exit("Unsafe portable archive entry.")
                dest = app / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out)
        if commercial_build(app) != commercial:
            sys.exit("Downloaded the wrong edition.")
        (app / "hyperade").chmod(0o755)
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        if not wrapper.exists():
            target = tempfile.NamedTemporaryFile(dir=wrapper.parent, delete=False)
            candidate = Path(target.name)
            try:
                with target:
                    target.write(script)
                candidate.chmod(0o755)
                candidate.replace(wrapper)
            finally:
                candidate.unlink(missing_ok=True)
        release = root / ("release-" + work.name)
        app.rename(release)
        (work / "current").symlink_to(release.name, target_is_directory=True)
        (work / "current").replace(current)
    print(f"Installed {name}. Start with: {wrapper} up --open")
    print(f"Optional desktop shortcut: {wrapper} desktop install")


try:
    local = Path.home() / ".local"
    root = local / "share/hyperade"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The kernel releases the lock even after a crash; a leftover file is harmless.
    with (root / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        install(root, local / "bin/hyperade")
except (OSError, ValueError, tarfile.TarError) as exc:
    sys.exit(f"HyperADE install failed: {exc}")
PY
