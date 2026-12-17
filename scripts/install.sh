#!/usr/bin/env sh
set -eu

variant=
version=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --commercial) variant=commercial-portable; shift ;;
        --standard) variant=portable; shift ;;
        --version)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { echo '--version requires a tag.' >&2; exit 2; }
            version=$2; shift 2 ;;
        --help|-h) echo 'Usage: install.sh [--commercial|--standard] [--version <tag>]'; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
    esac
done

if ! command -v python3 >/dev/null 2>&1 || ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    echo 'HyperADE requires Python 3.10 or newer (python3).' >&2
    exit 1
fi

# Select the edition under the same lock that protects the final swap.
install_parent=$HOME/.local/share/hyperade
python3 -I - "$HOME" <<'PY'
from pathlib import Path
import sys

home = Path(sys.argv[1])
if not home.is_absolute():
    sys.exit("HOME must be an absolute path")
(home / ".local/share/hyperade").mkdir(parents=True, exist_ok=True)
PY
lockdir=$install_parent/.hyperade-install.lock
lock_owned=no
interrupted=0
trap 'if [ "$lock_owned" = yes ]; then rm -f "$lockdir/pid"; rmdir "$lockdir"; fi' EXIT
trap 'interrupted=130' INT
trap 'interrupted=143' TERM

read_lock_pid() {
    [ -d "$lockdir" ] && [ ! -L "$lockdir" ] && [ -f "$lockdir/pid" ] && [ ! -L "$lockdir/pid" ] || return 1
    IFS= read -r lock_pid 2>/dev/null < "$lockdir/pid" || return 1
    case "$lock_pid" in ''|0*|*[!0-9]*) return 1 ;; esac
    [ "$lock_pid" -le 2147483647 ] 2>/dev/null
}

reap_stale_lock() (
    trap '' INT TERM
    read_lock_pid && ! kill -0 "$lock_pid" 2>/dev/null || exit 1
    stale_pid=$lock_pid
    # Only one waiter may clean this dead owner's lock. Recheck after claiming.
    claim=$lockdir.reap-$stale_pid
    mkdir "$claim" 2>/dev/null || exit 1
    trap 'rmdir "$claim"' EXIT
    read_lock_pid && [ "$lock_pid" = "$stale_pid" ] && ! kill -0 "$lock_pid" 2>/dev/null || exit 1
    rm -f "$lockdir/pid" && rmdir "$lockdir"
)

waited=0
while [ "$interrupted" -eq 0 ]; do
    if (trap '' INT TERM; umask 077; mkdir "$lockdir" 2>/dev/null); then
        lock_owned=yes
        printf '%s\n' "$$" > "$lockdir/pid"
        break
    fi
    if [ "$waited" -ge 10 ]; then
        printf 'Could not acquire HyperADE install lock: %s; wait for the other installer and retry.\n' "$lockdir" >&2
        exit 1
    fi
    waited=$((waited + 1))
    reap_stale_lock || sleep 1 || :
done
[ "$interrupted" -eq 0 ] || exit "$interrupted"

path_notice=
case ":${PATH:-}:" in
    *":$HOME/.local/bin:"*|*":$HOME/.local/bin/:"*) ;;
    *) path_notice='Your PATH does not include ~/.local/bin. Use the full launcher path above or add that directory yourself.' ;;
esac

# Keep the PID recorded above alive through the swap, even if the caller is killed.
# Python takes over cleanup after exec; the shell trap covers setup failures.
exec python3 -I - "$variant" "$version" "${HYPERADE_RELEASE_BASE_URL:-}" "$HOME" "$lockdir" "$path_notice" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote, urlsplit
from urllib.request import urlopen
from uuid import uuid4

RELEASES = "https://github.com/M47E1/HyperADE/releases"
TAG = r"v[A-Za-z0-9._+-]*[A-Za-z0-9_+-]"
LAUNCHER_MARK = b"# HyperADE portable installer launcher"
LEGACY_LAUNCHER = b'#!/usr/bin/env sh\nexec python3 -I "$HOME/.local/share/hyperade/current/hyperade.py" "$@"\n'


