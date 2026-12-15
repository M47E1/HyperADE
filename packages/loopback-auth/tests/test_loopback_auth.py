import errno
import hmac
import http.client
import os
import stat
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hyperade_loopback_auth import (  # noqa: E402
    BrowserSessions, ENV_TOKEN, HEADER_NONCE, HEADER_PROOF, HEADER_TOKEN,
    accepts, browser_ticket, checked, create, current, default_token_path, proof, verify_peer,
)
from hyperade_loopback_auth import fs  # noqa: E402

TOKEN = "ab" * 32
TICKET = "cd" * 32


class TokenTests(unittest.TestCase):
    def test_create_read_rotate_and_invalid_file(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base).resolve() / "auth" / "loopback.token"
            first = create(path)
            self.assertEqual(current(path), first)
            second = create(path)
            self.assertNotEqual(second, first)
            self.assertEqual(current(path), second)
            self.assertEqual(len(list(path.parent.iterdir())), 1)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            for invalid in (b"z" * 64, b"a" * 65, b"a" * 63, b"\xff" * 64):
                path.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    current(path)

    def test_isolated_environment_and_closed_publication(self):
        with patch.dict(os.environ, {ENV_TOKEN: TOKEN}):
            self.assertEqual(create(isolated=True), TOKEN)
            with self.assertRaises(ValueError):
                create("not-written", isolated=True)
        with patch.dict(os.environ, {ENV_TOKEN: "invalid"}):
            with self.assertRaises(ValueError):
                create(isolated=True)
        with patch.dict(os.environ, {}, clear=True):
            a, b = create(isolated=True), create(isolated=True)
            self.assertEqual(checked(a), a)
            self.assertNotEqual(a, b)

    def test_token_encoding_and_constant_time_comparison_contract(self):
        self.assertTrue(accepts(TOKEN, TOKEN))
        self.assertFalse(accepts(TOKEN, TOKEN.upper()))
        self.assertFalse(accepts(TOKEN, "ａｂ" * 32))
        for invalid in (None, b"a" * 64, TOKEN + "\n", "g" * 64, "ａ" * 64):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                checked(invalid)
        self.assertEqual(proof(TOKEN, "ab"), hmac.digest(TOKEN.encode("ascii"), b"hyperade-health:ab", "sha256").hex())

    def test_default_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            env = {"LOCALAPPDATA": str(root), "XDG_STATE_HOME": str(root)}
            with patch.dict(os.environ, env):
                app = "Example" if os.name == "nt" else "example"
                self.assertEqual(default_token_path("Example"), root / app / "loopback.token")
            with patch.dict(os.environ, {"LOCALAPPDATA": "relative", "XDG_STATE_HOME": "relative"}):
                if os.name == "nt":
                    with self.assertRaises(ValueError):
                        default_token_path()
                else:
                    self.assertEqual(default_token_path(), Path.home() / ".local/state/hyperade/loopback.token")
        with self.assertRaises(ValueError):
            default_token_path("../elsewhere")

    def test_hardlinked_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base).resolve() / "token"
            create(path)
            os.link(path, path.with_name("other"))
            with self.assertRaises(PermissionError):
                current(path)

    def test_posix_exclusive_nofollow_mode_and_atomic_replace_mocked(self):
        path = Path("/safe/token")
        @contextmanager
        def parent(*_args, **_kwargs):
            yield 42

        with (patch.object(fs, "_posix_parent", parent),
              patch.object(fs.os, "lstat", side_effect=FileNotFoundError),
              patch.object(fs.os, "O_NOFOLLOW", 1 << 28, create=True),
              patch.object(fs.os, "open", return_value=43) as opened,
              patch.object(fs, "_write_fd") as written,
              patch.object(fs.os, "replace") as replaced):
            fs._posix_write(path, TOKEN.encode("ascii"))
            temp, flags, mode = opened.call_args.args
            self.assertEqual(flags, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW)
            self.assertEqual(mode, 0o600)
            self.assertEqual(opened.call_args.kwargs, {"dir_fd": 42})
            written.assert_called_once_with(43, TOKEN.encode("ascii"))
            replaced.assert_called_once_with(temp, "token", src_dir_fd=42, dst_dir_fd=42)

    def test_posix_ancestor_symlink_rejected_before_open_mocked(self):
        # PurePosixPath remains usable for exercising the POSIX logic on Windows.
        from pathlib import PurePosixPath
        directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700)
        symlink = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        with (patch.object(fs.os, "O_NOFOLLOW", 1 << 28, create=True),
              patch.object(fs.os, "O_DIRECTORY", 1 << 27, create=True),
              patch.object(fs.os, "lstat", side_effect=[directory, symlink]),
              patch.object(fs.os, "open", return_value=42) as opened,
              patch.object(fs.os, "close") as closed):
            with self.assertRaises(PermissionError):
                with fs._posix_parent(PurePosixPath("/redirect/safe/token"), create=False):
                    self.fail("must refuse symlink ancestor")
            self.assertEqual(opened.call_count, 1)
            closed.assert_called_once_with(42)

    @unittest.skipUnless(os.name == "nt", "Win32 security descriptors and junctions")
    def test_windows_dacl_and_reparse_point(self):
        import ctypes as c
        import subprocess
        from hyperade_loopback_auth import _windows as win

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            token_path = base / "private" / "token"
            token = create(token_path)
            # Read the ACL from the live handle, rather than from the creator's inputs.
            handle = win._open(token_path, win._READ, 1, win._OPEN, win._REPARSE)
            descriptor = c.c_void_p()
            try:
                self.assertEqual(win._get_security(handle, 1, 5, None, None, None, None, c.byref(descriptor)), 0)
                actual = win._descriptor_text(descriptor)
                self.assertRegex(actual, r"D:P(?:AI|AR)*\(A;;FA;;;[^()]+\)$")
                expected = c.c_void_p()
                sid = win._user_sid()
                try:
                    self.assertTrue(win._sddl(f"O:{sid}D:P(A;;FA;;;{sid})", 1, c.byref(expected), None))
                    self.assertEqual(win._dacl_text(actual), win._dacl_text(win._descriptor_text(expected)))
                finally:
                    if expected.value:
                        win._free(expected)
            finally:
                if descriptor.value:
                    win._free(descriptor)
                win._close(handle)
            self.assertEqual(current(token_path), token)
            redirected = base / "redirected"
            command = [os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe"),
                       "/d", "/c", "mklink", "/J", str(redirected), str(token_path.parent)]
            subprocess.run(command, check=True, capture_output=True)
            try:
                self.assertTrue(redirected.lstat().st_file_attributes & 0x400)
                with self.assertRaises(PermissionError):
                    current(redirected / "token")
                with self.assertRaises(PermissionError):
                    create(redirected / "new-token")
            finally:
                redirected.rmdir()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        nonce = self.headers.get(HEADER_NONCE, "")
        self.server.seen_nonce.append(nonce)
        self.server.health_socket = self.connection
        mode = self.server.mode
        value = "00" * 32 if mode == "forged" else proof(self.server.token, nonce)
        body = b"ok"
        self.send_response(403 if mode == "status" else 200)
        self.send_header(HEADER_PROOF, value)
        if mode == "duplicate_proof":
            self.send_header(HEADER_PROOF, value)
        self.send_header("Content-Length", "4097" if mode == "oversized" else str(len(body)))
        if mode == "duplicate_length":
            self.send_header("Content-Length", str(len(body)))
        if mode == "close":
            self.send_header("Connection", "close")
        if mode == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.posts.append((self.connection is self.server.health_socket, self.path))
        valid = accepts(self.server.token, self.headers.get(HEADER_TOKEN, ""))
        self.send_response(200 if valid else 403)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(TICKET)))
        self.end_headers()
        self.wfile.write(TICKET.encode("ascii"))


class QuietHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        # Rejected health probes deliberately close the socket early.
        if isinstance(error, ConnectionError) or (isinstance(error, OSError) and (
            error.errno in (errno.ECONNABORTED, errno.ECONNRESET, errno.EPIPE)
            or getattr(error, "winerror", None) in (10053, 10054)
        )):
            return
        super().handle_error(request, client_address)


@contextmanager
def http_server(mode="good", token=TOKEN):
    with QuietHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.mode, server.token = mode, token
        server.seen_nonce, server.health_socket, server.posts = [], None, []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class PeerTests(unittest.TestCase):
    def test_pinned_peer_and_random_nonce(self):
        with http_server() as server:
            host, port = server.server_address
            with http_connection(host, port) as conn:
                self.assertEqual(verify_peer(conn, TOKEN, host=f"{host}:{port}"), b"ok")
                sock = conn.sock
                self.assertEqual(verify_peer(conn, TOKEN, host=f"{host}:{port}"), b"ok")
                self.assertIs(conn.sock, sock)
                self.assertEqual(conn.auto_open, 0)
            self.assertEqual(len(set(server.seen_nonce)), 2)
            self.assertRegex(server.seen_nonce[0], r"^[0-9a-f]{48}$")

    def test_forged_closed_oversized_and_ambiguous_responses(self):
        for mode in ("forged", "close", "oversized", "duplicate_proof", "duplicate_length", "chunked", "status"):
            with self.subTest(mode=mode), http_server(mode) as server, http_connection(*server.server_address) as conn:
                with self.assertRaises(ConnectionError):
                    verify_peer(conn, TOKEN)
                self.assertIsNone(conn.sock)

    def test_ticket_post_uses_same_socket_and_is_not_sent_to_forgery(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base).resolve() / "token"
            token = create(path)
            for mode in ("good", "forged"):
                with http_server(mode, token) as server:
                    host, port = server.server_address
                    if mode == "good":
                        self.assertEqual(browser_ticket(path, host=host, port=port), TICKET)
                        self.assertEqual(server.posts, [(True, "/api/browser/ticket")])
                    else:
                        with self.assertRaises(ConnectionError):
                            browser_ticket(path, host=host, port=port)
                        self.assertEqual(server.posts, [])


@contextmanager
def http_connection(host, port):
    conn = http.client.HTTPConnection(host, port, timeout=2)
    try:
        yield conn
    finally:
        conn.close()


class BrowserSessionsTests(unittest.TestCase):
    def test_claim_replay_expiry_and_capacity(self):
        now = [0]
        manager = BrowserSessions(clock=lambda: now[0])
        tickets = [manager.issue() for _ in range(8)]
        with self.assertRaises(OverflowError):
            manager.issue()
        active = [manager.claim(ticket) for ticket in tickets]
        self.assertIsNone(manager.claim(tickets[0]))
        self.assertTrue(all(manager.accepts(token) for token in active))
        new = manager.claim(manager.issue())
        self.assertTrue(manager.accepts(new))
        self.assertFalse(manager.accepts(active[0]))
        expiring = manager.issue()
        now[0] = 30
        self.assertIsNone(manager.claim(expiring))

    def test_concurrent_claim_is_atomic(self):
        manager = BrowserSessions()
        ticket = manager.issue()
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(manager.claim, [ticket] * 16))
        self.assertEqual(sum(token is not None for token in values), 1)


if __name__ == "__main__":
    unittest.main()
