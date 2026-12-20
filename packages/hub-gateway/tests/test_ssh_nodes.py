"""Offline OpenSSH stand-in: execute the bootstrap and pyz, relay real loopback sockets."""

import errno
import hashlib
import io
import json
import os
import runpy
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, nullcontext, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from threading import Event, Timer
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch
from zipfile import ZipFile

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox.policy import sensitive_segment
from hyperade_git_diff.policy import is_sensitive_path
from hyperade_git_ops.checkpoint import _protected
from hyperade_hub_gateway import ssh_nodes as ssh
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.remote import RemoteNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_mesh_auth import ClientHandshake, SessionStore, format_public_key, generate_keypair, parse_public_key
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_state_store import search, tasks
from test_hub_gateway import TOKEN, directory_link, request, running


ROOT = Path(__file__).resolve().parents[3]
BUILDER = ROOT / "scripts" / "build_node_pyz.py"
PYTHON = [sys.executable, "-B", "-S", "-X", "utf8"]
HOST = {"host": "build-host", "user": "dev", "port": 2222, "name": "Build", "id": "box"}
IP = "127.0.0.1"
API = "/api/mesh/ssh"


def isolated_env(root):
    # No installed agent CLIs, inherited adapter configuration or package search paths.
    return {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")} | {
        k: str(root) for k in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "XDG_STATE_HOME", "PATH")}


FAKE_SSH = r'''
import errno, io, json, os, select, shlex, socket, socketserver, sys
from pathlib import Path
from types import SimpleNamespace

root = Path(__file__).parent
for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "XDG_STATE_HOME", "PATH"):
    os.environ.update({key: str(root)})
args = sys.argv[1:]
with (root / "argv").open("a", encoding="utf-8") as log:
    print(json.dumps(args), file=log)
cut = args.index("--")
options, host = args[:cut], args[cut + 1]
if host == "unknown" and not (root / "known").exists():
    if "StrictHostKeyChecking=accept-new" not in options:
        sys.exit("Host key verification failed.")
    (root / "known").touch()
if host == "locked":
    sys.exit("Permission denied (publickey). Private diagnostic.")
if host == "bad" or (root / "offline").exists():
    sys.exit("unreachable")

if "-G" in options:
    assert "ClearAllForwardings=yes" not in options
    print("\nhost", host)
    if host.endswith("forward"):
        print("  " + host.upper() + " 127.0.0.1:9000")
    sys.exit()

if "-L" in options:
    local, port, remote, dest = options[options.index("-L") + 1].split(":")
    assert local == remote == "127.0.0.1" and "-N" in options
    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.create_connection((remote, int(dest))) as upstream:
                while True:
                    for stream in select.select([upstream, self.request], [], [])[0]:
                        data = stream.recv(65536)
                        if not data:
                            return
                        (upstream if stream is self.request else self.request).sendall(data)
    with socketserver.ThreadingTCPServer((local, int(port)), Relay) as server:
        server.serve_forever()

# Model how OpenSSH concatenates the remote words, not a local argv exec.
command = shlex.split(" ".join(args[cut + 2:]))
assert "ClearAllForwardings=yes" in options
if command == ["printf", "%s", "$HOME"]:
    print("/srv/dev;bad" if host == "unsafe" else "/srv/dev", end="")
    sys.exit()
python, flag, program, *argv = command
assert flag == "-c"
fallback = {"local": "/srv/dev/.local/bin/python3", "brew": "/opt/homebrew/bin/python3",
            "unsafe": "/usr/bin/python3", "usr": "/usr/local/bin/python3"}.get(host)
if not argv and (host == "old" or (host == "brew" and python == "python3")):
    print((3, 8))
    print("/usr/bin/python3")
    print("0" * 64)
    sys.exit()
if fallback and python != fallback:
    assert not argv
    sys.exit(127)
sys.executable = fallback or "/srv/tools/python3.12"
if not fallback:
    assert python == ("python3" if not argv else sys.executable)
if host == "corrupt" and "sys.stdin" in program:
    sys.stdin = SimpleNamespace(buffer=io.BytesIO(sys.stdin.buffer.read() + b"!"))
if host in ("readonly", "write", "flush", "fsync", "replace") and argv:
    def deny(*args, **kw):
        raise PermissionError("Permission denied: /srv/hidden/.cache")
    if host in ("write", "flush"):
        original = os.fdopen
        def fdopen(fd, mode):
            stream = original(fd, mode)
            if mode == "w+b":
                setattr(stream, host, deny)
            return stream
        os.fdopen = fdopen
    else:
        setattr(os, "mkdir" if host == "readonly" else host, deny)
if host.startswith("marker-") and argv:
    original = os.fdopen
    def fdopen(fd, mode):
        stream = original(fd, mode)
        if mode == "wb":  # Fail only the lease, after uploading and verifying the archive.
            operation = host.removeprefix("marker-")
            close = stream.close
            def full(*args):
                if operation == "close":
                    close()
                raise OSError(errno.ENOSPC, "No space: /srv/hidden/.cache")
            setattr(os if operation == "fsync" else stream, operation, full)
        return stream
    os.fdopen = fdopen
if "--ephemeral-peer" in argv:
    if host == "stall":
        (root / "starting").touch()
        sys.stdin.read()
        sys.exit()
    if host == "bad-bound":
        print('{"host":"0.0.0.0","port":22}', flush=True)
        sys.stdin.read()
        sys.exit()
    if host == "wrong-id":
        argv[-1] = "other"
    if host == "changed":
        (root / ".cache" / "hyperade" / "agent" / (argv[1] + ".pyz")).write_bytes(b"changed")
sys.argv = ["-c", *argv]
exec(program)
'''


def wait_until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.025)
    return False


class PrebuiltNodeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.package = self.root / "hub/hyperade_hub_gateway"
        self.package.mkdir(parents=True)
        self.archive = self.package / "hyperade-node.pyz"
        self.checksum = self.package / "hyperade-node.pyz.sha256"
        self.data = b"packaged node"
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.archive.write_bytes(self.data)
        self.checksum.write_bytes((self.digest + "\n").encode("ascii"))

    def test_installed_and_portable_layouts(self):
        with patch.object(ssh, "__file__", str(self.package / "ssh_nodes.py")):
            self.assertEqual(ssh._build(), (self.data, self.digest))
        portable = self.root / "packages/hub-gateway/hyperade_hub_gateway"
        portable.parent.mkdir(parents=True)
        self.package.rename(portable)
        with patch.object(ssh, "__file__", str(portable / "ssh_nodes.py")):
            self.assertEqual(ssh._build(), (self.data, self.digest))

    def test_mismatch_malformed_and_missing_checksum_fail_closed(self):
        for bad in (b"0" * 64, b"z" * 64, self.digest.encode() + b"\n\n"):
            self.checksum.write_bytes(bad)
            with self.subTest(bad=bad), self.assertRaisesRegex(AdapterError, "SHA-256"):
                ssh._load_prebuilt(self.package)
        self.checksum.unlink()
        with self.assertRaisesRegex(AdapterError, "Missing or unsafe"):
            ssh._load_prebuilt(self.package)

    def test_oversized_or_non_regular_files(self):
        for path, limit in ((self.archive, ssh._MAX_PYZ_BYTES), (self.checksum, 66)):
            original = path.read_bytes()
            with path.open("wb") as stream:
                stream.truncate(limit + 1)
            with self.subTest(path=path), self.assertRaisesRegex(AdapterError, "unsafe"):
                ssh._load_prebuilt(self.package)
            path.unlink()
            path.mkdir()
            with self.subTest(directory=path), self.assertRaisesRegex(AdapterError, "unsafe"):
                ssh._load_prebuilt(self.package)
            path.rmdir()
            path.write_bytes(original)

    def test_symlinks_rejected_even_with_valid_digest(self):
        for path in (self.archive, self.checksum):
            target = path.rename(self.root / path.name)
            try:
                path.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks unavailable")
            with self.subTest(path=path), self.assertRaisesRegex(AdapterError, "unsafe"):
                ssh._load_prebuilt(self.package)
            path.unlink()
            target.rename(path)

    def test_hardlinks_rejected_even_with_valid_digest(self):
        for path in (self.archive, self.checksum):
            alias = self.root / path.name
            alias.hardlink_to(path)
            with self.subTest(path=path), self.assertRaisesRegex(AdapterError, "unsafe"):
                ssh._load_prebuilt(self.package)
            alias.unlink()

    def test_source_checkout_takes_precedence(self):
        with patch.object(ssh, "_load_prebuilt", return_value=(self.data, self.digest)) as prebuilt:
            self.assertEqual(ssh._build(), runpy.run_path(str(BUILDER))["build_node_pyz_bytes"]())
            prebuilt.assert_not_called()


