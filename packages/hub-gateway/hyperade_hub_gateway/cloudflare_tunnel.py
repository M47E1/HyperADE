"""Own one cloudflared connector and repair its connection without extra dependencies."""

import base64
import binascii
import http.client
import ipaddress
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from uuid import UUID

from hyperade_adapter_base.discovery import find_cli
from hyperade_adapter_base.process import close_process_tree, start_process_group
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import decode_json

_TOKEN_LIMIT = 8192
_FIXED_EDGES = ("198.41.192.167:7844", "198.41.200.13:7844", "198.41.192.7:7844", "198.41.200.23:7844")
_VERSION = re.compile(r"(?m)^cloudflared version ([0-9]{4}\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.]+)?)\b")
_PHYSICAL_IPS = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$physical = @(Get-NetAdapter -Physical | Where-Object {
    $_.Status -eq 'Up' -and ($_.Name + ' ' + $_.InterfaceDescription) -notmatch
    'Virtual|Hyper-V|Tailscale|VMware|Loopback|vEthernet|Bluetooth|TAP|WireGuard|Meta|Wintun|\bTUN\b|VPN'
} | Select-Object -ExpandProperty ifIndex)
$best = @()
try {
    $best = @(Find-NetRoute -RemoteIPAddress 198.41.192.167 | ForEach-Object { $_.IPAddress })
} catch {}
Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.InterfaceIndex -in $physical -and $_.AddressState -eq 'Preferred' -and -not $_.SkipAsSource
} | Sort-Object @{Expression={if ($_.IPAddress -in $best) { 0 } else { 1 }}}, InterfaceIndex, IPAddress |
    Select-Object -ExpandProperty IPAddress