def download(url, destination):
    if urlsplit(url).scheme not in ("https", "http", "file"):
        raise ValueError("Expected an HTTP(S) or file release base URL")
    with urlopen(url, timeout=60) as response, destination.open("xb") as target:
        shutil.copyfileobj(response, target)


def sha256(path):
    tool = shutil.which("sha256sum")
    if tool:
        command = [tool]
    elif tool := shutil.which("shasum"):
        command = [tool, "-a", "256"]
    else:
        return file_hash(path)
    with path.open("rb") as stream:
        return subprocess.check_output(command, stdin=stream, text=True).split()[0]


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def unpack(path, destination):
    with tarfile.open(path, "r:gz") as archive:
        for item in archive:
            parts = item.name.split("/")
            if any(p in ("", ".", "..") or "\\" in p or ":" in p for p in parts):
                raise ValueError(f"Unsafe archive path: {item.name}")
            target = destination.joinpath(*parts)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif item.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(item) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                os.chmod(target, 0o755 if (item.mode & 0o111) else 0o644)
            else:
                raise ValueError(f"Unexpected archive entry type: {item.name}")
    for name in ("hyperade.py", "web-dist/index.html"):
        if not (destination / name).is_file():
            raise ValueError(f"Missing portable file: {name}")


def exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def protect_data(path):
    if any(exists(path / name) for name in ("data", "hub-data")):
        raise ValueError(f"User data in {path}; move it to a safe location yourself or use another install directory")


def plain_mode(path):
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Unexpected link or reparse point: {path}")
    return info.st_mode


def inventory(root):
    """Verify all old files and directories; the manifest cannot claim runtime caches."""
    if not stat.S_ISDIR(plain_mode(root)):
        raise ValueError(f"Expected a plain installation directory: {root}")
    protect_data(root)
    manifest = root / "manifest.json"
    if not exists(manifest):
        raise ValueError(f"Missing manifest.json in {root}; keep this directory and install separately")
    if not stat.S_ISREG(plain_mode(manifest)) or manifest.stat().st_size > (4 << 20):
        raise ValueError(f"Invalid manifest.json in {root}")
    raw = manifest.read_bytes()
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or type(doc.get("commercial")) is not bool
            or not isinstance(doc.get("files"), list) or not doc["files"]):
        raise ValueError(f"Invalid manifest.json in {root}")
    expected, directories = {}, set()
    folded = set()
    for row in doc["files"]:
        if (not isinstance(row, dict) or not isinstance(row.get("path"), str)
                or type(row.get("size")) is not int or row["size"] < 0
                or not isinstance(row.get("sha256"), str) or not re.fullmatch(r"[0-9a-fA-F]{64}", row["sha256"])):
            raise ValueError(f"Invalid manifest file row in {root}")
        name = row["path"]
        parts = name.split("/")
        if (any(not p or p.endswith((".", " ")) or re.search(r'[\\:\x00-\x1f<>"|?*]', p)
                or p.casefold() == "__pycache__" for p in parts)
                or parts[0].casefold() in {"manifest.json", "data", "hub-data"} or name.casefold() in folded):
            raise ValueError(f"Unsafe or duplicate manifest path: {name!r}")
        expected[name] = row
        folded.add(name.casefold())
        directories.update("/".join(parts[:i]) for i in range(1, len(parts)))
    if (type(doc.get("file_count")) is not int or doc["file_count"] != len(expected)
            or type(doc.get("total_bytes")) is not int or doc["total_bytes"] != sum(row["size"] for row in expected.values())):
        raise ValueError(f"Invalid manifest totals in {root}")

    seen, caches, visited = set(), [], []

    def walk(folder, cache=False):
        for child in folder.iterdir():
            relative = child.relative_to(root).as_posix()
            mode = plain_mode(child)
            if stat.S_ISDIR(mode) and not cache and (relative in directories or child.name == "__pycache__"):
                walk(child, child.name == "__pycache__")
                visited.append(relative)  # children before their parents
            elif stat.S_ISREG(mode) and relative == "manifest.json":
                continue
            elif stat.S_ISREG(mode) and cache and child.name.endswith(".pyc"):
                caches.append(relative)
            elif stat.S_ISREG(mode) and relative in expected:
                row = expected[relative]
                if child.stat().st_size != row["size"] or file_hash(child) != row["sha256"].lower():
                    raise ValueError(f"File differs from manifest.json: {child}")
                seen.add(relative)
            else:
                raise ValueError(f"Unlisted file or directory in {root}: {relative}; keep it or install separately")

    walk(root)
    if seen != expected.keys():
        raise ValueError(f"Missing files from manifest.json in {root}")
    marker = root / "edition.txt"
    commercial_marker = exists(marker)
    if commercial_marker and (marker.stat().st_size > 32 or marker.read_bytes().strip() != b"commercial"):
        raise ValueError(f"Invalid edition.txt in {root}")
    return raw, doc["commercial"], commercial_marker, [*expected, *caches], visited


