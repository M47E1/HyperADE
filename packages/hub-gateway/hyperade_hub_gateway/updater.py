"""Anonymous release checks and verified staging; never modifies the running install."""

import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
from pathlib import Path
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request

from hyperade_notify.proxy import open_outbound

from . import __version__

RELEASES = "https://github.com/M47E1/HyperADE/releases"
LATEST = "https://api.github.com/repos/M47E1/HyperADE/releases/latest"
DOWNLOAD_HOSTS = frozenset({"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"})
MANIFEST = "SHA256SUMS.txt"
CACHE_TTL = 1800
FAILURE_CACHE_TTL = 60
RATE_LIMIT_CACHE_TTL = 300
TIMEOUT = 15
MAX_ASSET = 512 << 20
_VERSION = re.compile(
    r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
    re.ASCII)
_SUM = re.compile(r"([0-9a-fA-F]{64})[ \t]+\*?([A-Za-z0-9.+_-]+)", re.ASCII)


def parse_semver(value):
    if not isinstance(value, str) or len(value) > 80 or not (match := _VERSION.fullmatch(value)):
        return None
    parts = match[4].split(".") if match[4] else []
    if any(p.isdecimal() and p.startswith("0") and len(p) > 1 for p in parts):
        return None
    return (*map(int, match.groups()[:3]), not parts,
            tuple((0, int(p)) if p.isdecimal() else (1, p) for p in parts))


def is_newer_version(target, current=__version__):
    a, b = parse_semver(target), parse_semver(current)
    return a is not None and b is not None and a > b


def assert_url(url, hosts):
    if (not isinstance(url, str) or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url)):
        raise ValueError("update_origin_denied")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() not in hosts or parts.fragment:
        raise ValueError("update_origin_denied")
    return parts


class Redirect(HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self, hosts, allow):
        self.hosts, self.allow = hosts, allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow:
            raise ValueError("update_origin_denied")
        assert_url(newurl, self.hosts)
        # No session state, credentials, proxy environment or Referer.
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url, *, asset):
    hosts = DOWNLOAD_HOSTS if asset else {"api.github.com"}
    assert_url(url, hosts)
    request = Request(url, headers={
        "User-Agent": "HyperADE-Updater",
        "Accept": "application/octet-stream" if asset else "application/vnd.github+json",
    })
    return open_outbound(request, opener_handlers=(Redirect(hosts, asset),), timeout=TIMEOUT)


