"""Owner-managed SSH hosts. OpenSSH owns credentials; the Hub owns both SSH processes."""

import hashlib
import http.client
import importlib.util
import os
import re
import secrets
import shlex
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from threading import Event, Thread, Timer, current_thread
from time import monotonic

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.discovery import find_cli
from hyperade_adapter_base.process import start_process_group, terminate_process
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_mesh_auth import format_public_key, parse_public_key
from hyperade_protocol import ADAPTER_IDS, decode_json, encode_json, validate_node_id
from hyperade_state_store import search

from .remote import RemoteNode, reply


SSH_ROOT = "/api/mesh/ssh"
SSH_DELETE = re.compile(SSH_ROOT + r"/([a-z0-9][a-z0-9_-]{0,31})")
_RECONNECT = re.compile(SSH_DELETE.pattern + "/reconnect")
_HOST = re.compile(r"[A-Za-z0-9._:@\[\]-]{1,253}")
_USER = re.compile(r"[A-Za-z0-9._-]{1,64}")
_LOOPBACK = "127.0.0.1"
_BACKOFF = (2, 5, 15, 30)
_ALIVE = ("-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
_VERSION = "import sys; print(sys.version_info[:2])"

# OpenSSH joins the remote argv into a shell command. Quote only fixed Python
# programs; no host, user, display name or local path ever enters those programs.
_CACHE = """\
import hashlib, os, sys
from pathlib import Path
directory = Path.home() / ".cache" / "hyperade" / "agent"
if any(path.is_symlink() for path in (directory, directory.parent, directory.parent.parent)):
    raise SystemExit(1)
"""
_DIGEST = _CACHE + """\
expected = sys.argv[1]
target = directory / (expected + ".pyz")
def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(65536), b""):
            sha.update(block)
    return sha.hexdigest()
"""
_CHECK = _DIGEST + """\
print(digest(target) if not target.is_symlink() and target.is_file() else "missing")
"""
_UPLOAD = _DIGEST + """\
import shutil, tempfile
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
fd, name = tempfile.mkstemp(dir=directory)
try:
    with os.fdopen(fd, "wb") as dest:
        shutil.copyfileobj(sys.stdin.buffer, dest, 65536)
        dest.flush()
        os.fsync(dest.fileno())
    actual = digest(Path(name))
    if actual != expected:
        raise SystemExit(1)
    os.replace(name, target)
    print(actual)
finally:
    Path(name).unlink(missing_ok=True)
"""
_CLEANUP = _CACHE + """\
import shutil
if directory.exists():
    shutil.rmtree(directory)
"""


@cache
def _build():
    # Source checkout only: do not search the working directory or import a
    # similarly named script from PATH in a packaged Hub.
    package = Path(__file__).resolve().parent
    if package.parent.name != "hub-gateway" or package.parents[1].name != "packages":
        raise _error("ssh_builder_unavailable", 503)
    script = package.parents[2] / "scripts" / "build_node_pyz.py"
    if not script.is_file() or script.resolve() != script:
        raise _error("ssh_builder_unavailable", 503)
    spec = importlib.util.spec_from_file_location("build_node_pyz", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_node_pyz_bytes()


def _valid_user(value):
    return isinstance(value, str) and not value.startswith("-") and _USER.fullmatch(value)


def _valid_host(value):
    if not isinstance(value, str) or not _HOST.fullmatch(value):
        return False
    # Support user@host but not URI user:password syntax or an option after @.
    user, sep, host = value.rpartition("@")
    return bool(host and not host.startswith("-") and (not sep or _valid_user(user)))


def parse_ssh_config_hosts(path=None) -> list[str]:
    config = Path(path) if path is not None else Path.home() / ".ssh" / "config"
    hosts = {}
    try:
        with config.open(encoding="utf-8-sig", errors="replace") as lines:
            for line in lines:
                match = re.match(r"^\s*Host(?:\s*=\s*|\s+)(.*)", line, re.I)
                if not match:
                    continue  # No Include expansion, Match execution or identity lookup.
                try:
                    aliases = shlex.split(match[1], comments=True)
                except ValueError:
                    continue
                for alias in aliases:
                    if _valid_host(alias):
                        hosts[alias] = None
    except FileNotFoundError:
        pass
    return list(hosts)


def _port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Invalid port")
    return value


def _spec(value, *, require_name=False):
    if not isinstance(value, dict) or value.keys() - {"id", "host", "port", "user", "name"}:
        raise ValueError("Invalid SSH settings")
    host = value.get("host")
    if not _valid_host(host):
        raise ValueError("Invalid SSH host")
    result = {"host": host, "port": _port(value.get("port", 22))}
    if "user" in value:
        user = value["user"]
        if not _valid_user(user):
            raise ValueError("Invalid SSH user")
        result["user"] = user
    if require_name or "name" in value:
        name = value.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or not name.isprintable():
            raise ValueError("Invalid SSH name")
        result["name"] = name
    if "id" in value:
        result["id"] = validate_node_id(value["id"])
    return result


def _error(code, status=502):
    return AdapterError(status, code, "SSH host operation failed")


def _ssh_error(stderr, fallback):
    detail = stderr.lower()
    if any(s in detail for s in (b"host key verification failed", b"host identification has changed",
                                 b"unknown host key", b"strict checking")):
        return _error("unknown_host_key")
    if any(s in detail for s in (b"permission denied", b"authentication failed", b"no supported authentication")):
        return _error("ssh_auth_required")
    return _error(fallback)


@contextmanager
def _deadline(child, seconds):
    # A Windows pipe cannot use select; even a blocked stdin write must be cancellable.
    timer = Timer(seconds, terminate_process, args=(child, 1))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


@dataclass
class _Link:
    spec: dict
    saved: bool
    stop: Event = field(default_factory=Event)
    ready: Event = field(default_factory=Event)
    error: str | None = None
    worker: Thread | None = None
    online_since: float | None = None


class SshNodeManager:
    """One cancellable supervisor per entry; no network handshake holds the mesh lock."""

    def __init__(self, hub, *, ssh_bin="ssh", pyz_builder=_build):
        self.hub, self.ssh_bin, self.pyz_builder = hub, ssh_bin, pyz_builder
        self.path = hub.data / "ssh-nodes.json"
        self._links, self._children, self._workers = {}, {}, set()
        self._closed = False
        self._load_error = False

    def __contains__(self, node_id):
        return node_id in self._links

    def _live(self, link=None):
        if self.hub.demo_mode:
            raise _error("setup_disabled_in_demo", 409)
        if self._closed or self.hub.closed.is_set() or link and link.stop.is_set():
            raise _error("ssh_stopped", 503)
        if self._load_error:
            raise _error("ssh_registry_unavailable", 503)

    def _reserve(self, spec, *, saved):
        node_id = spec["id"]
        if (node_id == self.hub.local_id or node_id in self._links or node_id in self.hub.remote
                or any(p["id"] == node_id for p in self.hub.registry["nodes"])
                or self.hub.ephemeral.get(node_id) is not None):
            raise _error("node_id_already_registered", 409)
        link = self._links[node_id] = _Link(spec, saved)
        return link

    def restore(self):
        with self.hub.lock, self.hub.ephemeral.cv:
            if self._closed or self.hub.demo_mode or self._links:
                return
            self._load_error = False
            try:
                self.path.lstat()
                registry = decode_json(read_private(self.path, max_bytes=1 << 20))
                if (not isinstance(registry, dict) or registry.keys() != {"schema", "nodes"}
                        or type(registry["schema"]) is not int or registry["schema"] != 1
                        or not isinstance(registry["nodes"], list)):
                    raise ValueError("Invalid SSH registry")
                for row in registry["nodes"]:
                    self._reserve(_spec(row, require_name=True), saved=True)
            except FileNotFoundError:
                return
            except (OSError, KeyError, ValueError, TypeError, AdapterError):
                # A damaged/private registry must not prevent local Hub startup or be overwritten.
                self._links.clear()
                self._load_error = True
                return
            for link in self._links.values():
                self._start(link)

    def _save(self, *, adding=None, removing=None):
        data = encode_json({"schema": 1, "nodes": [link.spec for link in self._links.values()
                                                  if link is not removing and (link.saved or link is adding)]})
        if len(data) > 1 << 20:
            raise _error("ssh_registry_full", 409)
        write_private(self.path, data)

    def rows(self):
        # Do not expose SSH aliases or login names through general mesh state.
        with self.hub.lock:
            return [{"id": key, "name": link.spec["name"], "transport": "ssh"}
                    for key, link in self._links.items() if link.saved]

    def _describe(self, link):
        client = self.hub.remote.get(link.spec["id"])
        return dict(link.spec, transport="ssh", online=bool(client and client.connected), error=link.error)

    def _argv(self, spec, options, accept):
        if type(accept) is not bool:
            raise ValueError("Expected a boolean host key decision")
        exe = self.ssh_bin
        if exe == "ssh":
            exe = find_cli("ssh", windows_suffixes=(".exe",))
            if not exe:
                raise _error("ssh_unavailable", 503)
        argv = list(exe) if isinstance(exe, (list, tuple)) else [os.fspath(exe)]
        argv.extend(("-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                     "-o", "StrictHostKeyChecking=" + ("accept-new" if accept else "yes"),
                     "-T", "-o", "ControlPath=none", "-o", "ForwardAgent=no", "-o", "PermitLocalCommand=no",
                     *options, "-p", str(spec["port"])))
        if "user" in spec:
            argv.extend(("-l", spec["user"]))
        return [*argv, "--", spec["host"]]

    @contextmanager
    def _child(self, spec, command=(), *, link=None, options=(), accept=False, capture=False):
        if command:
            options = (*options, "-o", "ClearAllForwardings=yes")
        argv = self._argv(spec, options, accept)
        with self.hub.lock:
            self._live(link)
            try:
                # The shared launcher assigns suspended children to _winjob on Windows
                # and creates an owned process group on POSIX.
                child = start_process_group(
                    subprocess.Popen, [*argv, *command], hide_window=True,
                    stdin=subprocess.PIPE if command else subprocess.DEVNULL,
                    stdout=subprocess.PIPE if command else subprocess.DEVNULL,
                    stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
                    env={k: v for k, v in os.environ.items() if not k.upper().startswith("HYPERADE_")})
            except OSError:
                raise _error("ssh_unavailable", 503) from None
            self._children[child] = link
        try:
            yield child
        finally:
            terminate_process(child, 1)
            with self.hub.lock:
                self._children.pop(child, None)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()

    def _run(self, spec, program, *args, link=None, accept=False, data=None, error="ssh_bootstrap_failed"):
        command = ["python3", "-c", shlex.quote(program), *args]
        with self._child(spec, command, link=link, accept=accept, capture=True) as child:
            def read(pipe):
                result = pipe.read(8193)
                if len(result) > 8192:
                    terminate_process(child, 1)
                    raise _error(error)
                return result

            try:
                with _deadline(child, 60 if data else 15), ThreadPoolExecutor(max_workers=2) as readers:
                    stdout = readers.submit(read, child.stdout)
                    stderr = readers.submit(read, child.stderr)
                    with child.stdin:
                        if data:
                            child.stdin.write(data)
                    code = child.wait()
                    diagnostic = stderr.result()
                    if code:
                        raise _ssh_error(diagnostic, error)
                    return stdout.result().strip()
            except OSError:
                raise _error(error) from None

    def probe(self, spec, accept_new_host_key=False, *, _link=None):
        raw = self._run(_spec(spec), _VERSION, link=_link, accept=accept_new_host_key, error="ssh_probe_failed")
        match = re.fullmatch(rb"\(([0-9]{1,3}),\s*([0-9]{1,3})\)", raw)
        if not match:
            raise _error("ssh_probe_failed")
        version = tuple(map(int, match.groups()))
        if version < (3, 10):
            raise _error("remote_python_too_old")
        return {"ok": True, "python_version": list(version)}

    def ensure_remote_pyz(self, spec, pyz_bytes, sha256_hex, *, _link=None):
        spec = _spec(spec)
        if hashlib.sha256(pyz_bytes).hexdigest() != sha256_hex:
            raise _error("ssh_checksum_mismatch")
        expected = sha256_hex.encode("ascii")
        if self._run(spec, _CHECK, sha256_hex, link=_link) != expected:
            if self._run(spec, _UPLOAD, sha256_hex, link=_link, data=pyz_bytes,
                         error="ssh_checksum_mismatch") != expected:
                raise _error("ssh_checksum_mismatch")
        return f"~/.cache/hyperade/agent/{sha256_hex}.pyz"

    @staticmethod
    def _bound(agent):
        with _deadline(agent, 20):
            line = agent.stdout.readline(4097)
        if not line.endswith(b"\n"):
            raise _error("ssh_agent_failed")
        info = decode_json(line, max_bytes=4096)
        if not isinstance(info, dict) or info.get("host") != _LOOPBACK:
            raise _error("ssh_agent_failed")
        return (_port(info["port"]), validate_node_id(info["node_id"]),
                format_public_key(parse_public_key(info["public_key"])))

    def _serve(self, link, accept):
        spec = link.spec
        self.probe(spec, accept, _link=link)
        # An explicit first-use decision applies only to the probe. Even the
        # first upload must now match a known host key, as must every retry.
        path = self.ensure_remote_pyz(spec, *self.pyz_builder(), _link=link)
        hub_identity = self.hub._self(pairing=True)
        hub_key = hub_identity["public_key"]
        command = ["python3", path, "--host", _LOOPBACK, "--port", "0", "--parent-stdin",
                   "--parent-stdin-grace", "120", "--ephemeral-peer", hub_key, "--node-id", spec["id"]]
        with self._child(spec, command, link=link, options=_ALIVE) as agent:
            remote_port, remote_id, public_key = self._bound(agent)
            if public_key == hub_key:
                raise _error("ssh_agent_failed")
            with socket.socket() as sock:
                sock.bind((_LOOPBACK, 0))
                port = sock.getsockname()[1]
            forward = ("-N", "-o", "ExitOnForwardFailure=yes", *_ALIVE, "-L",
                       f"{_LOOPBACK}:{port}:{_LOOPBACK}:{remote_port}")
            with self._child(spec, link=link, options=forward) as tunnel:
                peer = dict(id=remote_id, route_id=spec["id"], name=spec["name"], transport="ssh",
                            tailscale_ip=_LOOPBACK, port=port, public_key=public_key, adapters=ADAPTER_IDS)
                client = RemoteNode(peer, hub_identity["id"], self.hub.seed,
                                    on_connection_change=self.hub._remote_connection_changed)
                try:
                    self._monitor(link, client, agent, tunnel)
                finally:
                    with self.hub.lock:
                        if self.hub.remote.get(spec["id"]) is client:
                            del self.hub.remote[spec["id"]]
                            self.hub._mesh_changed()
                    client.close()
                    if hasattr(client, "pump"):
                        client.pump.join(timeout=2)

    def _monitor(self, link, client, agent, tunnel):
        node_id = link.spec["id"]
        deadline = monotonic() + 12
        # A successful TCP connect is not evidence that we own the port. Require
        # the pinned Mesh handshake and a signed status request before routing.
        while True:
            self._live(link)
            if agent.poll() is not None or tunnel.poll() is not None or monotonic() >= deadline:
                raise _error("ssh_forward_failed")
            try:
                client.refresh_adapters()
                break
            except (ConnectionRefusedError, TimeoutError):
                link.stop.wait(.1)
        with self.hub.lock:
            self._live(link)
            if agent.poll() is not None or tunnel.poll() is not None:
                raise _error("ssh_forward_failed")
            if not link.saved:
                self._save(adding=link)
                link.saved = True
            self.hub.remote[node_id] = client
            client.pump = Thread(target=self.hub._pump, args=(node_id, client.events, client), daemon=True)
            client.pump.start()
            link.error = None
            link.online_since = monotonic()
            link.ready.set()
            self.hub._mesh_changed()
        last_online = monotonic()
        while not link.stop.wait(.25):
            if client.connected:
                last_online = monotonic()
            if agent.poll() is not None or tunnel.poll() is not None or monotonic() - last_online > 45:
                raise _error("ssh_disconnected")

    def _supervise(self, link, accept):
        attempt = 0
        try:
            while not link.stop.is_set():
                link.online_since = None
                try:
                    self._serve(link, accept)
                    return
                except AdapterError as exc:
                    error = exc.code
                except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
                    error = "ssh_connect_failed"
                with self.hub.lock:
                    if link.stop.is_set():
                        return
                    link.error = error
                    if not link.saved:
                        return
                    link.ready.set()
                accept = False
                if link.online_since is not None and monotonic() - link.online_since > _BACKOFF[-1]:
                    attempt = 0
                if link.stop.wait(_BACKOFF[attempt]):
                    return
                attempt = min(attempt + 1, len(_BACKOFF) - 1)
        finally:
            with self.hub.lock:
                node_id = link.spec["id"]
                if not link.saved and self._links.get(node_id) is link:
                    del self._links[node_id]
                self._workers.discard(current_thread())
                link.ready.set()

    def _start(self, link, accept=False):
        link.worker = Thread(target=self._supervise, args=(link, accept), daemon=True)
        link.worker.start()
        self._workers.add(link.worker)

    def _result(self, link):
        link.ready.wait()
        with self.hub.lock:
            self._live(link)
            if link.error or not link.saved:
                raise _error(link.error or "ssh_connect_failed")
            return self._describe(link)

    def connect(self, spec, accept_new_host_key=False):
        spec = _spec(spec, require_name=True)
        spec.setdefault("id", "ssh-" + secrets.token_hex(8))
        if type(accept_new_host_key) is not bool:
            raise ValueError("Expected a boolean host key decision")
        with self.hub.lock, self.hub.ephemeral.cv:
            self._live()
            link = self._reserve(spec, saved=False)
            self._start(link, accept_new_host_key)
        return self._result(link)

    def _get(self, node_id):
        self._live()
        link = self._links.get(validate_node_id(node_id))
        if link is None:
            raise _error("not_found", 404)
        return link

    def _cancel(self, link):
        link.stop.set()
        client = self.hub.remote.pop(link.spec["id"], None)
        if client:
            client.close()
        for child, owner in self._children.items():
            if owner is link:
                terminate_process(child, 1)

    def reconnect(self, node_id):
        with self.hub.lock:
            old = self._get(node_id)
            if not old.saved:
                raise _error("ssh_connecting", 409)
            self._cancel(old)
            link = self._links[node_id] = _Link(old.spec, True)
            self._start(link)
        old.worker.join()
        return self._result(link)

    def remove(self, node_id, cleanup_remote=False):
        if type(cleanup_remote) is not bool:
            raise ValueError("Expected a boolean cleanup decision")
        with self.hub.lock:
            link = self._get(node_id)
            if link.saved:
                self._save(removing=link)
            self._cancel(link)
            del self._links[node_id]
            if link.saved:
                search.update(self.hub.store, search.purge_nodes, {node_id})
                self.hub._mesh_changed()
        link.worker.join()
        if cleanup_remote:
            self._run(link.spec, _CLEANUP, error="ssh_cleanup_failed")
        return {"removed": True, "node_id": node_id, "cleanup_remote": cleanup_remote}

    def pause(self):
        with self.hub.lock:
            for link in self._links.values():
                self._cancel(link)
            self._links.clear()
            for child, owner in self._children.items():
                if owner is None:
                    terminate_process(child, 1)

    def close(self):
        with self.hub.lock:
            self._closed = True
            self.pause()
            workers = tuple(self._workers)
        for worker in workers:
            worker.join()

    def route(self, method, path, query, payload):
        self._live()
        if method == "DELETE" and (match := SSH_DELETE.fullmatch(path)):
            if query not in ("", "cleanup_remote=0", "cleanup_remote=1"):
                raise ValueError("Invalid cleanup request")
            return reply(self.remove(match[1], cleanup_remote=query == "cleanup_remote=1"))
        if query:
            raise ValueError("Unexpected SSH query")
        if method == "GET":
            if path == SSH_ROOT:
                with self.hub.lock:
                    return reply({"nodes": [self._describe(link) for link in self._links.values()]})
            if path == SSH_ROOT + "/config-hosts":
                return reply({"hosts": parse_ssh_config_hosts()})
        if method == "POST":
            if path in (SSH_ROOT, SSH_ROOT + "/probe"):
                accept = payload.pop("accept_new_host_key", False)
                if path == SSH_ROOT:
                    return reply(self.connect(payload, accept), 201)
                return reply(self.probe(payload, accept))
            if match := _RECONNECT.fullmatch(path):
                if payload:
                    raise ValueError("Unexpected reconnect payload")
                return reply(self.reconnect(match[1]))
        return reply({"error": "method_not_allowed"}, 405)