def clean_previous(root, old):
    def plain_entry(path, predicate):
        for parent in path.parents:
            if not parent.is_relative_to(root):
                break
            if not stat.S_ISDIR(plain_mode(parent)):
                raise ValueError(f"Backup path is no longer a plain directory: {parent}")
        if not predicate(plain_mode(path)):
            raise ValueError(f"Backup entry is no longer plain: {path}")

    try:
        verified = inventory(root)
        if verified[0] != old[0]:
            raise ValueError("manifest.json changed during upgrade")
        for relative in [*verified[3], "manifest.json"]:
            path = root / relative
            plain_entry(path, stat.S_ISREG)
            path.unlink()
        for relative in [*verified[4], "."]:
            path = root / relative
            plain_entry(path, stat.S_ISDIR)
            path.rmdir()  # Never recurse or remove a non-empty directory.
    except (OSError, ValueError) as exc:
        print(f"Warning: keeping backup at {root}: {exc}", file=sys.stderr)


def preflight(home):
    if not home.is_absolute():
        raise ValueError("HOME must be an absolute path")
    current = home / ".local/share/hyperade/current"
    launcher = home / ".local/bin/hyperade"
    installed = inventory(current) if exists(current) else None
    if exists(launcher):
        if not stat.S_ISREG(launcher.lstat().st_mode):
            raise ValueError(f"Refusing to overwrite a non-HyperADE launcher: {launcher}")
        with launcher.open("rb") as stream:
            content = stream.read(4096)
        if content != LEGACY_LAUNCHER and not content.startswith(b"#!/usr/bin/env sh\n" + LAUNCHER_MARK + b"\n"):
            raise ValueError(f"Refusing to overwrite a non-HyperADE launcher: {launcher}")
    return current, launcher, installed