def _fetch(url, limit, *, asset=False, output=None, progress=None, total=None):
    deadline = monotonic() + (120 if output else TIMEOUT)
    digest, data, count = hashlib.sha256(), bytearray(), 0
    with _open(url, asset=asset) as response:
        assert_url(response.geturl(), DOWNLOAD_HOSTS if asset else {"api.github.com"})
        if response.status != 200:
            raise ValueError("invalid_update_response")
        while True:
            if monotonic() >= deadline:
                raise TimeoutError()
            chunk = response.read1(65536)
            if not chunk:
                break
            count += len(chunk)
            if count > limit:
                raise ValueError("update_too_large")
            if output:
                output.write(chunk)
                digest.update(chunk)
                if progress:
                    progress(min(99, count * 100 // total))
            else:
                data.extend(chunk)
    if total is not None and count != total:
        raise ValueError("update_size_mismatch")
    return digest.hexdigest() if output else bytes(data)


def checksum(manifest, filename):
    matches = [m[1].lower() for line in manifest.decode("ascii").splitlines()
               if (m := _SUM.fullmatch(line)) and m[2] == filename]
    if len(matches) != 1:
        raise ValueError("update_checksum_missing_or_duplicate")
    return matches[0]


def _plain_directory(path):
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("unsafe_update_directory")


def _overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


class UpdateManager:
    def __init__(self, hub_data, *, root=None, stage=None):
        base = Path(__file__).resolve().parents[2]
        self.root = Path(root or (base.parent if base.name == "packages" else base)).absolute()
        self.hub_data = Path(hub_data).resolve()
        appdata = os.environ.get("LOCALAPPDATA")
        self.stage = Path(stage or (Path(appdata) / "HyperADE" / "updates")).absolute() if stage or appdata else None
        self._lock, self._apply = threading.Lock(), threading.Lock()
        self._cached, self._at, self._offer, self._notified = None, float("-inf"), None, None

    def _deployment(self):
        if (self.root / ".git").exists():
            try:
                result = subprocess.run(
                    ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "status",
                     "--porcelain=v1", "--untracked-files=normal"],
                    cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, timeout=3, check=True,
                    **({"creationflags": subprocess.CREATE_NO_WINDOW}
                       if hasattr(subprocess, "CREATE_NO_WINDOW") else {}))
                return "source_dirty" if result.stdout else "source_clean", None
            except (OSError, subprocess.SubprocessError):
                return "source_dirty", None
        if (self.root / "packages" / "web-ui").is_dir():
            return "source", None
        if os.name != "nt" or not self.stage or not (self.root / "HyperADEShell.exe").is_file():
            return "manual", None
        variant = "Full" if (self.root / "python" / "python.exe").is_file() else "Lite"
        return ("installer" if (self.root / "unins000.exe").is_file() else "portable"), variant

    @staticmethod
    def _asset(raw, tag, name, limit):
        if not isinstance(raw, list):
            return None
        path = RELEASES + "/download/" + quote(tag, safe=".-") + "/" + name
        # GitHub normally leaves '+' in tags; both forms identify the same release.
        urls = (path, RELEASES + "/download/" + tag + "/" + name)
        matches = [asset for asset in raw if isinstance(asset, dict) and asset.get("name") == name
                   and asset.get("browser_download_url") in urls
                   and type(asset.get("size")) is int and 0 < asset["size"] <= limit]
        return matches[0] if len(matches) == 1 else None

    def check(self, *, force=False, announce=None):
        with self._lock:
            mode, variant = self._deployment()
            now = monotonic()
            status = self._cached["status"] if self._cached else None
            if status in ("offline", "error"):
                ttl = 0 if force else FAILURE_CACHE_TTL
            else:
                ttl = 5 if force else (RATE_LIMIT_CACHE_TTL if status == "rate_limited" else CACHE_TTL)
            if self._cached is not None and now - self._at < ttl:
                info = dict(self._cached, cached=True)
                if (mode, variant) != (info["deployment_mode"], info["variant"]):
                    info.update(deployment_mode=mode, variant=variant, asset=None, sha256_status="unavailable")
                return info
            result = dict(status="ok", current_version=__version__, latest_version=None,
                          update_available=False, deployment_mode=mode, variant=variant, asset=None,
                          sha256_status="unavailable", checked_at=int(time()), cached=False)
            self._offer = None
            try:
                raw = json.loads(_fetch(LATEST, 512 << 10))
                if not isinstance(raw, dict):
                    raise ValueError()
                tag = raw.get("tag_name")
                version = parse_semver(tag)
                if not version or not version[3] or raw.get("draft") is not False or raw.get("prerelease") is not False:
                    raise ValueError()
                latest = tag.removeprefix("v")
                notes = raw.get("body")
                result.update(latest_version=latest, update_available=is_newer_version(latest),
                              release_url=RELEASES + "/tag/" + quote(tag, safe=".-"),
                              release_notes=notes[:2400].strip() if isinstance(notes, str) else "")
                if variant:
                    filename = (f"HyperADE-{latest}-win-x64-{variant}-Setup.exe" if mode == "installer"
                                else f"HyperADE-{tag}-win-x64-{variant.lower()}.zip")
                    manifest = self._asset(raw.get("assets"), tag, MANIFEST, 1 << 20)
                    artifact = self._asset(raw.get("assets"), tag, filename, MAX_ASSET)
                    if manifest and artifact and result["update_available"]:
                        self._offer = mode, variant, latest, artifact, manifest
                        result.update(asset={"name": filename, "size": artifact["size"]},
                                      sha256_status="manifest_available")
                    elif result["update_available"]:
                        result["sha256_status"] = "missing_manifest" if not manifest else "missing_asset"
            except HTTPError as exc:
                result["status"] = "rate_limited" if exc.code in (403, 429) else "error"
                exc.close()
            except (URLError, OSError, TimeoutError):
                result["status"] = "offline"
            except (ValueError, TypeError, RecursionError):
                result["status"] = "error"
            self._cached, self._at = result, monotonic()
            latest = result["latest_version"]
            if announce and result["update_available"] and latest != self._notified:
                announce("system.update_available", {"latest_version": latest})
                self._notified = latest
            return dict(result)

    def prepare(self, target, *, progress=lambda _stage, _pct: None):
        mode, variant = self._deployment()
        if mode.startswith("source"):
            raise ValueError("source_update_manual_only")
        if not is_newer_version(target) or not self.stage:
            raise ValueError("invalid_update_version")
        with self._lock:
            offer = self._offer if monotonic() - self._at < CACHE_TTL else None
        if not offer or offer[:3] != (mode, variant, target):
            raise ValueError("check_update_first")
        if not self._apply.acquire(blocking=False):
            raise ValueError("update_busy")
        try:
            return self._stage_offer(offer, progress)
        finally:
            self._apply.release()

    def _stage_offer(self, offer, progress):
        mode, variant, target, artifact, manifest = offer
        stage = self.stage
        root, staged = self.root.resolve(), stage.resolve()
        if _overlap(staged, self.hub_data) or _overlap(staged, root) or _overlap(root, self.hub_data):
            raise ValueError("unsafe_update_directory")
        # LOCALAPPDATA already exists. Create only the two known descendants.
        _plain_directory(stage.parent.parent)
        stage.parent.mkdir(exist_ok=True)
        _plain_directory(stage.parent)
        stage.mkdir(exist_ok=True)
        _plain_directory(stage)
        folder = Path(tempfile.mkdtemp(prefix="stage-", dir=stage))
        sums_path, file_path = folder / MANIFEST, folder / artifact["name"]
        try:
            raw = _fetch(manifest["browser_download_url"], 1 << 20, asset=True, total=manifest["size"])
            expected = checksum(raw, artifact["name"])
            with sums_path.open("xb") as out:
                out.write(raw)
            last = -1

            def report(pct):
                nonlocal last
                if pct // 5 != last:
                    progress("downloading", pct)
                    last = pct // 5

            report(0)
            with file_path.open("xb") as out:
                actual = _fetch(artifact["browser_download_url"], MAX_ASSET, asset=True, output=out,
                                total=artifact["size"], progress=report)
            progress("verifying", 100)
            if not hmac.compare_digest(actual, expected):
                raise ValueError("update_checksum_mismatch")
            progress("verified", 100)
            return dict(status="ready_for_shell", version=target, mode=mode, variant=variant,
                        stage=folder.name, artifact_name=artifact["name"], sha256=expected)
        except Exception:
            file_path.unlink(missing_ok=True)
            sums_path.unlink(missing_ok=True)
            folder.rmdir()
            raise