"""


def _cli_locations():
    if os.name != "nt":
        return [Path(p) / "cloudflared" for p in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")]
    locations = []
    for name, parts in (
        ("ProgramFiles(x86)", ("cloudflared",)), ("ProgramFiles", ("cloudflared",)),
        ("ProgramFiles", ("WinGet", "Links")),
        ("LOCALAPPDATA", ("Microsoft", "WinGet", "Links")),
    ):
        directory = Path(os.environ.get(name, ""))
        if directory.is_absolute():
            locations.append(directory.joinpath(*parts, "cloudflared.exe"))
    return locations


def _foreground_flags():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _child_env():
    return {key: value for key, value in os.environ.items() if not key.upper().startswith("TUNNEL_")}


def detect_cloudflared():
    command = ("winget install --id Cloudflare.cloudflared -e" if os.name == "nt" else
               "brew install cloudflared" if sys.platform == "darwin" else
               "https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/")
    path = find_cli("cloudflared")
    if path and os.name == "nt" and Path(path).suffix.lower() != ".exe":
        path = find_cli("cloudflared", windows_suffixes=(".exe",))
    if not path or not Path(path).is_absolute():
        path = None
        for candidate in _cli_locations():
            try:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    path = str(candidate)
                    break
            except OSError:
                continue
    version = None
    if path:
        try:
            result = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=3, env=_child_env(), **_foreground_flags())
            match = _VERSION.search(result.stdout[:512].decode("ascii", "replace"))
            if result.returncode == 0 and match:
                version = match[1]
        except (OSError, subprocess.SubprocessError):
            pass
    return dict(found=bool(path), path_hint=path, version=version, install_cmd=command)


def validate_token(raw):
    """Return stripped token and normalized tunnel UUID; never echo invalid input."""
    try:
        if not isinstance(raw, str) or len(raw) > _TOKEN_LIMIT:
            raise ValueError
        token = raw.strip()
        binary = base64.b64decode(token, validate=True)
        if base64.b64encode(binary).decode("ascii") != token:
            raise ValueError
        payload = decode_json(binary, max_bytes=_TOKEN_LIMIT)
        if (not isinstance(payload, dict) or not isinstance(payload.get("t"), str)
                or not all(isinstance(payload.get(name), str) and payload[name].strip() for name in ("a", "s"))):
            raise ValueError
        return token, str(UUID(payload["t"]))
    except (ValueError, binascii.Error, RecursionError):
        raise ValueError("Invalid Cloudflare Tunnel token") from None


def physical_ipv4():
    if os.name != "nt":
        return ()
    system = Path(os.environ.get("SystemRoot", ""))
    if not system.is_absolute():
        return ()
    shell = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", _PHYSICAL_IPS],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=True, timeout=4, env=_child_env(), **_foreground_flags())
    except (OSError, subprocess.SubprocessError):
        return ()
    addresses = []
    for line in result.stdout[:16384].decode("ascii", "replace").splitlines():
        try:
            address = ipaddress.IPv4Address(line.strip())
        except ValueError:
            continue
        if not (address.is_loopback or address.is_link_local or address.is_unspecified):
            addresses.append(str(address))
    return tuple(dict.fromkeys(addresses))


def _candidates(addresses):
    return ([("physical-primary" if i == 0 else "physical-alternate", ip, True)
             for i, ip in enumerate(addresses)] + [("unbound-fixed", "", True), ("unbound-dns", "", False)])


def _metrics_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _ReadySocket(socket.socket):
    def __init__(self, deadline, stop):
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self.deadline, self.stop = deadline, stop
        self.settimeout(.1)

    def recv_into(self, buffer, *args):
        # SocketIO uses this for both headers and body, even after HTTPConnection
        # detaches the socket. Check the total budget across successful reads.
        while not self.stop.is_set():
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                break
            self.settimeout(min(.1, remaining))
            try:
                return super().recv_into(buffer, *args)
            except TimeoutError:
                continue
        raise TimeoutError("Cloudflare readiness probe ended")


class _ReadyProbe:
    def __init__(self):
        self.lock, self.sock, self.stopped = Lock(), None, Event()

    @staticmethod
    def _interrupt(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def stop(self):
        with self.lock:
            self.stopped.set()
            self._interrupt(self.sock)

    def check(self, port):
        budget = 2
        deadline = monotonic() + budget
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=budget)
        # Register the raw socket before connect; HTTPConnection can detach it
        # on a close-delimited response while HTTPResponse is still reading it.
        with self.lock:
            if self.stopped.is_set():
                return 0
            sock = self.sock = conn.sock = _ReadySocket(deadline, self.stopped)
        try:
            sock.connect(("127.0.0.1", port))
            conn.request("GET", "/ready")
            with conn.getresponse() as response:
                if response.status == 200:
                    payload = decode_json(response.read(4097), max_bytes=4096)
                    count = payload.get("readyConnections") if isinstance(payload, dict) else None
                    if type(count) is int and count > 0 and monotonic() < deadline and not self.stopped.is_set():
                        return count
        except (ValueError, OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
            sock.close()
            with self.lock:
                self.sock = None
        return 0


def ready_connections(port):
    return _ReadyProbe().check(port)


@dataclass
class _Watch:
    stop: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    child: object = None
    worker: Thread | None = None
    ready: _ReadyProbe = field(default_factory=_ReadyProbe)
    reaped: Event = field(default_factory=Event)

    def __post_init__(self):
        self.reaped.set()


class CloudflareTunnel:
    def __init__(self, data_dir, *, poll_interval=15, backoff=(15, 30, 60),
                 detect=detect_cloudflared, addresses=physical_ipv4, probe=None,
                 launch=start_process_group, reap=close_process_tree):
        directory = Path(data_dir) / ".hyperade-private"
        self.token_path, self.config_path = directory / "cf-tunnel.token", directory / "cf-tunnel.yml"
        self.interval, self.backoff = poll_interval, tuple(backoff)
        self._detect, self._addresses, self._probe, self._launch, self._reap = detect, addresses, probe, launch, reap
        self._lock = Lock()
        self._scan = None
        self._watch = None
        self._last = None
        self._closed = False
        self._runtime = self._idle()

    @staticmethod
    def _idle():
        return dict(running=False, ready=False, ready_connections=0, tier=None, attempts=0, last_error=None)

    def scan(self, *, force=False):
        with self._lock:
            cached = self._scan
        if force or cached is None:
            cached = self._detect()
            with self._lock:
                self._scan = cached
        return dict(cached)

    def status(self):
        scan = self.scan()
        with self._lock:
            return dict(self._runtime, cloudflared_found=scan["found"], cloudflared_version=scan["version"],
                        install_cmd=scan["install_cmd"])

    def save_token(self, raw):
        token, _ = validate_token(raw)
        with private_directory(self.token_path.parent, create=True):
            write_private(self.token_path, token.encode("ascii"))

    def stored_token(self):
        try:
            with private_directory(self.token_path.parent):
                return validate_token(read_private(self.token_path, max_bytes=_TOKEN_LIMIT).decode("ascii"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise ValueError("Cannot read private Cloudflare Tunnel token") from None

    def start(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("Cloudflare tunnel is closed")
            if self._watch is not None:
                return
            previous = self._last
        if previous is not None:
            previous.worker.join(1.2)
            if previous.worker.is_alive():
                raise RuntimeError("Previous Cloudflare watchdog is still stopping")
        if self.stored_token() is None:
            raise ValueError("Cloudflare Tunnel token is missing")
        path = self.scan()["path_hint"]
        if path is None:
            raise ValueError("cloudflared is unavailable")
        # A neutral private config keeps operator-global defaults out of every tier.
        with private_directory(self.config_path.parent, create=True):
            write_private(self.config_path, b"{}\n")
        with self._lock:
            if self._closed:
                raise RuntimeError("Cloudflare tunnel is closed")
            if self._watch is not None:
                return
            if self._last is not previous and self._last.worker.is_alive():
                raise RuntimeError("Previous Cloudflare watchdog is still stopping")
            previous = self._last
            watch = _Watch()
            self._watch = self._last = watch
            self._runtime = dict(self._idle(), running=True)
            try:
                # Explicit stop wakes this worker; it drains owned children even during interpreter shutdown.
                watch.worker = Thread(target=self._run, args=(watch, path), name="cloudflare-tunnel", daemon=False)
                watch.worker.start()
            except RuntimeError:
                self._last = previous
                self._watch, self._runtime = None, self._idle()
                watch.done.set()
                raise

    def close(self):
        with self._lock:
            self._closed = True
        self.stop()

    def stop(self):
        with self._lock:
            watch, self._watch = self._watch, None
            self._runtime = self._idle()
            if watch:
                watch.stop.set()
                watch.ready.stop()
                if watch.child is not None:
                    child = watch.child
                    try:
                        Thread(target=self._reap_child, args=(watch, child), daemon=False).start()
                    except RuntimeError:
                        pass  # The watchdog still owns and reaps the child.
                    else:
                        watch.child = None
        if watch:
            watch.worker.join(1.2)

    def _reap_child(self, watch, child):
        try:
            self._reap(child, 1)
        except OSError:
            self._update(watch, last_error="cloudflared_cleanup_failed")
        finally:
            watch.reaped.set()

    def _finish_child(self, watch):
        with self._lock:
            child, watch.child = watch.child, None
        if child is not None:
            self._reap_child(watch, child)
        else:
            watch.reaped.wait()  # Stop may have moved cleanup to a separate worker.

    def _update(self, watch, **changes):
        with self._lock:
            if watch is self._watch:
                self._runtime.update(changes)

    def _command(self, path, port, ip, fixed):
        argv = [path, "tunnel", "--no-autoupdate", "--no-prechecks", "--protocol", "http2",
                "--edge-ip-version", "4", "--metrics", f"127.0.0.1:{port}", "--config", str(self.config_path)]
        argv += ["--edge-bind-address", ip] if ip else ["--edge-bind-address="]
        if fixed:
            for edge in _FIXED_EDGES:
                argv.extend(("--edge", edge))
        return argv + ["run", "--token-file", str(self.token_path)]

    def _run(self, watch, path):
        stop = watch.stop
        try:
            if stop.is_set():
                return
            addresses = self._addresses()
            index = failures = attempts = 0
            env = _child_env()
            while not stop.is_set():
                candidates = _candidates(addresses)
                tier, ip, fixed = candidates[index]
                attempts += 1
                self._update(watch, tier=tier, attempts=attempts, ready=False, ready_connections=0)
                child = None
                try:
                    port = _metrics_port()
                    if stop.is_set():
                        break
                    child = self._launch(subprocess.Popen, self._command(path, port, ip, fixed),
                                         hide_window=True, env=env, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with self._lock:
                        watch.reaped.clear()
                        watch.child = child
                    healthy = unhealthy = drift = 0
                    changed = addresses
                    while not stop.wait(self.interval):
                        if child.poll() is not None:
                            error = "cloudflared_exited"
                            break
                        current = self._addresses()
                        drift = drift + 1 if current != addresses and current == changed else int(current != addresses)
                        changed = current
                        if drift >= 2:
                            addresses, error = changed, "physical_ipv4_changed"
                            break
                        count = watch.ready.check(port) if self._probe is None else self._probe(port)
                        if stop.is_set():
                            break
                        if count:
                            healthy, unhealthy = healthy + 1, 0
                            if healthy >= 4:
                                failures = 0
                            self._update(watch, ready=True, ready_connections=count, last_error=None)
                        else:
                            healthy, unhealthy = 0, unhealthy + 1
                            self._update(watch, ready=False, ready_connections=0)
                            if unhealthy >= 4:
                                error = "cloudflared_not_ready"
                                break
                except (OSError, subprocess.SubprocessError):
                    error = "cloudflared_launch_failed"
                finally:
                    if child is not None:
                        self._update(watch, ready=False, ready_connections=0)
                        self._finish_child(watch)
                if stop.is_set():
                    break
                current_tiers = _candidates(addresses)
                index = (index + 1) % len(current_tiers)
                self._update(watch, ready=False, ready_connections=0, last_error=error)
                delay = self.backoff[min(failures, len(self.backoff) - 1)]
                failures += 1
                stop.wait(delay)
        finally:
            self._update(watch, running=False, ready=False, ready_connections=0)
            watch.done.set()