def install(path, home, commercial):
    current, launcher, _ = preflight(home)
    app = current.parent
    launcher.parent.mkdir(parents=True, exist_ok=True)
    app.mkdir(parents=True, exist_ok=True)
    previous = app / (".previous-" + uuid4().hex)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=app) as staged, \
            tempfile.TemporaryDirectory(prefix=".hyperade-", dir=launcher.parent) as launch_stage:
        payload = Path(staged)
        unpack(path, payload)
        _, declared, marked, files, _ = inventory(payload)
        if declared != commercial or marked != commercial:
            raise ValueError("Archive edition.txt and manifest.json must match the requested edition")
        if commercial and any(re.search(r"(?:^|/)theme/sprites/.*\.webp\Z", name, re.I) for name in files):
            raise ValueError("Commercial archive must have no sprite WebPs")
        wrapper = Path(launch_stage) / "hyperade"
        wrapper.write_bytes(LEGACY_LAUNCHER.replace(b"\n", b"\n" + LAUNCHER_MARK + b"\n", 1))
        wrapper.chmod(0o755)
        _, _, old = preflight(home)
        had_install = old is not None
        if had_install and (old[1] or old[2]) and not commercial:
            raise ValueError("Cannot replace a commercial install with --standard; use --commercial or another directory")
        # On POSIX, defer cancellation until both renames (or rollback) finish.
        mask = (signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
                if os.name == "posix" else None)
        try:
            if had_install:
                current.rename(previous)
            moved = False
            try:
                payload.rename(current)
                moved = True
                wrapper.replace(launcher)
            except OSError:
                try:
                    if moved:
                        current.rename(payload)
                    if had_install:
                        previous.rename(current)
                except OSError as exc:
                    raise OSError(f"Rollback failed; inspect {current} and {previous}: {exc}") from exc
                raise
        finally:
            if mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if had_install:
            clean_previous(previous, old)
    print(f"HyperADE installed in {current}")
    print(f"Run: {launcher} up")


def main(variant, tag, override, home):
    if tag and not re.fullmatch(TAG, tag):
        raise ValueError("Invalid release tag (expected a v-prefixed tag)")
    home = Path(home)
    _, _, old = preflight(home)
    if old is not None and (old[1] or old[2]):
        if variant == "portable":
            raise ValueError("Cannot replace a commercial install with --standard; use --commercial or another directory")
        variant = "commercial-portable"
    variant = variant or "portable"
    base = override.rstrip("/") or (f"{RELEASES}/download/{quote(tag)}" if tag else f"{RELEASES}/latest/download")
    with tempfile.TemporaryDirectory(prefix="hyperade-download-") as directory:
        stage = Path(directory)
        sums = stage / "SHA256SUMS.txt"
        download(f"{base}/SHA256SUMS.txt", sums)
        lines = sums.read_text(encoding="ascii").splitlines()
        if not tag:
            # The full release manifest has an unambiguous Windows Lite name.
            # A mirror may provide only an installer-specific subset instead.
            anchor = re.compile(rf"[A-Fa-f0-9]{{64}} [ *]HyperADE-({TAG})-win-x64-lite\.zip")
            tags = {m[1] for line in lines if (m := anchor.fullmatch(line))}
            if len(tags) > 1:
                raise ValueError("Ambiguous release tags in SHA256SUMS.txt; specify --version")
            if tags:
                tag = tags.pop()
        name_pattern = re.escape(tag) if tag else TAG + (r"(?<!-commercial)" if variant == "portable" else "")
        row = re.compile(rf"([A-Fa-f0-9]{{64}}) [ *](HyperADE-({name_pattern})-{variant}\.tar\.gz)")
        matches = [m for line in lines if (m := row.fullmatch(line))]
        if len(matches) != 1:
            raise ValueError("Expected exactly one matching SHA-256 entry in SHA256SUMS.txt")
        expected, asset, asset_tag = matches[0].groups()
        if not override:
            base = f"{RELEASES}/download/{quote(asset_tag)}"
        archive = stage / asset
        download(f"{base}/{quote(asset)}", archive)
        if sha256(archive).lower() != expected.lower():
            raise ValueError(f"SHA-256 mismatch: {asset}")
        install(archive, home, variant == "commercial-portable")


def cancel(signum, _frame):
    raise SystemExit(128 + signum)


lock = Path(sys.argv[5])
try:
    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    main(*sys.argv[1:5])
    if sys.argv[6]:
        print(sys.argv[6])
except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
    sys.exit(f"HyperADE install: {exc}")
finally:
    try:
        (lock / "pid").unlink()
        lock.rmdir()
    except OSError as exc:
        print(f"Warning: could not clean install lock {lock}: {exc}", file=sys.stderr)
PY