class NodeArchiveTests(unittest.TestCase):
    def test_remote_programs_compile_and_reject_unlisted_commands(self):
        python = ssh._Interpreter("/usr/bin/python3", "f" * 64)
        for script in (ssh._CHECK, ssh._UPLOAD, ssh._COMPATIBLE, ssh._LAUNCH, ssh._AGENT_ALIVE,
                       ssh._STOP, ssh._UNSTAGE, ssh._CLEANUP):
            exe, flag, code, pin = shlex.split(" ".join(python.command(script)))
            self.assertEqual((exe, flag, pin), (python.path, "-c", python.fingerprint))
            compile(code, "<remote>", "exec")
        for path in ("relative", "/bin/python3", "/srv/dev/../.local/bin/python3", "//srv/.local/bin/python3",
                     "/srv/dev a/.local/bin/python3", "/srv/$(id)/.local/bin/python3", "/usr/bin/python3\n"):
            with self.subTest(path=path), self.assertRaises(AdapterError):
                ssh._python_command(path, ssh._VERSION)

    def test_ssh_stderr_redacted_before_byte_limit_and_never_in_message(self):
        raw = ("Authorization: Bearer private-bearer\ntoken=secret-value\n"
               "-----BEGIN PRIVATE KEY-----\nprivate-data\n-----END PRIVATE KEY-----\n"
               "bad path /srv/private-name/id_rsa\n" + "测" * 500 + " Permission denied").encode()
        error = ssh._ssh_error(raw, "ssh_probe_failed", 255)
        self.assertEqual((error.code, error.exit_code), ("ssh_auth_required", 255))
        self.assertEqual(str(error), "SSH host operation failed")
        self.assertIn("[REDACTED]", error.diagnostic)
        self.assertIn("[PATH]", error.diagnostic)
        self.assertNotRegex(error.diagnostic, "private|secret-value|id_rsa|\ufffd")
        self.assertIn(len(error.diagnostic.encode()), range(1022, 1025))
        self.assertEqual(ssh._ssh_error(b"Host key verification failed", "ssh_probe_failed").code,
                         "unknown_host_key")

    def test_posix_cache_pins_each_directory_and_rejects_foreign_owners(self):
        # Exercise the POSIX syscalls' arguments even on the Windows runner.
        fs = Mock(O_RDONLY=0, O_NOFOLLOW=1, O_DIRECTORY=2, O_RDWR=4, O_CREAT=8, O_EXCL=16,
                  O_NONBLOCK=32, O_BINARY=0)
        fs.name = "posix"
        fs.geteuid.return_value = 17
        directory = Mock(st_uid=17, st_mode=stat.S_IFDIR | 0o700)
        regular = Mock(st_uid=17, st_mode=stat.S_IFREG | 0o600, st_nlink=1)
        locks = Mock(LOCK_EX=1, LOCK_NB=2)
        fs.open.side_effect = [10, 11, 12, 15, 13, 14, FileNotFoundError()]
        fs.fstat.side_effect = [directory, directory, regular, directory, regular]
        dest = fs.fdopen.return_value = io.BytesIO()
        dest.fileno = lambda: 14
        digest = hashlib.sha256(b"archive").hexdigest()
        with patch.dict(sys.modules, os=fs, fcntl=locks), patch.object(sys, "argv", ["-c", digest]), \
                patch.object(sys, "stdin", Mock(buffer=io.BytesIO(b"archive"))), redirect_stdout(io.StringIO()):
            exec(ssh._UPLOAD, {})
            fs.open.assert_any_call("pyz.lock", fs.O_RDWR | fs.O_CREAT | fs.O_NOFOLLOW | fs.O_NONBLOCK,
                                    0o600, dir_fd=12)
            locks.flock.assert_called_once_with(15, locks.LOCK_EX | locks.LOCK_NB)
            for index, part in enumerate((".cache", "hyperade", "agent")):
                fs.mkdir.assert_any_call(part, 0o700, dir_fd=10 + index)
                fs.open.assert_any_call(part, fs.O_DIRECTORY | fs.O_NOFOLLOW, dir_fd=10 + index)
            fs.fsync.assert_called_once_with(14)
            tmp, target = fs.replace.call_args.args
            fs.replace.assert_called_once_with(tmp, digest + ".pyz", src_dir_fd=13, dst_dir_fd=13)
            self.assertTrue(fs.open.call_args.args[1] & fs.O_NOFOLLOW)
            fs.open.side_effect = [10, 11, 12, 15, 13]
            fs.fstat.side_effect = [directory, directory, regular, directory, directory]
            fs.listdir.return_value = [target]
            exec(ssh._CLEANUP, {})
            self.assertEqual(locks.flock.call_count, 2)
            fs.unlink.assert_called_with(target, dir_fd=13)
            fs.rmdir.assert_called_once_with("agent", dir_fd=12)
            fs.open.side_effect = [10, 11, 12, 15]
            fs.fstat.side_effect = [directory, directory, regular]
            locks.flock.side_effect = BlockingIOError
            with patch("time.monotonic", side_effect=[0, 6]), self.assertRaises(SystemExit):
                exec(ssh._CLEANUP, {})
            fs.open.side_effect = [10, 11, 12, 15]
            fs.fstat.side_effect = [directory, directory, regular]
            fs.read.return_value = b""  # EOF
            with patch.object(sys, "argv", ["-c", "--watch-parent"]), \
                    patch("select.select", return_value=([sys.stdin], [], [])), self.assertRaises(SystemExit):
                exec(ssh._CLEANUP, {})
            self.assertEqual(locks.flock.call_count, 3)  # Cancelled before reacquiring.
            fs.rmdir.assert_called_once()
            fs.open.side_effect = [10, 11]
            fs.fstat.side_effect = [Mock(st_uid=18)]
            with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                exec(ssh._CHECK, {})
            self.assertIn("Unsafe remote cache", ssh._BOOTSTRAP_HINTS[out.getvalue().strip().encode()])
            fs.open.side_effect = [10, 11, 12, 15, 13]
            fs.fstat.side_effect = [directory, directory, regular, Mock(st_uid=17, st_mode=stat.S_IFDIR | 0o750)]
            locks.flock.side_effect = None
            with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
                exec(ssh._CHECK, {})
            self.assertIn("0700", ssh._BOOTSTRAP_HINTS[out.getvalue().strip().encode()])

            # Disconnect during either wait, or just after both locks were acquired.
            tag = "a" * 32
            for attempts in ([BlockingIOError], [None, BlockingIOError], [None, None]):
                fs.reset_mock()
                fs.open.side_effect = [10, 11, 12, 15, 13, 16, 17]
                fs.fstat.side_effect = [directory, directory, regular, directory, regular, regular,
                                        Mock(st_mtime=time.time())]
                fs.fdopen.return_value = io.BytesIO(digest.encode())
                fs.fdopen.return_value.fileno = lambda: 17
                locks.flock.side_effect = attempts
                polls = [([], [], [])] * len(attempts) + [([sys.stdin], [], [])]
                with self.subTest(attempts=attempts), patch("select.select", side_effect=polls), \
                        patch.object(sys, "argv", ["-c", digest, tag, "--parent-stdin", "--node-id", "box"]), \
                        self.assertRaises(SystemExit):
                    exec(ssh._LAUNCH, {})
                fs.unlink.assert_called_once_with("run-" + tag + ".stage", dir_fd=13)
                fs.replace.assert_not_called()

    def test_posix_launch_fallback_requires_same_private_copy(self):
        tag, data = "a" * 32, b"archive"
        digest = hashlib.sha256(data).hexdigest()
        name = "run-" + tag + ".pyz"
        fs = Mock(O_RDONLY=0, O_NOFOLLOW=1, O_DIRECTORY=2, O_RDWR=4, O_CREAT=8, O_EXCL=16,
                  O_NONBLOCK=32, O_BINARY=0, path=os.path)
        fs.name, fs.geteuid.return_value = "posix", 17

        def info(fd):
            mode = stat.S_IFDIR | 0o700 if fd in (11, 12, 14) else stat.S_IFREG | 0o600
            return SimpleNamespace(st_dev=1, st_ino=fd, st_uid=17, st_mode=mode, st_nlink=1, st_mtime=time.time())

        fs.fstat.side_effect = info
        for same in (True, False):
            fs.reset_mock()
            fs.open.side_effect = range(10, 19)  # Agent directory 14, marker 16, run copy 17.
            marker = io.BytesIO(digest.encode())
            marker.fileno = lambda: 16
            fs.fdopen.side_effect = [marker, io.BytesIO(), io.BytesIO(data)]
            fs.stat.side_effect = [FileNotFoundError(), info(19)]  # No procfs; fdescfs reports another inode.
            fs.lstat.return_value = info(17 if same else 18)
            with patch.dict(sys.modules, os=fs, fcntl=Mock(LOCK_EX=1, LOCK_NB=2)), \
                    patch.object(sys, "argv", ["-c", digest, tag, "box"]), patch.object(sys, "path", sys.path[:]), \
                    patch("zipimport.zipimporter", side_effect=SystemExit(0)) as importer, \
                    redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as result:
                exec(ssh._LAUNCH, {})
            self.assertEqual([c.args[0] for c in fs.stat.call_args_list], ["/proc/self/fd/17", "/dev/fd/17"])
            fs.lstat.assert_called_once_with(name, dir_fd=14)
            self.assertEqual(result.exception.code, 0 if same else 1)
            if same:
                importer.assert_called_once_with(str(Path.home() / ".cache" / "hyperade" / "agent" / name))
            else:
                importer.assert_not_called()
                self.assertEqual(out.getvalue().strip(), "hyperade:fd_mismatch")

    def test_verified_archive_requires_matching_dev_fd_before_import(self):
        digest = hashlib.sha256(b"archive").hexdigest()
        tag = "a" * 32
        directory = Mock(st_uid=17, st_mode=stat.S_IFDIR | 0o700)
        regular = Mock(st_uid=17, st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_dev=1, st_ino=42)
        for result, reason in ((FileNotFoundError(), "unavailable"), (Mock(st_dev=1, st_ino=43), "does not identify")):
            fs = Mock(O_RDONLY=0, O_NOFOLLOW=1, O_DIRECTORY=2, O_RDWR=4, O_CREAT=8, O_EXCL=16,
                      O_NONBLOCK=32, O_BINARY=0, path=os.path)
            fs.name = "posix"
            fs.geteuid.return_value = 17
            fs.open.side_effect = [10, 11, 12, 15, 13, 16, 17, 18, 19]
            fs.fstat.side_effect = [directory, directory, regular, directory, regular, regular,
                                    Mock(st_mtime=time.time()), regular, regular, regular]
            marker = io.BytesIO(digest.encode())
            marker.fileno = lambda: 17
            fs.fdopen.side_effect = [marker, io.BytesIO(), io.BytesIO(b"archive")]
            fs.stat.side_effect = [FileNotFoundError(), result]
            fs.lstat.side_effect = [result]  # The private copy cannot establish identity either.
            with (self.subTest(reason=reason), patch.dict(sys.modules, os=fs, fcntl=Mock(LOCK_EX=1, LOCK_NB=2)),
                  patch.object(sys, "argv", ["-c", digest, tag, "--parent-stdin", "--node-id", "box"]),
                  patch("select.select", return_value=([], [], [])), redirect_stdout(io.StringIO()) as out,
                  patch("zipimport.zipimporter") as importer, self.assertRaises(SystemExit)):
                exec(ssh._LAUNCH, {})
            self.assertEqual([c.args[0] for c in fs.stat.call_args_list], ["/proc/self/fd/18", "/dev/fd/18"])
            fs.lstat.assert_called_once_with("run-" + tag + ".pyz", dir_fd=13)
            importer.assert_not_called()
            fs.close.assert_any_call(18)
            agent = Mock(stdout=io.BytesIO(out.getvalue().encode()))
            with self.assertRaises(AdapterError) as error:
                ssh.SshNodeManager._bound(agent)
            self.assertEqual(error.exception.code, "ssh_agent_failed")
            self.assertNotIsInstance(error.exception, ssh._LaunchFailure)
            self.assertIn("/dev/fd", error.exception.diagnostic)
            self.assertIn(reason, error.exception.diagnostic)
            self.assertNotIn(digest, error.exception.diagnostic)

    def test_builder_excludes_private_and_indirect_sources(self):
        builder = runpy.run_path(str(BUILDER))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for i, project in enumerate(builder["_PACKAGES"]):
                name = "hyperade_adapter_base" if project == "adapters/base" else f"hyperade_fixture_{i}"
                package = root / "packages" / project / name
                package.mkdir(parents=True)
                (package / "__init__.py").touch()
            base = root / "packages/adapters/base/hyperade_adapter_base"
            for name in (".env.py", ".hidden.py", "nested/data/a.py", "receipts/b.py", "x.sqlite.py", "contract.py"):
                (base / name).parent.mkdir(parents=True, exist_ok=True)
                (base / name).touch()
            outside = root / "outside"
            outside.mkdir()
            (outside / "private.py").touch()
            with directory_link(base / "indirect", outside):
                data, _ = builder["build_node_pyz_bytes"](root)
            with ZipFile(io.BytesIO(data)) as archive:
                self.assertEqual([n for n in archive.namelist() if not n.endswith("/__init__.py")], ["__main__.py"])

    def test_ephemeral_peer_id_and_key_never_become_persistent(self):
        public = generate_keypair()[1]
        peer = dict(id="hub-" + public.hex()[:24], public_key=format_public_key(public),
                    name="Hub", tailscale_ip=IP, port=18089)
        for conflict in (peer, dict(peer, id="other"), dict(peer, public_key=format_public_key(generate_keypair()[1]))):
            with self.subTest(peer_id=conflict["id"]), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                registry = root / "peers.json"
                with closing(NodeApp(data_dir=root, adapters={}, ephemeral_peer=public)) as app:
                    with self.assertRaises(AdapterError):
                        app.register_peer(conflict)
                    app.revoke_peer(peer["id"])
                    with self.assertRaises(AdapterError):
                        app.register_peer(conflict)
                    self.assertFalse(registry.exists())
                with closing(NodeApp(data_dir=root, adapters={})) as app:
                    self.assertTrue(app.register_peer(conflict))
                before = registry.read_bytes()
                with self.assertRaisesRegex(ValueError, "Conflicting ephemeral peer"):
                    NodeApp(data_dir=root, adapters={}, ephemeral_peer=public)
                self.assertEqual(registry.read_bytes(), before)

    def test_ephemeral_peer_revokes_without_persisting_or_issuing_code(self):
        seed, public = generate_keypair()
        peer = "hub-" + public.hex()[:24]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()

            def hello():
                offer = ClientHandshake(peer, app.mesh_node_id, seed, parse_public_key(app.public_key), SessionStore())
                return asdict(offer.hello)

            with closing(NodeApp(data_dir=root, adapters={}, ephemeral_peer=public)) as app:
                self.assertIsNone(app.pairing_observation()[0])
                app.accept_handshake(hello())
                self.assertEqual(app.revoke_peer(peer)["revoked_sessions"], 1)
                with self.assertRaises(ValueError):
                    app.accept_handshake(hello())
            self.assertFalse((root / "peers.json").exists())
            with closing(NodeApp(data_dir=root, adapters={})) as app:
                with self.assertRaises(ValueError):
                    app.accept_handshake(hello())

    def test_deterministic_cli_and_standalone_parent_grace(self):
        build = runpy.run_path(str(BUILDER))["build_node_pyz_bytes"]
        data, digest = build()
        self.assertEqual(build(ROOT), (data, digest))
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        with ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            self.assertEqual(names, sorted(set(names)))
            self.assertTrue(all(info.date_time == (2026, 1, 1, 0, 0, 0) for info in archive.infolist()))
            self.assertIn("hyperade_git_ops/__init__.py", names)
            self.assertIn("hyperade_ops_dx/handoff.py", names)
            self.assertNotIn("hyperade_adapter_base/contract.py", names)
            for adapter in (ROOT / "packages" / "adapters").glob("*/hyperade_adapter_*"):
                self.assertIn(adapter.name + "/__init__.py", names)
            for name in names:
                self.assertTrue(name.endswith(".py"))
                self.assertNotRegex(name, r"tests/|test_|docs/|demo-web|__pycache__|hyperade_hub_gateway")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pyz = root / "hyperade-node.pyz"
            env = isolated_env(root)
            subprocess.run([*PYTHON, BUILDER, "--output", pyz], check=True, env=env, timeout=15)
            self.assertEqual(pyz.read_bytes(), data)
            self.assertEqual(Path(str(pyz) + ".sha256").read_text().strip(), digest)
            public = format_public_key(generate_keypair()[1])
            cmd = [*PYTHON, pyz, "--port", "0", "--data-dir", root / "node", "--parent-stdin",
                   "--parent-stdin-grace", "0.1", "--ephemeral-peer", public]
            with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd=root, env=env) as child:
                timer = Timer(15, child.kill)
                timer.start()
                try:
                    line = child.stdout.readline()
                    extra, err = child.communicate(timeout=10)
                finally:
                    timer.cancel()
                    if child.poll() is None:
                        child.kill()
                self.assertEqual(child.returncode, 0, err)
                self.assertEqual(extra, b"")
                info = json.loads(line)
                self.assertEqual(set(info), {"host", "port", "node_id", "public_key"})
                self.assertEqual((info["host"], info["node_id"]), (IP, "local"))
                self.assertGreater(info["port"], 0)
                parse_public_key(info["public_key"])
            self.assertFalse((root / "node" / "peers.json").exists())
            with socket.socket() as sock:
                sock.bind((IP, 0))
                port = sock.getsockname()[1]
            bound = subprocess.run([*PYTHON, pyz, "--port", str(port), "--print-bound", "--parent-stdin",
                                    "--data-dir", root / "node"], input=b"", capture_output=True,
                                   check=True, env=env, cwd=root, timeout=10)
            self.assertEqual(json.loads(bound.stdout), dict(info, port=port))
            for flag, value in [("--parent-stdin-grace", n) for n in ("-1", "nan", "inf")] + [
                    ("--ephemeral-peer", "not-a-key")]:
                result = subprocess.run([*PYTHON, pyz, flag, value], env=env, cwd=root, timeout=5,
                                        capture_output=True, stdin=subprocess.DEVNULL)
                self.assertEqual(result.returncode, 2)

    def test_grace_waits_for_deadline_but_listener_close_cancels_it(self):
        server = Mock(listener_closed=Event())
        with patch("hyperade_node_agent.server.monotonic", side_effect=[0, 0, 120]), \
                patch.object(server.listener_closed, "wait") as wait:
            NodeServer.shutdown_after_grace(server, 120)
            wait.assert_called_once_with(120)
            server.shutdown.assert_called_once_with()
        server.shutdown.reset_mock()
        with patch.object(server.listener_closed, "wait", side_effect=lambda _: server.listener_closed.set()):
            NodeServer.shutdown_after_grace(server, 120)
        server.shutdown.assert_not_called()
        server.listener_closed.clear()
        server.last_parent_frame = 110
        with patch("hyperade_node_agent.server.monotonic", side_effect=[0, 121, 122]), \
                patch.object(server.listener_closed, "wait") as wait:
            NodeServer.shutdown_after_grace(server, 120, Mock(side_effect=[False, True]))
            wait.assert_called_once()
            server.shutdown.assert_called_once_with()

    def test_config_only_literal_host_directives(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / "config"
            config.write_text('Host alpha beta *.lab !no ?test -p9 "bad alias" # comment\n'
                              '  IdentityFile ignored\n  HostName not-an-alias\n  Include ignored\n'
                              '  Match host private\n  hOsT = beta [::1] c_3\n', encoding="utf-8")
            opened = []
            original = Path.open

            def audit(path, *args, **kwargs):
                opened.append(path)
                self.assertEqual(path, config)
                return original(path, *args, **kwargs)

            with patch.object(Path, "open", audit):
                self.assertEqual(ssh.parse_ssh_config_hosts(config), ["alpha", "beta", "[::1]", "c_3"])
            self.assertEqual(opened, [config])


class SshNodeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        script = self.root / "fake_ssh.py"
        script.write_text(FAKE_SSH, encoding="utf-8")
        self.hub = Gateway(data_dir=self.root / "hub", local_node=UnavailableNode())
        self.addCleanup(self.hub.close)
        self.manager = self.hub.ssh_nodes
        self.manager.ssh_bin = [*PYTHON, "-I", str(script)]

    def calls(self):
        return [json.loads(line) for line in (self.root / "argv").read_text(encoding="utf-8").splitlines()]

    def test_setup_get_wsl_timeout_does_not_hold_setup_lock(self):
        started, resume = Event(), Event()

        def timeout(argv, **kwargs):
            started.set()
            resume.wait(5)
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        windows = SimpleNamespace(name="nt", path=os.path, environ={})
        with running(GatewayServer((IP, 0), self.hub, token=TOKEN)) as server, \
                patch("hyperade_adapter_base.discovery.os", windows), \
                patch("subprocess.run", side_effect=timeout) as run, ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(request, server.server_port, "GET", "/api/setup/state")
            try:
                self.assertTrue(started.wait(3))
                self.assertTrue(self.hub._setup_lock.acquire(timeout=.5))
                self.hub._setup_lock.release()
            finally:
                resume.set()
            status, _, raw = pending.result(timeout=3)
            self.assertEqual((status, json.loads(raw)["wsl_running"]), (200, []))
            run.assert_called_once()
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess([], 0, "Debian\r\n".encode("utf-16-le"))
            self.assertEqual(self.hub.setup_state()["wsl_running"], ["Debian"])

    def test_last_good_only_accepted_from_private_registry(self):
        row = dict(HOST, last_good_pyz_sha256="b" * 64)
        for method in (self.manager.connect, self.manager.probe):
            with self.assertRaises(ValueError):
                method(row)
        with self.assertRaises(ValueError):
            self.manager.ensure_remote_pyz(row, b"x", hashlib.sha256(b"x").hexdigest())
        for invalid in (42, "a" * 63, "A" * 64, "a" * 64 + "\n", "../other"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ssh._spec(dict(row, last_good_pyz_sha256=invalid), stored=True)
        self.assertFalse((self.root / "argv").exists())
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [row]}).encode())
        with patch.object(self.manager, "_start"):
            self.manager.restore()
        link = self.manager._links["box"]
        self.assertEqual(link.spec["last_good_pyz_sha256"], "b" * 64)
        self.assertRegex(link.spec["registration_id"], r"^[0-9a-f]{32}$")
        self.assertNotIn("last_good_pyz_sha256", self.manager._describe(link))

    def test_primary_python_must_pin_a_safe_absolute_executable(self):
        python, _ = self.manager._find_python(HOST)
        self.assertEqual(python.path, "/srv/tools/python3.12")
        self.assertEqual(python.command(ssh._CHECK)[0], python.path)
        with self.assertRaises(AdapterError):
            ssh._Interpreter("python3", python.fingerprint).command(ssh._LAUNCH)

        def reply(path):
            return b"(3, 10)\n" + path + b"\n" + hashlib.sha256(path).hexdigest().encode()

        for raw in (reply(b"python3"), reply(b"/bin/../python3"), reply(b"/srv/py thon3"),
                    reply(b"/bin/python3;bad"), reply(b"/bin/python3\n"), reply(b"/bin/python3")[:-64] + b"0" * 64):
            with self.subTest(raw=raw), patch.object(self.manager, "_run", side_effect=[
                    raw, reply(b"/opt/homebrew/bin/python3")]) as run:
                selected, _ = self.manager._find_python(HOST)
                self.assertEqual(selected.path, "/opt/homebrew/bin/python3")
                self.assertEqual([c.args[2] for c in run.call_args_list], ["python3", selected.path])

    def test_unsupported_interpreter_and_home_paths_only_report_fixed_reasons(self):
        for path in (b"/srv/hidden name", "/srv/hidden雪".encode()):
            raw = b"(3, 10)\n" + path + b"\n" + hashlib.sha256(path).hexdigest().encode()
            for candidate, response, reason in (("python3", raw, "interpreter"), (None, path, "HOME")):
                with (self.subTest(candidate=candidate, path=path), patch.object(ssh, "_PYTHONS", (candidate,)),
                      patch.object(self.manager, "_run", return_value=response) as run,
                      self.assertRaises(AdapterError) as error):
                    self.manager.probe(HOST)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(error.exception.code, "ssh_probe_failed")
                self.assertEqual(str(error.exception), "SSH host operation failed")
                self.assertIn(reason, error.exception.diagnostic)
                self.assertIn("ASCII", error.exception.diagnostic)
                self.assertNotIn("hidden", error.exception.diagnostic)

    def test_cache_write_denied_is_not_an_auth_failure_and_survives_supervision(self):
        self.manager.pyz_builder = lambda: (b"x", hashlib.sha256(b"x").hexdigest())
        with self.assertRaises(AdapterError) as error:
            self.manager.connect(dict(HOST, host="readonly"))
        self.assertEqual((error.exception.status, error.exception.code), (502, "ssh_bootstrap_failed"))
        self.assertIn("not writable", error.exception.diagnostic)
        self.assertNotIn("hidden", error.exception.diagnostic)
        self.assertEqual(str(error.exception), "SSH host operation failed")
        self.assertFalse(any("--ephemeral-peer" in call for call in self.calls()))
        # The cache can also turn read-only between the check and a large upload.
        spec = dict(HOST, host="readonly")
        data = b"x" * (1 << 20)
        with self.assertRaises(AdapterError) as upload:
            self.manager._run(spec, ssh._UPLOAD, hashlib.sha256(data).hexdigest(), data=data)
        self.assertEqual(upload.exception.diagnostic, error.exception.diagnostic)

    def test_fallback_probe_order_and_no_home_injection(self):
        for host, expected in (("brew", "/opt/homebrew/bin/python3"), ("usr", "/usr/local/bin/python3"),
                               ("unsafe", "/usr/bin/python3")):
            with self.subTest(host=host):
                interpreter, version = self.manager._find_python(dict(HOST, host=host))
                self.assertGreaterEqual(version, (3, 10))
                self.assertEqual(interpreter.path, expected)
        self.assertFalse(any(";bad" in word for argv in self.calls() for word in argv))
        with self.assertRaises(AdapterError):
            self.manager._run(HOST, ssh._CLEANUP, interpreter=ssh._Interpreter("/srv/tools/python3.12", "0" * 64))
        self.assertFalse((self.root / ".cache").exists())

    def test_fallback_reused_from_check_to_cleanup(self):
        self.manager.connect(dict(HOST, host="local"), accept_new_host_key=True)
        python = self.manager._links["box"].interpreter
        self.assertEqual(python.path, "/srv/dev/.local/bin/python3")
        self.manager.remove("box", cleanup_remote=True)
        programs = []
        for i, argv in enumerate(self.calls()):
            self.assertIn("StrictHostKeyChecking=" + ("accept-new" if not i else "yes"), argv)
            remote = shlex.split(" ".join(argv[argv.index("--") + 2:]))
            if not remote or remote[0] == "printf":
                continue
            exe, flag, program, *args = remote
            self.assertEqual(flag, "-c")
            if program != ssh._VERSION:
                self.assertEqual((exe, args[0]), (python.path, python.fingerprint))
                programs.append(program.removeprefix(ssh._PIN))
        self.assertEqual(programs, [ssh._CHECK, ssh._UPLOAD, ssh._LAUNCH, ssh._STOP, ssh._CLEANUP])

    def test_reject_injection_and_non_spec_fields_before_ssh(self):
        for key, values in {
            "host": ("", "-oProxyCommand=x", "-V", "a\n", "user name", "a;b", "x" * 254, None,
                     "user@-V", "user:password@host", "other@host"),
            "user": ("-V", "-l", "a@b", "", "a b", "x" * 65, False),
            "name": ("", " ", "x" * 81, False),
            "port": (0, -1, 65536, 3.5, True, "22", None),
            "id": ("-bad", "Upper", "../bad", None),
            "password": ("disallowed",), "identity_file": ("disallowed",),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.manager.connect(HOST | {key: value})
        with self.assertRaises(ValueError):
            self.manager.probe(HOST, accept_new_host_key=1)
        with self.assertRaises(AdapterError):
            self.manager.connect(dict(HOST, id=self.hub.local_id))
        self.assertFalse((self.root / "argv").exists())

    def test_omitted_port_respects_host_config_and_preserves_explicit_legacy_port(self):
        stored = dict(HOST, registration_id="a" * 32, port=22)
        explicit = ssh._spec(stored, stored=True)
        del stored["port"]
        omitted = ssh._spec(stored, stored=True)
        self.assertNotIn("port", omitted)
        self.assertEqual(explicit["port"], 22)
        for options in ((), ("-G",), ssh._TUNNEL):
            self.assertNotIn("-p", self.manager._argv(omitted, options, False))
            self.assertEqual(self.manager._argv(explicit, options, False)[-6:],
                             ["-p", "22", "-l", "dev", "--", "build-host"])
        with patch.object(self.manager, "_start"):
            write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [stored]}).encode())
            self.manager.restore()
        self.assertNotIn("port", self.manager._describe(self.manager._links["box"]))
        self.assertNotEqual(self.manager._search_stamp(omitted), self.manager._search_stamp(explicit))

    def test_probe_policy_and_errors(self):
        for host, code in (("old", "remote_python_too_old"), ("locked", "ssh_auth_required"),
                           ("unknown", "unknown_host_key"), ("bad", "ssh_probe_failed")):
            with self.subTest(host=host), self.assertRaises(AdapterError) as error:
                self.manager.probe(dict(HOST, host=host))
            self.assertEqual(error.exception.code, code)
            self.assertNotIn("diagnostic", str(error.exception))
        self.assertTrue(self.manager.probe({"host": "unknown"}, accept_new_host_key=True)["ok"])
        first, *_, last = self.calls()
        for option in ("BatchMode=yes", "ConnectTimeout=8", "StrictHostKeyChecking=yes"):
            self.assertIn(option, first)
        self.assertEqual(first[first.index("-p"):first.index("--") + 2], ["-p", "2222", "-l", "dev", "--", "old"])
        self.assertIn("StrictHostKeyChecking=accept-new", last)
        self.assertNotIn("-p", last)
        self.assertEqual(last[last.index("--") + 1], "unknown")
        self.manager.ssh_bin = str(self.root / "missing.exe")
        with self.assertRaises(AdapterError) as error:
            self.manager.probe(HOST)
        self.assertEqual(error.exception.code, "ssh_unavailable")

    def test_upload_cache_failure_is_not_a_checksum_mismatch(self):
        data = b"archive"
        digest = hashlib.sha256(data).hexdigest()
        for operation in ("write", "flush", "fsync", "replace"):
            with self.subTest(operation=operation), self.assertRaises(AdapterError) as error:
                self.manager.ensure_remote_pyz(dict(HOST, host=operation), data, digest)
            self.assertEqual(error.exception.code, "ssh_bootstrap_failed")
            self.assertEqual(error.exception.diagnostic, ssh._BOOTSTRAP_HINTS[b"hyperade:cache_access"])
            self.assertEqual(list((self.root / ".cache" / "hyperade" / "agent").iterdir()), [])

    def test_tagged_upload_marker_failure_reports_cache_access(self):
        cache = self.root / ".cache" / "hyperade" / "agent"
        for operation in ("write", "flush", "fsync", "close"):
            with self.subTest(operation=operation):
                spec = dict(HOST, host="marker-" + operation)
                data = operation.encode()
                digest = hashlib.sha256(data).hexdigest()
                tag = digest[:32]
                with self.assertRaises(AdapterError) as error:
                    self.manager.ensure_remote_pyz(spec, data, digest, _tag=tag)
                self.assertEqual(error.exception.code, "ssh_bootstrap_failed")
                self.assertEqual(error.exception.diagnostic, ssh._BOOTSTRAP_HINTS[b"hyperade:cache_access"])
                self.assertEqual((cache / (digest + ".pyz")).read_bytes(), data)
                self.assertFalse((cache / ("run-" + tag + ".stage")).exists())

    def test_cleanup_cache_diagnostic_preserves_cleanup_error(self):
        with self.assertRaises(AdapterError) as error:
            self.manager._run(dict(HOST, host="readonly"), ssh._CLEANUP, error="ssh_cleanup_failed")
        self.assertEqual(error.exception.code, "ssh_cleanup_failed")
        self.assertEqual(error.exception.diagnostic, ssh._BOOTSTRAP_HINTS[b"hyperade:cache_access"])

    def test_offline_remote_stop_keeps_private_retry_across_restart(self):
        self.manager.connect(HOST)
        link = self.manager._links["box"]
        tag, reg = link.agent.tag, link.spec["registration_id"]
        before = json.loads(self.manager.path.read_bytes())
        offline = self.root / "offline"
        offline.touch()
        with self.assertRaises(AdapterError):
            self.manager.remove("box", cleanup_remote=True)
        pending = json.loads(self.manager.path.read_bytes())
        self.assertEqual(pending["nodes"], [dict(before["nodes"][0], pending_removal=True, pending_cleanup=tag)])
        self.assertEqual(pending.get("search_owners"), before.get("search_owners"))
        self.assertIsNone(self.manager.generation("box"))
        self.assertNotIn("pending_cleanup", self.manager._describe(link))
        with self.hub.store.transaction() as db:
            self.assertFalse(search.ssh_revoked(db, "box", reg))

        self.manager.close()
        self.hub.ssh_nodes = self.manager = ssh.SshNodeManager(self.hub, ssh_bin=self.manager.ssh_bin)
        with patch.object(self.manager, "_start") as start:
            self.manager.restore()
            start.assert_not_called()
        self.assertTrue(self.manager.is_blocked("box"))
        self.assertEqual(self.manager.rows(), [])
        with self.assertRaises(AdapterError):
            self.manager.reconnect("box")
        offline.unlink()
        with patch.object(self.manager, "_run", wraps=self.manager._run) as run:
            self.assertTrue(self.manager.remove("box", cleanup_remote=True)["removed"])
        self.assertEqual([c.args[1:] for c in run.call_args_list if c.args[1] is not ssh._VERSION],
                         [(ssh._STOP, tag, "box"), (ssh._CLEANUP,)])
        self.assertFalse((self.root / ".cache" / "hyperade" / "agent").exists())
        self.assertEqual(json.loads(self.manager.path.read_bytes()), {"schema": 1, "nodes": []})
        with self.hub.store.transaction() as db:
            self.assertTrue(search.ssh_revoked(db, "box", reg))

    def test_cleanup_failure_is_retryable_and_concurrent_delete_cannot_bypass_it(self):
        row = dict(HOST, registration_id="a" * 32)
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [row]}).encode())
        with patch.object(self.manager, "_start"):
            self.manager.restore()
        entered, release = Event(), Event()

        def fail(spec, program, **_):
            self.assertIs(program, ssh._CLEANUP)
            self.assertIn("pending_cleanup", json.loads(self.manager.path.read_bytes())["nodes"][0])
            entered.set()
            self.assertTrue(release.wait(5))
            raise ssh._error("ssh_cleanup_failed")

        with (patch.object(self.manager, "_run", side_effect=fail), ThreadPoolExecutor(1) as pool,
              patch.object(self.manager, "_purge_revoked") as purge):
            job = pool.submit(self.manager.remove, "box", True)
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(AdapterError) as conflict:
                    self.manager.remove("box")
                self.assertEqual(conflict.exception.status, 409)
            finally:
                release.set()
            with self.assertRaises(AdapterError) as failed:
                job.result(timeout=3)
            self.assertEqual(failed.exception.code, "ssh_cleanup_failed")
            purge.assert_not_called()
        # Once the remote succeeds, a database failure is a local-only retry on boot.
        with (patch.object(self.manager, "_run") as run,
              patch.object(self.manager, "_purge_revoked", side_effect=OSError("locked")),
              self.assertRaises(OSError)):
            self.manager.remove("box", cleanup_remote=True)
        self.assertIs(run.call_args.args[1], ssh._CLEANUP)
        self.assertEqual(json.loads(self.manager.path.read_bytes())["nodes"], [dict(row, pending_removal=True)])
        self.manager.close()
        self.hub.ssh_nodes = self.manager = ssh.SshNodeManager(self.hub, ssh_bin=self.manager.ssh_bin)
        with patch.object(self.manager, "_run", side_effect=AssertionError("unexpected SSH")):
            self.manager.restore()
        self.assertNotIn("box", self.manager)

    def test_cleanup_retry_tag_is_private_and_strictly_validated(self):
        for tag in (False, "", "A" * 32, "../other", "a" * 33):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                ssh._spec(dict(HOST, pending_removal=True, pending_cleanup=tag), stored=True)
        with self.assertRaises(ValueError):
            ssh._spec(dict(HOST, pending_cleanup=None), stored=True)
        with self.assertRaises(ValueError):
            self.manager.connect(dict(HOST, pending_cleanup="a" * 32))

    def test_windows_upload_einval_still_collects_cache_diagnostic(self):
        python = ssh._Interpreter("/usr/bin/python3", "f" * 64)
        for operation in ("write", "close"):
            pipe = io.BytesIO()
            self.addCleanup(io.BytesIO.close, pipe)
            setattr(pipe, operation, Mock(side_effect=OSError(errno.EINVAL, "closed pipe")))
            child = SimpleNamespace(stdin=pipe, stdout=io.BytesIO(b"hyperade:cache_access\r\n"),
                                    stderr=io.BytesIO(), wait=Mock(return_value=1))
            with self.subTest(operation=operation), patch.object(ssh, "os", SimpleNamespace(name="nt")), \
                    patch.object(self.manager, "_child", return_value=nullcontext(child)), \
                    self.assertRaises(AdapterError) as error:
                self.manager._run(HOST, ssh._UPLOAD, "a" * 64, interpreter=python, data=b"x",
                                  error="ssh_checksum_mismatch", cache_error="ssh_bootstrap_failed")
            getattr(pipe, operation).assert_called_once()
            child.wait.assert_called_once()
            self.assertEqual(error.exception.code, "ssh_bootstrap_failed")
            self.assertEqual(error.exception.diagnostic, ssh._BOOTSTRAP_HINTS[b"hyperade:cache_access"])

    def test_upload_cache_hit_replace_and_remote_corruption(self):
        data = bytes(range(256)) * 1024
        digest = hashlib.sha256(data).hexdigest()
        target = self.root / ".cache" / "hyperade" / "agent" / (digest + ".pyz")
        self.manager.ensure_remote_pyz(HOST, data, digest)
        self.assertEqual(target.read_bytes(), data)
        self.manager.ensure_remote_pyz(HOST, data, digest)
        self.assertEqual(sum(digest in argv for argv in self.calls()), 3)
        target.write_bytes(b"old")
        for tag in (None, "e" * 32):
            with self.assertRaises(AdapterError) as error:
                self.manager.ensure_remote_pyz(dict(HOST, host="corrupt"), data, digest, _tag=tag)
            self.assertEqual(error.exception.code, "ssh_checksum_mismatch")
            self.assertNotIn(error.exception.diagnostic, ssh._BOOTSTRAP_HINTS.values())
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.manager.ensure_remote_pyz(HOST, data, digest)
        self.assertEqual(target.read_bytes(), data)
        with self.assertRaises(AdapterError):
            self.manager.ensure_remote_pyz(HOST, data, "../invalid")

    def test_startup_reaps_only_private_digest_pins_when_all_node_guards_are_idle(self):
        data = b"archive"
        digest = hashlib.sha256(data).hexdigest()
        cache = self.root / ".cache" / "hyperade" / "agent"
        self.manager.ensure_remote_pyz(HOST, data, digest)
        stale = cache / ("run-" + "a" * 32 + ".live")
        stale.write_bytes(digest.encode())
        stale.chmod(0o600)
        os.utime(stale, (1_000_000, 1_000_000))
        for name, content in (("notes.live", digest), ("run-short.live", digest),
                              ("run-" + "b" * 32 + ".live", ""), ("run-" + "c" * 32 + ".live", "invalid"),
                              (stale.with_suffix(".pyz").name, "copy"), (stale.with_suffix(".stage").name, digest)):
            (cache / name).write_bytes(content.encode())
            (cache / name).chmod(0o600)
        outside = self.root / "outside"
        outside.write_bytes(digest.encode())
        outside.chmod(0o600)
        (cache / ("run-" + "d" * 32 + ".live")).hardlink_to(outside)
        linked = cache / ("run-" + "e" * 32 + ".live")
        lock = cache.parent / "node-sibling.lock"
        lock.touch(mode=0o600)
        peer = self.root / "peer"
        peer.mkdir()
        with directory_link(linked, peer):
            before = set(cache.iterdir())
            with lock.open("r+b") as held:
                if os.name == "posix":
                    import fcntl
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    import msvcrt
                    msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
                self.manager.ensure_remote_pyz(HOST, data, digest)
                self.assertEqual(set(cache.iterdir()), before)
            self.manager.ensure_remote_pyz(HOST, data, digest)
            self.assertEqual(set(cache.iterdir()), before - {stale})
        self.assertEqual(outside.read_bytes(), digest.encode())

    def test_concurrent_publish_and_cancellable_cleanup_share_stable_lock(self):
        data = b"archive" * 32768
        sha = hashlib.sha256(data).hexdigest()
        python = self.manager._find_python(HOST)[0]
        cache = self.root / ".cache" / "hyperade"
        target = cache / "agent" / (sha + ".pyz")
        lock = cache / "pyz.lock"

        def upload():
            return self.manager._run(HOST, ssh._UPLOAD, sha, data=data, interpreter=python)

        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(upload) for _ in range(3)]
            self.assertEqual([j.result(timeout=10) for j in jobs], [sha.encode()] * 3)
            before, stable = target.stat(), lock.stat()
            self.assertEqual(upload(), sha.encode())
            self.assertTrue(os.path.samestat(before, target.stat()))
            self.assertEqual(list(target.parent.iterdir()), [target])
            with lock.open("r+b") as held:
                if os.name == "posix":
                    import fcntl
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    import msvcrt
                    msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
                count = len(self.calls())
                job = pool.submit(self.manager._run, HOST, ssh._CLEANUP, interpreter=python)
                self.assertTrue(wait_until(lambda: len(self.calls()) > count))
                self.assertFalse(wait_until(job.done, .2))
                self.manager.pause()
                with self.assertRaises(AdapterError):
                    job.result(timeout=2)
            self.assertEqual(target.read_bytes(), data)
            self.manager._run(HOST, ssh._CLEANUP, interpreter=python)
            self.assertFalse(target.parent.exists())
            self.assertTrue(os.path.samestat(stable, lock.stat()))

    def test_cleanup_between_prepare_and_launch_respects_only_fresh_reservations(self):
        data, digest = ssh._build()
        python, _ = self.manager._find_python(HOST)
        cache = self.root / ".cache" / "hyperade" / "agent"
        target = cache / (digest + ".pyz")
        for mode in ("upload", "cache-hit", "rollback"):
            link = ssh._Link(HOST, True, interpreter=python)
            with self.subTest(mode=mode), self.manager._reservation(link) as tag:
                if mode == "rollback":
                    self.manager._run(HOST, ssh._COMPATIBLE, digest, tag, link=link)
                else:
                    self.manager.ensure_remote_pyz(HOST, data, digest, _link=link, _tag=tag)
                stage = cache / ("run-" + tag + ".stage")
                self.manager._run(HOST, ssh._CLEANUP, interpreter=python)
                self.assertEqual(stage.read_bytes(), digest.encode())
                self.assertEqual(target.read_bytes(), data)
                if mode == "upload":
                    link.stop.set()  # No launcher yet to receive EOF.
                elif mode == "cache-hit":
                    self.manager._run(HOST, ssh._STOP, tag, "box", link=link)
                else:
                    os.utime(stage, (1_000_000, 1_000_000))
                    self.manager._run(HOST, ssh._CLEANUP, interpreter=python)
                    self.assertFalse(target.exists())
            self.assertFalse(stage.exists())

    def test_only_pre_main_contract_errors_issue_launch_receipts(self):
        for entry, confirmed in (("def main(): pass", True), ("not valid python!", True),
                                 ("def main(*, stop_requested): raise AttributeError('node state')", False),
                                 ("def main(*, stop_requested): raise TypeError('node state')", False)):
            buf = io.BytesIO()
            with ZipFile(buf, "w") as archive:
                archive.writestr("hyperade_node_agent/__init__.py", "")
                archive.writestr("hyperade_node_agent/__main__.py", entry)
            data = buf.getvalue()
            digest = hashlib.sha256(data).hexdigest()
            self.manager.pyz_builder = lambda: (data, digest)
            link = ssh._Link(HOST, True)
            with self.subTest(entry=entry), self.assertRaises(AdapterError) as ctx:
                self.manager._serve(link, False)
            self.assertEqual(ctx.exception.code, "ssh_agent_failed")
            self.assertEqual(isinstance(ctx.exception, ssh._LaunchFailure), confirmed)
            self.assertEqual(link.failed_sha, digest if confirmed else None)

    def test_two_confirmed_failures_roll_back_to_verified_archive_and_warn(self):
        data, good = ssh._build()
        self.manager.ensure_remote_pyz(HOST, data, good)
        broken = b"bad zip"
        digest = hashlib.sha256(broken).hexdigest()
        self.manager.pyz_builder = lambda: (broken, digest)
        row = dict(HOST, registration_id="a" * 32, last_good_pyz_sha256=good)
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [row]}).encode())
        with patch.object(ssh, "_BACKOFF", (.05,)):
            self.manager.restore()
            self.assertTrue(wait_until(lambda: "box" in self.hub.remote, 12))
        _, _, raw = self.manager.route("GET", API, "", {})
        self.assertEqual(json.loads(raw)["nodes"][0]["warning"], "pyz_rolled_back")
        self.assertEqual(json.loads(self.manager.path.read_bytes())["nodes"], [row])
        launches = [argv for argv in self.calls() if "--ephemeral-peer" in argv]
        self.assertEqual([argv[argv.index("--host") - 2] for argv in launches], [digest, digest, good])
        self.assertEqual(len({argv[argv.index("--host") - 1] for argv in launches}), 3)
        cache = self.root / ".cache" / "hyperade" / "agent"
        self.assertFalse(list(cache.glob("*.stage")))
        self.assertEqual(next(cache.glob("*.live")).read_bytes(), good.encode())
        self.assertEqual(self.hub.remote["box"].request("GET", "/node/v1/drop/recent", {}, None)[0], 200)
        self.manager.remove("box", cleanup_remote=True)

    def test_rollback_requires_compatible_untampered_old_archive(self):
        broken = b"invalid archive"
        digest = hashlib.sha256(broken).hexdigest()
        self.manager.ensure_remote_pyz(HOST, broken, digest)
        archive, _ = ssh._build()
        incompatible = io.BytesIO()
        with ZipFile(io.BytesIO(archive)) as source, ZipFile(incompatible, "w") as dest:
            for name in source.namelist():
                data = source.read(name)
                if name == "hyperade_node_agent/routes.py":
                    data = data.replace(b"/node/v1/", b"/node/v2/")
                dest.writestr(name, data)
        for data, good in ((broken, digest), (incompatible.getvalue(), hashlib.sha256(incompatible.getvalue()).hexdigest()),
                           ssh._build()):
            if data != broken:
                self.manager.ensure_remote_pyz(HOST, data, good)
            if data == archive:
                (self.root / ".cache" / "hyperade" / "agent" / (good + ".pyz")).write_bytes(data + b"!")
            with self.subTest(good=good), self.assertRaises(AdapterError):
                self.manager._run(HOST, ssh._COMPATIBLE, good)

    def test_rollback_streak_is_digest_specific_and_fallback_never_loops(self):
        first, second, good = "a" * 64, "b" * 64, "c" * 64
        link = ssh._Link(dict(HOST, last_good_pyz_sha256=good), True)
        tried = []

        def fail(link, digest, **kwargs):
            tried.append(digest)
            raise ssh._LaunchFailure(digest)

        with patch.object(self.manager, "probe"), patch.object(self.manager, "_check_forwarding"), \
                patch.object(self.manager, "ensure_remote_pyz"), patch.object(self.manager, "_launch", fail), \
                patch.object(self.manager, "_run", return_value=good.encode()) as check:
            for sha in (first, second, second, second, second):
                self.manager.pyz_builder = lambda: (b"", sha)
                with self.assertRaises(ssh._LaunchFailure):
                    self.manager._serve(link, False)
        self.assertEqual(tried, [first, second, second, good, second, second])
        check.assert_called_once_with(link.spec, ssh._COMPATIBLE, good, ANY, link=link)

    def test_failed_rollback_preflight_does_not_spend_the_only_attempt(self):
        digest, good = "a" * 64, "b" * 64
        self.manager.pyz_builder = lambda: (b"", digest)
        for failure in (ssh._ssh_error(b"connection reset", "ssh_bootstrap_failed", 255),
                        ssh._ssh_error(b"Permission denied", "ssh_bootstrap_failed", 255), TimeoutError(), b"wrong"):
            link = ssh._Link(dict(HOST, last_good_pyz_sha256=good), True, failed_sha=digest)
            with self.subTest(failure=failure), patch.object(self.manager, "probe"), \
                    patch.object(self.manager, "_check_forwarding"), patch.object(self.manager, "ensure_remote_pyz"), \
                    patch.object(self.manager, "_run", side_effect=[failure, good.encode()]), \
                    patch.object(self.manager, "_launch", side_effect=ssh._LaunchFailure(digest)) as launch:
                with self.assertRaises((AdapterError, TimeoutError)):
                    self.manager._serve(link, False)
                self.assertFalse(link.rollback_attempts)
                self.assertEqual(launch.call_count, 1)
                for _ in range(2):
                    with self.assertRaises(ssh._LaunchFailure):
                        self.manager._serve(link, False)
                self.assertEqual([call.args[1] for call in launch.call_args_list], [digest, digest, digest, good])
                self.assertEqual(link.rollback_attempts, {digest})

    def test_no_rollback_on_transport_timeout_identity_or_mismatched_receipt(self):
        digest, good = "a" * 64, "b" * 64
        self.manager.pyz_builder = lambda: (b"", digest)
        python = ssh._Interpreter("/usr/bin/python3", "1" * 64)
        marker = b"pyz_launch_failed:" + digest.encode() + b"\n"
        wrong = json.dumps(dict(host=IP, port=18090, node_id="other",
                                public_key=format_public_key(generate_keypair()[1]))).encode() + b"\n"
        for line, result in ((marker, 255), (marker, subprocess.TimeoutExpired("ssh", 2)),
                             (b"", 70), (marker.replace(b"aaaa", b"bbbb"), 70), (wrong, 70)):
            link = ssh._Link(dict(HOST, last_good_pyz_sha256=good), True, interpreter=python, failed_sha=digest)
            process = Mock(stdout=io.BytesIO(line))
            process.wait.side_effect = [result]
            with self.subTest(result=result, line=line), patch.object(self.manager, "probe"), \
                    patch.object(self.manager, "_check_forwarding"), patch.object(self.manager, "ensure_remote_pyz"), \
                    patch.object(self.manager, "_child", return_value=nullcontext(process)), \
                    patch.object(self.manager, "_run") as run, self.assertRaises(AdapterError):
                self.manager._serve(link, False)
            self.assertIsNone(link.failed_sha)
            self.assertEqual([c.args[1] for c in run.call_args_list], [ssh._STOP])
        for failure in (b"Permission denied", b"Host key verification failed", b"connection reset"):
            link = ssh._Link(dict(HOST, last_good_pyz_sha256=good), True, interpreter=python, failed_sha=digest)
            with patch.object(self.manager, "_run", side_effect=ssh._ssh_error(failure, "ssh_probe_failed", 255)), \
                    patch.object(self.manager, "_launch") as launch, self.assertRaises(AdapterError):
                self.manager._serve(link, False)
            self.assertIsNone(link.failed_sha)
            launch.assert_not_called()

    def test_authentication_and_save_failure_leave_last_good_unchanged(self):
        good, candidate = "a" * 64, "b" * 64
        row = dict(HOST, registration_id="c" * 32, last_good_pyz_sha256=good)
        link = self.manager._reserve(row, saved=True)
        link.agent = ssh._Agent(1234, "key", "tag", Mock(), digest=candidate)
        self.manager._save()
        client = Mock(timeout=25, stopped=Event())
        tunnel = Mock(poll=lambda: None)
        for failure in (ValueError("Handshake rejected"), ValueError("Invalid peer adapter snapshot"), None):
            client.refresh_adapters.side_effect = failure
            with patch.object(self.manager, "_save", side_effect=OSError("full")) as save, \
                    self.assertRaises(ValueError if failure else OSError):
                self.manager._monitor(link, client, tunnel)
            self.assertEqual(save.call_count, 0 if failure else 1)
            self.assertEqual(link.spec["last_good_pyz_sha256"], good)
            self.assertEqual(json.loads(self.manager.path.read_bytes())["nodes"], [row])
            self.assertNotIn("box", self.hub.remote)

    def test_remote_cache_refuses_indirect_directories_even_for_cleanup(self):
        outside = self.root / "outside"
        outside.mkdir()
        marker = outside / "keep"
        marker.touch()
        cache = self.root / ".cache" / "hyperade"
        cache.mkdir(parents=True)
        with directory_link(cache / "agent", outside):
            with self.assertRaises(AdapterError):
                self.manager.ensure_remote_pyz(HOST, *ssh._build())
            with self.assertRaises(AdapterError):
                self.manager._run(HOST, ssh._CLEANUP)
        self.assertEqual(list(outside.iterdir()), [marker])

    def test_effective_config_cannot_add_forwardings(self):
        for host in ("localforward", "remoteforward", "dynamicforward"):
            with self.subTest(host=host), self.assertRaises(AdapterError) as error:
                self.manager.connect(dict(HOST, host=host))
            self.assertEqual((error.exception.code, error.exception.status), ("ssh_extra_forwarding", 400))
            config = self.calls()[-1]
            self.assertIn("-G", config)
            self.assertEqual(config[-6:], ["-p", "2222", "-l", "dev", "--", host])
        self.assertFalse(any("-L" in call or "--ephemeral-peer" in call for call in self.calls()))

    def test_bad_bound_is_not_registered_or_forwarded(self):
        for host in ("bad-bound", "wrong-id", "changed"):
            with self.subTest(host=host), self.assertRaises(AdapterError):
                self.manager.connect(dict(HOST, host=host))
            self.assertEqual(self.manager._children, {})
        self.assertNotIn("box", self.hub.remote)
        self.assertFalse(self.manager.path.exists())
        self.assertFalse(list(self.root.glob(".cache/hyperade/agent/*.stage")))
        self.assertFalse(any("-L" in call for call in self.calls()))

    def test_close_interrupts_pending_agent_startup(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.manager.connect, dict(HOST, host="stall"))
            self.assertTrue(wait_until((self.root / "starting").exists))
            agent, = self.manager._children
            terminate, held = ssh.terminate_process, []

            def check_lock(*args):
                held.append(self.hub.lock._is_owned())
                return terminate(*args)

            with patch.object(ssh, "terminate_process", check_lock):
                self.hub.close()
            self.assertTrue(held)
            self.assertFalse(any(held))
            with self.assertRaises(AdapterError):
                result.result(timeout=2)
            self.assertIsNotNone(agent.poll())
            self.assertFalse(self.manager._children)
            self.assertFalse(self.manager._workers)
            self.assertFalse(self.manager.path.exists())

    def test_invalid_private_registry_cannot_start_ssh_or_be_overwritten(self):
        raw = json.dumps({"schema": 1, "nodes": [HOST, dict(HOST, id="other", host="-V")]}).encode()
        write_private(self.manager.path, raw)
        self.manager.restore()
        with self.assertRaises(AdapterError) as error:
            self.manager.connect(HOST)
        self.assertEqual(error.exception.code, "ssh_registry_unavailable")
        self.assertEqual(read_private(self.manager.path, max_bytes=8192), raw)
        self.assertFalse((self.root / "argv").exists())
        self.assertTrue(sensitive_segment("ssh-nodes.json"))
        self.assertTrue(is_sensitive_path("dir/SSH-NODES.json"))
        self.assertTrue(_protected("dir/ssh-nodes.json"))

    def test_owner_http_signed_routing_reconnect_and_remove(self):
        with running(GatewayServer((IP, 0), self.hub, token=TOKEN)) as server:
            def send(method, suffix="", body=None, **opts):
                status, _, raw = request(server.server_port, method, API + suffix, body, **opts)
                return status, json.loads(raw)

            self.assertEqual(send("GET", auth=False)[0], 401)
            self.assertEqual(send("GET", headers={"Forwarded": "for=client"})[0], 403)
            self.assertEqual(send("POST", "/probe", {"host": "old"}), (400, {"error": "remote_python_too_old"}))
            self.assertEqual(send("POST", body=dict(HOST, host="old")), (400, {"error": "remote_python_too_old"}))
            self.assertEqual(send("GET", "/unknown"), (404, {"error": "not_found"}))
            self.assertEqual(send("POST", "/unknown", {}), (404, {"error": "not_found"}))
            self.assertEqual(send("DELETE", "/unknown")[0], 404)
            self.assertEqual(send("GET", "/unknown/reconnect")[0], 404)
            self.assertEqual(send("GET", "/probe")[0], 405)
            self.assertEqual(send("DELETE", "/config-hosts")[0], 405)
            before_add = len(self.calls())
            with patch.object(ssh, "parse_ssh_config_hosts", return_value=["build-host"]):
                self.assertEqual(send("GET", "/config-hosts"), (200, {"hosts": ["build-host"]}))
            spec = dict(HOST, host="unknown")
            status, added = send("POST", body=dict(spec, accept_new_host_key=True))
            self.assertEqual(status, 201, added)
            self.assertEqual(added["id"], "box")
            self.assertEqual(send("GET", "/box")[0], 405)
            self.assertEqual(send("GET", "/box/reconnect")[0], 405)
            self.assertTrue(wait_until(lambda: self.hub.remote["box"].connected))
            self.assertEqual(send("GET")[1]["nodes"][0]["host"], "unknown")
            saved_nodes = json.loads(read_private(self.manager.path, max_bytes=8192))["nodes"]
            self.assertEqual(len(saved_nodes), 1)
            saved_copy = dict(saved_nodes[0])
            self.assertRegex(saved_copy.pop("registration_id"), r"^[0-9a-f]{32}$")
            self.assertEqual(saved_copy.pop("last_good_pyz_sha256"), ssh._build()[1])
            self.assertEqual(saved_copy, spec)
            self.assertFalse(self.hub.config.exists())
            self.assertFalse(list(self.root.rglob("peers.json")))
            self.assertFalse(list(self.root.rglob("nodes.json")))
            state = self.hub.state()
            row, = [row for row in state["nodes"] if row["id"] == "box"]
            self.assertEqual((row["transport"], row["online"]), ("ssh", True))
            self.assertFalse(row.keys() & {"host", "user"})
            self.assertEqual(state["peers"], [])
            client, target = self.hub.route_node("GET", "/api/nodes/box/drop/recent", "")
            self.assertIsInstance(client, RemoteNode)
            self.assertEqual(client.request("GET", target, {}, None)[0], 200)
            self.assertEqual(self.hub.unpair_node("box")[0], 403)
            old = tuple(self.manager._children)
            self.assertEqual(len(old), 2)
            self.assertEqual(send("POST", "/box/reconnect", {})[0], 200)
            self.assertTrue(all(child.poll() is not None for child in old))
            self.assertTrue(client.stopped.is_set())
            children = tuple(self.manager._children)
            self.assertEqual(len(children), 2)
            self.assertEqual(send("DELETE", "/box?cleanup_remote=true")[0], 400)
            self.assertEqual(send("DELETE", "/box?cleanup_remote=1")[0], 200)
            self.assertTrue(all(child.poll() is not None for child in children))
            self.assertFalse(self.manager._workers)
            self.assertEqual(send("GET"), (200, {"nodes": []}))
            self.assertNotIn("box", self.hub.remote)
            self.assertFalse((self.root / ".cache" / "hyperade" / "agent").exists())
            calls = self.calls()[before_add:]
            self.assertEqual(sum("StrictHostKeyChecking=accept-new" in argv for argv in calls), 1)
            for argv in calls:
                self.assertEqual(argv[argv.index("--") + 1], "unknown")
                if "-L" in argv:
                    self.assertRegex(argv[argv.index("-L") + 1], r"^127\.0\.0\.1:\d+:127\.0\.0\.1:\d+$")
                    self.assertNotIn("ClearAllForwardings=yes", argv)
                    for key in ("ExitOnForwardFailure=yes", "ServerAliveInterval=15", "ServerAliveCountMax=3",
                                "ForwardX11=no", "Tunnel=no"):
                        self.assertIn(key, argv)
                if "--ephemeral-peer" in argv:
                    self.assertEqual(argv[argv.index("--ephemeral-peer") + 1], format_public_key(self.hub.public))
                    self.assertEqual(argv[argv.index("--parent-stdin-grace") + 1], "120")

    def test_drop_restarts_tunnel_close_and_private_restore(self):
        node_id = self.manager.connect({"host": "worker", "name": "Worker"})["id"]
        original = self.hub.remote[node_id]
        children = tuple(self.manager._children)
        tunnel, = [p for p in children if "-L" in p.args]
        tunnel.terminate()
        self.assertTrue(wait_until(lambda: node_id in self.hub.remote and self.hub.remote[node_id] is not original))
        agent, = [p for p in children if p is not tunnel]
        self.assertIsNone(agent.poll())
        self.assertEqual(sum("--ephemeral-peer" in argv for argv in self.calls()), 1)
        current = tuple(self.manager._children)
        self.manager.close()
        self.assertTrue(all(child.poll() is not None for child in current))
        self.assertFalse(self.manager._workers)
        self.assertNotIn(node_id, self.hub.remote)
        self.assertTrue(self.manager.path.exists())
        self.hub.ssh_nodes = ssh.SshNodeManager(self.hub, ssh_bin=self.manager.ssh_bin)
        self.hub.ssh_nodes.restore()
        self.assertTrue(wait_until(lambda: node_id in self.hub.remote))
        self.hub.ssh_nodes.remove(node_id)
        self.assertTrue(list(self.root.glob(".cache/hyperade/agent/*.pyz")))

    def test_stdin_loss_reuses_authenticated_agent_and_reconciles_only_its_tasks(self):
        # Real sshd owns the agent, not the local SSH job. Give it a separate
        # process so killing the local channel produces EOF, not an agent kill.
        processes = ExitStack()
        self.addCleanup(processes.close)

        def start_remote(channel):
            args = channel.args
            remote = shlex.split(" ".join(args[args.index("--") + 2:]))
            # Give this detached actor the same POSIX executable name as FAKE_SSH.
            remote[2] = "import sys; sys.executable = sys.argv.pop(1)\n" + remote[2]
            remote.insert(3, remote[0])
            self.actor = processes.enter_context(subprocess.Popen(
                [*PYTHON, "-I", *remote[1:]], cwd=self.root, env=isolated_env(self.root),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
            processes.callback(self.actor.kill)
            return ssh.SshNodeManager._bound(self.actor)

        with patch.object(self.manager, "_bound", start_remote):
            self.manager.connect(dict(HOST, host="stall"))
        link = self.manager._links["box"]
        first = self.hub.remote["box"]
        # Another connection's cleanup cannot remove the live run copy or its content-addressed cache.
        self.manager._run(HOST, ssh._CLEANUP)
        cache = self.root / ".cache" / "hyperade" / "agent"
        self.assertTrue((cache / (link.agent.digest + ".pyz")).is_file())
        self.assertTrue((cache / ("run-" + link.agent.tag + ".pyz")).is_file())
        with self.hub.store.transaction() as db:
            for node in ("box", "other"):
                tasks.start(db, (node, "codex", "thread"), {"turn_id": "one"},
                            node_generation=link.spec["registration_id"] if node == "box" else None)
        reconciled = Event()
        with patch.object(self.hub, "_reconcile_task", side_effect=lambda task: reconciled.set() or True) as reconcile:
            self.actor.stdin.close()
            link.agent.process.terminate()
            self.assertTrue(reconciled.wait(10))
            self.assertEqual([c.args[0]["node_id"] for c in reconcile.call_args_list], ["box"])
            worker = self.hub._reconciler
            self.assertIsNotNone(worker)
            self.assertIsNotNone(link.agent.expires)
            self.assertIsNone(self.actor.poll())
            current = self.hub.remote["box"]
            self.assertIsNot(first, current)
            self.assertEqual(current.key, first.key)
            self.assertEqual(current.request("GET", "/node/v1/drop/recent", {}, None)[0], 200)
            reconciled.clear()
            self.manager.reconnect("box")
            self.assertTrue(reconciled.wait(5))
            self.assertIs(self.hub._reconciler, worker)
        calls = self.calls()
        self.assertEqual(sum("--ephemeral-peer" in call for call in calls), 1)
        forwarded = [call[call.index("-L") + 1].split(":")[-1] for call in calls if "-L" in call]
        self.assertEqual(forwarded, [str(link.agent.port)] * 3)
        # An unrelated retirement request cannot stop or overlap this actor.
        with self.assertRaises(AdapterError) as busy:
            self.manager._run(HOST, ssh._STOP, "0" * 32, "box", error="ssh_agent_busy")
        self.assertEqual(busy.exception.code, "ssh_agent_busy")
        self.assertIsNone(self.actor.poll())
        self.manager.remove("box")
        self.assertEqual(self.actor.wait(timeout=5), 0)

    def test_refresh_uses_remaining_handshake_and_grace_deadline(self):
        tunnel = Mock()
        tunnel.poll.return_value = None
        client = Mock(timeout=25, stopped=Event())
        link = ssh._Link(HOST, True, agent=Mock(expires=110))
        observed = []
        client.refresh_adapters.side_effect = lambda: observed.append(client.timeout)
        with patch.object(ssh, "monotonic", side_effect=[100, 101, 103, 111]), self.assertRaises(AdapterError):
            self.manager._authenticate(link, client, tunnel)
        self.assertEqual(observed, [7])
        self.assertEqual(client.timeout, 25)

    def test_backoff_caps_and_is_cancellable(self):
        # Exercise the supervisor's retry policy without sleeping for a minute.
        link = ssh._Link(HOST, True)
        with patch.object(self.manager, "_serve", side_effect=OSError), \
                patch.object(link.stop, "wait", side_effect=[False] * 4 + [True]) as wait:
            self.manager._supervise(link, False)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [2, 5, 15, 30, 30])
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [dict(HOST, host="old")]}).encode())
        self.manager.restore()
        self.assertTrue(self.manager._links["box"].ready.wait(5))
        self.assertEqual(self.manager._links["box"].error, ("remote_python_too_old", 400))
        self.manager.remove("box")
        self.assertFalse(self.manager._workers)

    def test_tunnel_and_demo_cannot_manage_any_ssh_route(self):
        public = "mobile.example.test"
        routes = (("GET", ""), ("POST", ""), ("GET", "/config-hosts"), ("POST", "/probe"),
                  ("POST", "/box/reconnect"), ("DELETE", "/box"), ("DELETE", "/box?cleanup_remote=1"))
        with running(GatewayServer((IP, 0), self.hub, token=TOKEN)) as primary, \
                running(primary.tunnel_listener(0, public, Mock())) as tunnel:
            for method, suffix in routes:
                with self.subTest(method=method, suffix=suffix):
                    body = HOST if method == "POST" else None
                    status, _, raw = request(tunnel.server_port, method, API + suffix, body, {"Host": public})
                    self.assertEqual((status, json.loads(raw)), (403, {"error": "local_setup_only"}))
            self.hub.toggle_demo(True)
            for method, suffix in routes:
                with self.subTest(method=method, suffix=suffix):
                    body = HOST if method == "POST" else None
                    self.assertEqual(request(primary.server_port, method, API + suffix, body)[0], 409)
            self.assertFalse((self.root / "argv").exists())

    def test_r1b_regression_guards(self):
        # #7: _authenticate closes idle pooled sockets before returning.
        tunnel_proc = Mock()
        tunnel_proc.poll.return_value = None
        client = Mock(timeout=25, stopped=Event())
        link = ssh._Link(HOST, True, agent=Mock(expires=None))
        self.manager._authenticate(link, client, tunnel_proc)
        client.close_idle.assert_called_once()
        # #10: sqlite3.Error during tasks.pending must not save link or leave fake success.
        import sqlite3, zipfile
        bad = ssh._Link(dict(HOST, id="sqlfail"), False, agent=None)
        self.manager._links["sqlfail"] = bad
        try:
            with patch.object(self.manager, "_authenticate"), \
                    patch.object(ssh.tasks, "pending", side_effect=sqlite3.OperationalError("locked")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.manager._monitor(bad, Mock(), tunnel_proc)
        finally:
            self.manager._links.pop("sqlfail", None)
        self.assertFalse(bad.saved)
        self.assertNotIn("sqlfail", self.hub.remote)
        # #5a: initial-connect failure retires launched remote agent so its lock is not leaked.
        init_link = ssh._Link(dict(HOST, id="initfail"), False)
        def fail_after_launch(l, _accept):
            l.agent = ssh._Agent(12345, "k", "t" * 32, Mock(poll=lambda: None))
            raise AdapterError(502, "ssh_forward_failed", "boom")
        with patch.object(self.manager, "_serve", side_effect=fail_after_launch), \
                patch.object(self.manager, "_retire") as retire:
            self.manager._supervise(init_link, False)
        retire.assert_called_once_with(init_link)
        self.assertEqual(init_link.error, ("ssh_forward_failed", 502))
        # #5b: transient forward failure while remote lock is held preserves healthy agent during grace.
        reuse_link = ssh._Link(dict(HOST, id="reuseok"), True,
                               agent=ssh._Agent(12345, "k", "u" * 32, Mock(poll=lambda: 0), expires=ssh.monotonic() + 60))
        with patch.object(self.manager, "_check_forwarding"), \
                patch.object(self.manager, "_forward", side_effect=AdapterError(502, "ssh_forward_failed", "blip")), \
                patch.object(self.manager, "_run", return_value=b"alive"), \
                patch.object(self.manager, "_retire") as retire:
            with self.assertRaises(AdapterError):
                self.manager._serve(reuse_link, False)
        retire.assert_not_called()
        self.assertIsNotNone(reuse_link.agent)
        # #5c: _bound failure before link.agent is set still retires the launched tag via _STOP.
        bound_link = ssh._Link(dict(HOST, id="boundfail"), False, interpreter=ssh._Interpreter("/usr/bin/python3", "a" * 64))
        run_calls = []
        with patch.object(self.manager, "probe"), \
                patch.object(self.manager, "_check_forwarding"), \
                patch.object(self.manager, "ensure_remote_pyz"), \
                patch.object(self.manager, "_child", return_value=nullcontext(Mock())), \
                patch.object(self.manager, "_bound", side_effect=AdapterError(502, "ssh_agent_failed", "eof")), \
                patch.object(self.manager, "_run", side_effect=lambda *a, **kw: run_calls.append(a) or b""):
            with self.assertRaises(AdapterError) as exc_ctx:
                self.manager._serve(bound_link, False)
        self.assertEqual(exc_ctx.exception.code, "ssh_agent_failed")
        self.assertTrue(any(len(c) >= 4 and c[1] is ssh._STOP and c[3] == "boundfail" for c in run_calls), run_calls)
        # #4: _CLEANUP skips active run-*.live / run-*.pyz owned by a sibling agent.
        agent_dir = self.root / ".cache" / "hyperade" / "agent"
        for part in (self.root / ".cache", self.root / ".cache" / "hyperade", agent_dir):
            part.mkdir(mode=0o700, exist_ok=True)
            os.chmod(part, 0o700)
        (agent_dir / ("a" * 64 + ".pyz")).write_bytes(b"cached")
        (agent_dir / ("run-" + "b" * 32 + ".live")).write_bytes(b"")
        (agent_dir / ("run-" + "b" * 32 + ".live")).chmod(0o600)
        (agent_dir / ("run-" + "b" * 32 + ".pyz")).write_bytes(b"running")
        (agent_dir / ("run-" + "c" * 32 + ".pyz")).write_bytes(b"stale")
        self.manager._run(HOST, ssh._CLEANUP)
        remaining = sorted(p.name for p in agent_dir.iterdir())
        self.assertEqual(remaining, ["run-" + "b" * 32 + ".live", "run-" + "b" * 32 + ".pyz"])
        # #1 & #2: build_node_pyz includes task_handoff/export_thread and skips hardlinked .py files.
        builder = runpy.run_path(str(BUILDER))
        pyz_bytes, _ = builder["build_node_pyz_bytes"]()
        with zipfile.ZipFile(io.BytesIO(pyz_bytes)) as zf:
            names = set(zf.namelist())
        self.assertIn("hyperade_ops_dx/task_handoff.py", names)
        self.assertIn("hyperade_ops_dx/export_thread.py", names)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            outside = root / "secret_target.py"
            outside.write_text("SECRET = 1\n", encoding="utf-8")
            for i, project in enumerate(builder["_PACKAGES"]):
                name = "hyperade_adapter_base" if project == "adapters/base" else f"hyperade_fixture_{i}"
                package = root / "packages" / project / name
                package.mkdir(parents=True)
                (package / "__init__.py").write_text("", encoding="utf-8")
                if i == 0:
                    os.link(outside, package / "linked.py")
            built, _ = builder["build_node_pyz_bytes"](root)
            with zipfile.ZipFile(io.BytesIO(built)) as zf:
                self.assertNotIn("hyperade_fixture_0/linked.py", zf.namelist())
        # #11: Tunnel SSH matching must respect segment boundary (/api/mesh/ssh-other is not 403).
        public = "mobile.example.test"
        with running(GatewayServer((IP, 0), self.hub, token=TOKEN)) as primary, \
                running(primary.tunnel_listener(0, public, Mock())) as tunnel:
            status, _, raw = request(tunnel.server_port, "GET", API + "-other", None, {"Host": public})
            self.assertNotEqual(status, 403, raw)

    def test_delete_and_reuse_node_id_isolates_tasks_and_backfills_legacy(self):
        # Legacy registry without registration_id is lazily backfilled and binds legacy tasks.
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [HOST]}).encode())
        with self.hub.store.transaction() as db:
            tasks.start(db, ("box", "codex", "legacy"), {"turn_id": "l1"})
        with patch.object(self.manager, "_start"):
            self.manager.restore()
        legacy_reg = self.manager._links["box"].spec["registration_id"]
        self.assertRegex(legacy_reg, r"^[0-9a-f]{32}$")
        with self.hub.store.transaction() as db:
            self.assertEqual(tasks.pending(db, "box", node_generation=legacy_reg)[0]["thread_id"], "legacy")
        self.manager._links.clear()
        self.manager.path.unlink()
        with self.hub.store.transaction() as db:
            tasks.revoke_node(db, "box", legacy_reg)

        # User-supplied registration_id on connect is rejected.
        with self.assertRaises(ValueError):
            self.manager.connect(dict(HOST, registration_id="a" * 32))

        first = self.manager.connect(dict(HOST, host="worker"))
        reg_a = first["registration_id"]
        with self.hub.store.transaction() as db:
            t_run = tasks.start(db, ("box", "codex", "run"), {"turn_id": "r1"}, node_generation=reg_a)
            t_wait = tasks.start(db, ("box", "codex", "wait"), {"turn_id": "w1"}, node_generation=reg_a)
            tasks.transition(db, t_wait, "WAITING_APPROVAL")
            self.assertIsNotNone(t_run)
        # Reconnect keeps registration_id and reconciles A's tasks.
        reconciled = Event()
        seen_ids = []

        def track(task):
            seen_ids.append((task["thread_id"], task["node_generation"]))
            if len(seen_ids) >= 2:
                reconciled.set()
            return True

        with patch.object(self.hub, "_reconcile_task", side_effect=track):
            reconnected = self.manager.reconnect("box")
            self.assertEqual(reconnected["registration_id"], reg_a)
            self.assertTrue(reconciled.wait(5))
        self.assertEqual(set(seen_ids), {("run", reg_a), ("wait", reg_a)})

        # Removing host A revokes & aborts pending tasks.
        self.manager.remove("box")
        self.assertEqual(self.hub.list_tasks({"node_id": "box"})["tasks"], [])
        with self.hub.store.transaction() as db:
            rows = [r for r in tasks.list_tasks(db, node_id="box", include_revoked=True) if r["node_generation"] == reg_a]
            self.assertEqual({r["state"] for r in rows}, {"ABORTED"})
            self.assertEqual({r["last_error"] for r in rows}, {"node_removed"})

        # Re-adding same node_id as host B issues a fresh registration_id and never reconciles A's tasks.
        with patch.object(self.hub, "_reconcile_task", side_effect=AssertionError("stale task reconciled")):
            second = self.manager.connect(dict(HOST, host="worker"))
            self.assertNotEqual(second["registration_id"], reg_a)
            self.assertTrue(wait_until(lambda: "box" in self.hub.remote and self.hub.remote["box"].connected))
            # Even a manually passed stale task dict is dropped without reading host B.
        with patch.object(self.hub, "read_agent", side_effect=AssertionError("queried host B")):
            self.assertTrue(self.hub._reconcile_task(
                dict(id=999, node_id="box", adapter_id="codex", thread_id="run",
                     state="RUNNING", updated_at=0.0, node_generation=reg_a)))
        self.manager.remove("box")

    def test_generation_accepts_a_projection_stub_but_not_stopped_or_pending_links(self):
        link = SimpleNamespace(spec=dict(HOST, registration_id="a" * 32))
        with patch.dict(self.manager._links, box=link):
            self.assertEqual(self.manager.generation("box"), "a" * 32)
            link.spec["pending_removal"] = True
            self.assertIsNone(self.manager.generation("box"))
            link.spec.pop("pending_removal")
            link.stop = Event()
            link.stop.set()
            self.assertIsNone(self.manager.generation("box"))
        self.assertIsNone(self.manager.generation("box"))

    def test_revoke_without_link_only_scrubs_a_node_without_another_owner(self):
        with self.hub.store.transaction() as db:
            self.assertTrue(search.claim_ssh(db, "box", "current", "stamp"))
            search.index_thread(db, "box", "codex", dict(id="t", title="Preserved"))
        with self.hub.lock, patch.object(self.hub, "_scrub_node_memory", wraps=self.hub._scrub_node_memory) as scrub:
            self.manager._purge_revoked("box", "old")
            scrub.assert_not_called()
            self.manager._purge_revoked("gone", "old")
            scrub.assert_called_once_with("gone")
        with self.hub.store.transaction() as db:
            self.assertTrue(search.ssh_revoked(db, "gone", "old"))
            self.assertTrue(search.ssh_revoked(db, "box", "old"))
            self.assertTrue(search.owns_ssh(db, "box", "current", "stamp"))
            self.assertTrue(search.query(db, "Preserved"))

    def test_first_connection_write_failure_does_not_reserve_the_index(self):
        link = self.manager._reserve(dict(HOST, registration_id="a" * 32), saved=False)
        with patch.object(ssh, "write_private", side_effect=OSError("full")), self.assertRaises(OSError):
            self.manager._save(adding=link)
        self.assertNotIn("box", self.manager._search_owners)
        with self.hub.store.transaction() as db:
            self.assertIsNone(search.ssh_owner(db, "box"))
        self.manager._save(adding=link)
        self.assertEqual(self.manager.snapshot_ownership()[1], {"box"})

    def test_revb_restore_always_backfills_and_remove_failure_is_retryable(self):
        import sqlite3
        from hyperade_hub_gateway.remote import CursorReset

        # #2: restore() backfills legacy empty-gen tasks even when registration_id is already on disk.
        reg = "b" * 32
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [dict(HOST, registration_id=reg)]}).encode())
        with self.hub.store.transaction() as db:
            tasks.start(db, ("box", "codex", "legacy2"), {"turn_id": "l2"})
        with patch.object(self.manager, "_start"):
            self.manager.restore()
        with self.hub.store.transaction() as db:
            self.assertEqual(tasks.pending(db, "box", node_generation=reg)[0]["thread_id"], "legacy2")

        # #1/#2/#3: queue a projection, record an event + cursor, then fail revoke_node once.
        self.hub.log.add({"type": "turn.delta", "node_id": "box", "adapter_id": "codex",
                          "thread_id": "legacy2", "payload": {"delta": "x"}}, node_generation=reg)
        old_cursor = self.hub.log.cursor()
        self.hub.log._projections.append((lambda db: tasks.create(db, "box", "codex", "zombie", reg), "box", reg))

        with patch.object(tasks, "revoke_node", side_effect=sqlite3.OperationalError("locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager.remove("box")
        # Node ID remains reserved (pending_removal persisted) and queued projection was purged.
        self.assertEqual(len(self.hub.log._projections), 0)
        with self.assertRaises(AdapterError) as ctx:
            self.manager.connect(dict(HOST, host="worker"))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "node_id_already_registered"))
        self.assertEqual(self.manager.rows(), [])
        # Persisted pending_removal stays reserved across restart if revoke fails again, then cleans tasks+events+search (S3).
        saved = json.loads(self.manager.path.read_bytes())
        self.assertTrue(saved["nodes"][0]["pending_removal"])
        with patch.object(search, "purge_nodes", wraps=search.purge_nodes) as spy_purge:
            fresh_fail = ssh.SshNodeManager(self.hub, ssh_bin=self.manager.ssh_bin)
            self.hub.ssh_nodes = self.manager = fresh_fail
            with patch.object(tasks, "revoke_node", side_effect=sqlite3.OperationalError("still locked")):
                fresh_fail.restore()
            self.assertIn("box", fresh_fail)
            # #5: concurrent reconnect() cannot resurrect a pending_removal link after wait.
            old_link = fresh_fail._links["box"]
            old_link.spec["pending_removal"] = False
            old_link.worker = Mock(join=lambda: old_link.spec.__setitem__("pending_removal", True))
            with self.assertRaises(AdapterError) as rctx:
                fresh_fail.reconnect("box")
            self.assertEqual((rctx.exception.status, rctx.exception.code), (409, "ssh_stopped"))

            fresh_ok = ssh.SshNodeManager(self.hub, ssh_bin=self.manager.ssh_bin)
            self.hub.ssh_nodes = self.manager = fresh_ok
            fresh_ok.restore()
            self.assertNotIn("box", fresh_ok)
            self.assertTrue(any(call.args[1] == {"box"} for call in spy_purge.call_args_list))
        with self.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE node_id='box'").fetchone()[0], 0)
        with self.assertRaises(CursorReset):
            self.hub.log.read(old_cursor, Event())

    def test_revb_r1_backfill_save_and_bind_failures_fail_closed(self):
        import sqlite3

        # #4: _save() failure during registration_id backfill does NOT bind tasks or start the node.
        write_private(self.manager.path, json.dumps({"schema": 1, "nodes": [HOST]}).encode())
        with self.hub.store.transaction() as db:
            tasks.start(db, ("box", "codex", "legacy3"), {"turn_id": "l3"})
        with patch.object(self.manager, "_save", side_effect=OSError("disk full")), \
                patch.object(self.manager, "_start") as spy_start:
            self.manager.restore()
            spy_start.assert_not_called()
        self.assertTrue(self.manager._load_error)
        self.assertNotIn("box", self.manager)
        self.assertTrue(self.manager.is_blocked("box"))
        # Rev-B R1b #2: mesh pairing/check is rejected while SSH registry failed or ID is reserved.
        with self.assertRaises(AdapterError) as mctx:
            self.hub._check_mesh_id({"id": "box", "public_key": "pk"}, None)
        self.assertEqual((mctx.exception.status, mctx.exception.code), (503, "ssh_registry_unavailable"))
        # Even if _load_error were cleared without a successful restore, _reserved_failed_ids still blocks "box".
        self.manager._load_error = False
        try:
            with self.assertRaises(AdapterError) as mctx2:
                self.hub._check_mesh_id({"id": "box", "public_key": "pk"}, None)
            self.assertEqual((mctx2.exception.status, mctx2.exception.code), (409, "node_id_already_registered"))
        finally:
            self.manager._load_error = True
        with self.hub.store.transaction() as db:
            row, = tasks.pending(db, "box")
            self.assertEqual(row["node_generation"], "")

        # #4: bind_node_generation() failure after _save() also fails closed without starting the node.
        with patch.object(tasks, "bind_node_generation", side_effect=sqlite3.OperationalError("busy")), \
                patch.object(self.manager, "_start") as spy_start:
            self.manager.restore()
            spy_start.assert_not_called()
        self.assertTrue(self.manager._load_error)
        reg = json.loads(self.manager.path.read_bytes())["nodes"][0]["registration_id"]
        self.assertRegex(reg, r"^[0-9a-f]{32}$")

        # Retrying restore() succeeds, binds legacy3 to persisted reg, and starts the node.
        with patch.object(self.manager, "_start") as spy_start:
            self.manager.restore()
            spy_start.assert_called_once()
        self.assertFalse(self.manager._load_error)
        with self.hub.store.transaction() as db:
            self.assertEqual(tasks.pending(db, "box", node_generation=reg)[0]["thread_id"], "legacy3")
        self.manager._links.clear()
