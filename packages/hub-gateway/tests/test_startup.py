"""Instance lifetime, recovery exclusion and listener admission."""

import http.client
import io
import json
import os
import plistlib
import shlex
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import closing, nullcontext, redirect_stderr
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hyperade_hub_gateway import __main__ as cli
from hyperade_hub_gateway import gateway, paths
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import HEADER_TOKEN, fs
from hyperade_loopback_auth.fs import InstanceBusy
from hyperade_ops_dx import desktop_entry, launcher
from test_hub_gateway import TOKEN, request, running


def movable_lock(path):
    if os.name != "nt":
        return fs.instance_lock(path)
    # NT normally denies the rename itself. Retain its real file ID but
    # let go of the deny-delete handles to exercise the POSIX race here.
    from hyperade_loopback_auth import _windows
    lock = fs._InstanceLock(path)
    with _windows._parent_handles(path, create=False) as (handle, _):
        lock.identity = _windows._inspect(handle, directory=True)
    return lock


def pending_rows(data):
    # Reopening with StateStore would itself cancel the pending MCP approval.
    with closing(sqlite3.connect((data / "state.db").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT * FROM decision_items ORDER BY id").fetchall()


class PosixStartupTests(unittest.TestCase):
    def test_xdg_state_is_absolute_or_home_relative_default(self):
        home = PurePosixPath("/fixture")
        with (patch.object(paths, "os", SimpleNamespace(name="posix", environ={})) as system,
              patch.object(paths, "Path", side_effect=PurePosixPath) as path):
            path.home.return_value = home
            for raw in ("", "  ", "\t", ".", "state", "../state", "~/state", " /state", "/var/state"):
                with self.subTest(raw=raw):
                    system.environ["XDG_STATE_HOME"] = raw
                    base = PurePosixPath(raw) if raw == "/var/state" else home / ".local/state"
                    self.assertEqual(paths.default_data_dir(), base / "hyperade/hub-data")

    def test_wsl_preflight_reports_0700_only_and_never_creates_or_repairs(self):
        state = PurePosixPath("/fixture/.local/state/hyperade")
        system = SimpleNamespace(name="posix", environ={"WSL_DISTRO_NAME": "test"})
        with (patch.object(paths, "os", system), patch.object(paths, "startup_path", side_effect=lambda p, **kw: p),
              patch.object(paths, "default_token_path", return_value=state / "token"),
              patch.object(paths, "private_directory") as check):
            check.side_effect = PermissionError("token parent must be owned by this user and mode 0700")
            with self.assertRaisesRegex(PermissionError, "WSL.*0700.*native Linux"):
                paths.startup_paths(state / "hub-data", None, (), None, shared_token=True)
            check.assert_called_once_with(state)
            system.environ.clear()
            drive = PurePosixPath("/mnt/c/state")
            with self.assertRaisesRegex(PermissionError, "0700.*DrvFs"):
                paths.startup_paths(drive, None, (), None)
            check.assert_called_with(drive)
            check.side_effect = PermissionError("unsafe token path component")
            with self.assertRaisesRegex(PermissionError, "unsafe token path component"):
                paths._check_wsl_state(drive)
            check.side_effect = FileNotFoundError
            paths._check_wsl_state(drive)
            check.reset_mock()
            paths._check_wsl_state(state)
            check.assert_not_called()

    def test_service_templates_render_with_safe_cwd_and_cli_search_paths(self):
        script = Path(__file__).resolve().parent / "sample app" / "hyperade.py"
        with patch.object(sys, "platform", "darwin"):
            _, agent = desktop_entry._entries(script, True)
        plist = plistlib.loads(agent.data)
        self.assertEqual(plist["ProgramArguments"], [sys.executable, "-I", "-S", "-B", str(script), "up"])
        self.assertEqual(plist["WorkingDirectory"], "/private/var/empty")
        self.assertEqual(plist["EnvironmentVariables"]["PATH"],
                         "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertFalse(plist["RunAtLoad"])
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, XDG_DATA_HOME="", XDG_CONFIG_HOME=""):
            _, entry = desktop_entry._entries(script, True)
        unit = ConfigParser(interpolation=None)
        unit.read_string(entry.data.decode())
        service = unit["Service"]
        self.assertNotIn("{{", entry.data.decode())
        self.assertEqual(shlex.split(service["ExecStart"].replace("%%", "%")), plist["ProgramArguments"])
        self.assertEqual(shlex.split(service["Environment"]), ["PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin"])
        self.assertEqual(service["StateDirectoryMode"], "0700")
        self.assertEqual(service["StateDirectory"], "hyperade-service")
        self.assertEqual(service["WorkingDirectory"], "%S/" + service["StateDirectory"])


class InstanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve() / "hub"

    def test_direct_server_rejects_protected_shared_credential_root(self):
        protected = self.data.parent / ("." + "claude")
        with (closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub,
              patch.dict(os.environ, LOCALAPPDATA=str(protected), XDG_STATE_HOME=str(protected)),
              patch("hyperade_hub_gateway.server.create") as create):
            with self.assertRaisesRegex(PermissionError, "Protected startup"):
                GatewayServer(("127.0.0.1", 0), hub, token=None)
            create.assert_not_called()
            self.assertFalse(protected.exists())
            self.assertTrue(hub._instance_lock.closed)

    @unittest.skipUnless(os.name == "nt", "Windows 8.3 startup preflight")
    def test_config_short_alias_checked_before_even_creating_safe_hub_data(self):
        from hyperade_loopback_auth import _windows

        alias = self.data.parent / "AGENT~1"
        alias.mkdir()
        original = _windows._long_child

        def expand(handle, child):
            actual = original(handle, child)
            return actual.with_name("." + "claude") if child == alias else actual

        with (patch.object(_windows, "_long_child", side_effect=expand),
              patch.object(gateway, "ensure_state_dir") as mkdir,
              patch.object(gateway, "instance_lock") as lock,
              self.assertRaisesRegex(PermissionError, "Protected startup")):
            gateway.Gateway(data_dir=self.data, config=alias / "nodes.json")
        mkdir.assert_not_called()
        lock.assert_not_called()

    def seed_approval(self, data):
        with closing(gateway.StateStore(fs.ensure_state_dir(data))) as store, store.transaction() as db:
            item, _ = gateway.inbox.upsert_pending(db, source="mcp", kind="approval", node_id="local",
                                                  adapter_id="mcp", thread_id="thread", request_id="request")
            self.assertEqual(item["status"], "pending")
        rows = pending_rows(data)
        self.assertEqual(len(rows), 1)
        return rows

    def test_live_start_with_unverified_directory_leaves_real_mcp_approval_untouched(self):
        before = self.seed_approval(self.data)
        with (patch.object(fs._InstanceLock, "verify_dir", side_effect=PermissionError("directory changed")),
              patch.object(gateway, "StateStore", wraps=gateway.StateStore) as opened,
              self.assertRaisesRegex(PermissionError, "directory changed")):
            gateway.Gateway(data_dir=self.data)
        opened.assert_not_called()
        self.assertEqual(pending_rows(self.data), before)

    def test_store_path_remains_usable_after_close(self):
        with closing(gateway.Gateway(data_dir=self.data, local_node=UnavailableNode())) as hub:
            identity = hub.store.path.stat()
        self.assertEqual(hub.store.path, self.data / "state.db")
        self.assertTrue(os.path.samestat(identity, hub.store.path.stat()))
        with closing(sqlite3.connect(hub.store.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM decision_items").fetchone())

    def test_swap_after_reservation_cannot_cancel_real_mcp_approval(self):
        other = self.data.with_name("other")
        before = self.seed_approval(other)
        with (patch.object(gateway, "instance_lock", side_effect=movable_lock),
              closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub):
            reserve = hub._instance_lock.file_stat

            def swap(*args, **kwargs):
                info = reserve(*args, **kwargs)
                self.data.rename(self.data.with_name("original"))
                other.rename(self.data)
                return info

            with (patch.object(hub._instance_lock, "file_stat", side_effect=swap),
                  patch.object(gateway, "StateStore", wraps=gateway.StateStore) as opened,
                  self.assertRaisesRegex(PermissionError, "directory changed")):
                hub.toggle_demo(False)
            opened.assert_not_called()
            self.assertIsNone(hub.store)
            self.assertEqual(pending_rows(self.data), before)

    @unittest.skipUnless(os.name == "posix", "rename an open database directory")
    def test_swap_after_real_open_rejected_before_hub_recovery(self):
        other = self.data.with_name("other")
        before = self.seed_approval(other)
        constructor = gateway.StateStore

        def open_then_swap(directory):
            store = constructor(directory)
            self.data.rename(self.data.with_name("original"))
            other.rename(self.data)
            return store

        with (patch.object(gateway, "StateStore", side_effect=open_then_swap),
              self.assertRaisesRegex(PermissionError, "directory changed")):
            gateway.Gateway(data_dir=self.data)
        self.assertEqual(pending_rows(self.data), before)

    def test_reuse_rejects_directory_swap_at_probe_and_at_ticket(self):
        receive = http.client.HTTPConnection.getresponse

        def getresponse(conn):
            response = receive(conn)
            statuses.append(response.status)
            if len(statuses) == swap_after:
                # After peer proof, or after the authenticated startup snapshot.
                data.rename(data.with_name(data.name + "-original"))
                data.mkdir(mode=0o700)
            if response.status == 409:
                errors.append(json.loads(response.read())["error"])
            return response

        for swap_after, option in ((1, "--open"), (2, "--app")):
            data = self.data / str(swap_after)
            statuses, errors = [], []
            with (self.subTest(option=option), patch.object(gateway, "instance_lock", side_effect=movable_lock),
                  closing(gateway.Gateway(data_dir=data, demo=True)) as hub,
                  running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server,
                  patch("hyperade_loopback_auth.current", return_value=TOKEN),
                  patch.object(launcher, "resolve_web_dist", return_value=None),
                  patch.object(launcher, "_browse") as browse, patch.object(server.browser, "issue") as issue,
                  patch.object(gateway, "StateStore") as opened,
                  patch.object(gateway, "Gateway", side_effect=AssertionError("second Hub")) as start,
                  redirect_stderr(io.StringIO()) as error):
                with patch.object(http.client.HTTPConnection, "getresponse", getresponse):
                    status = launcher.main(["--demo", option, "--data-dir", str(data),
                                            "--listen", f"127.0.0.1:{server.server_port}"])
                self.assertEqual(status, 2)
                self.assertIn("Cannot reuse", error.getvalue())
                self.assertEqual(statuses, [200] * swap_after + [409])
                self.assertEqual(errors, ["startup_changed"])
                # A fresh connection without a launcher snapshot cannot bypass the check.
                for method, path in (("GET", "/api/health?startup"), ("POST", "/api/browser/ticket")):
                    code, _, body = request(server.server_port, method, path)
                    self.assertEqual((code, json.loads(body)["error"]), (409, "startup_changed"))
                self.assertEqual(request(server.server_port, "GET", "/api/health")[0], 200)
                start.assert_not_called()
                opened.assert_not_called()
                issue.assert_not_called()
                browse.assert_not_called()

    def test_demo_live_rejects_renamed_data_before_and_during_open(self):
        for stage in ("before", "during"):
            data = self.data / stage
            store = Mock()

            def replace():
                data.rename(data.with_name(stage + "-original"))
                data.mkdir(mode=0o700)

            def construct(_):
                replace()
                return store

            with (self.subTest(stage=stage), patch.object(gateway, "instance_lock", side_effect=movable_lock),
                  closing(gateway.Gateway(data_dir=data, demo=True)) as hub,
                  patch.object(gateway, "StateStore", side_effect=construct) as opened,
                  patch.object(hub.automations, "reconcile_stale_runs") as recover,
                  patch.object(gateway.inbox, "cancel_stale_mcp") as cancel):
                if stage == "before":
                    replace()
                with self.assertRaisesRegex(PermissionError, "data directory changed"):
                    hub.toggle_demo(False)
                self.assertEqual(opened.call_count, int(stage == "during"))
                self.assertEqual(store.close.call_count, int(stage == "during"))
                self.assertIsNone(hub.store)
                self.assertTrue(hub.demo_mode)
                recover.assert_not_called()
                cancel.assert_not_called()
                self.assertFalse((data / "state.db").exists())

    def test_live_start_validates_sqlite_main_not_just_store_path(self):
        other = gateway.StateStore(self.data.parent / "other")
        self.addCleanup(other.close)
        self.data.mkdir(mode=0o700)
        other.path = self.data / "state.db"
        other.path.touch(mode=0o600)
        with (patch.object(gateway, "StateStore", return_value=other),
              patch.object(other, "close", wraps=other.close) as close_store,
              patch.object(gateway.Automations, "reconcile_stale_runs") as recover,
              self.assertRaisesRegex(PermissionError, "database changed")):
            gateway.Gateway(data_dir=self.data)
        close_store.assert_called_once()
        recover.assert_not_called()
        with closing(gateway.Gateway(data_dir=self.data, demo=True)):
            pass

    def test_replaced_new_database_rejected_even_if_both_paths_match(self):
        store = Mock()
        store.path = self.data / "state.db"
        db = Mock()
        db.execute.return_value = [(0, "main", str(store.path))]
        store.transaction.return_value = nullcontext(db)

        def substitute(_):
            store.path.rename(self.data / "original")
            store.path.touch(mode=0o600)
            return store

        with (patch.object(gateway, "StateStore", side_effect=substitute),
              patch.object(gateway.Automations, "reconcile_stale_runs") as recover,
              self.assertRaisesRegex(PermissionError, "database changed")):
            gateway.Gateway(data_dir=self.data)
        store.close.assert_called_once()
        recover.assert_not_called()

    def test_duplicate_gateway_and_hub_cli_never_enter_live_recovery(self):
        with (closing(gateway.Gateway(data_dir=self.data, local_node=UnavailableNode())) as hub,
              running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server,
              patch.object(gateway, "StateStore") as store,
              patch.object(gateway.Automations, "reconcile_stale_runs") as recover,
              patch.object(gateway.inbox, "cancel_stale_mcp") as cancel):
            with self.assertRaises(InstanceBusy):
                gateway.Gateway(data_dir=self.data, demo=True)
            for port in (server.server_port, 18089 if server.server_port != 18089 else 18090):
                args = ["hub", "--data-dir", str(self.data), "--listen", f"127.0.0.1:{port}", "--isolated-token"]
                with (self.subTest(port=port), patch.object(sys, "argv", args),
                      redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as failure):
                    cli.main()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("already using this data directory", error.getvalue())
            store.assert_not_called()
            recover.assert_not_called()
            cancel.assert_not_called()
            self.assertEqual(request(server.server_port, "GET", "/api/health")[0], 200)

    def test_hub_and_demo_reject_protected_locations_before_creating_any_state(self):
        with (patch.object(gateway, "ensure_state_dir") as mkdir, patch.object(cli, "ensure_state_dir") as shared,
              patch.object(gateway, "instance_lock") as lock, patch.object(gateway, "read_registry") as read):
            for demo in (True, False):
                for agent in ("claude", "CODEX"):
                    protected = self.data.parent / ("." + agent)
                    for option, path in (("data_dir", protected / "hub"), ("config", protected / "nodes.json"),
                                         ("config", self.data.parent / "auth.json"), ("web_dist", protected)):
                        settings = {"data_dir": self.data, option: path}
                        with self.subTest(demo=demo, agent=agent, option=option):
                            with self.assertRaisesRegex(PermissionError, "Protected startup location"):
                                gateway.Gateway(**settings, demo=demo)
                            args = ["hub", "--data-dir", str(self.data), "--" + option.replace("_", "-"), str(path)]
                            with (patch.object(sys, "argv", args + (["--demo"] if demo else [])),
                                  redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as failure):
                                cli.main()
                            self.assertEqual(failure.exception.code, 2)
                            self.assertIn("Protected startup location", error.getvalue())
            for operation in (mkdir, shared, lock, read):
                operation.assert_not_called()
            self.assertFalse(self.data.exists())

    def test_corrupt_startup_files_exit_two_without_overwrite(self):
        script = Path(__file__).resolve().parents[3] / "scripts/hyperade.py"
        cases = (("state.db", b"SQLite format 3\0"), ("state.db", b"not a database"),
                 ("nodes.json", b'{"secret":'), ("nodes.json", b'[]'), ("nodes.json", b'\xff'))
        for command in ("hub", "up"):
            for i, (name, raw) in enumerate(cases):
                with self.subTest(command=command, name=name, raw=raw):
                    data = fs.ensure_state_dir(self.data / command / str(i))
                    (data / name).write_bytes(raw)
                    result = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", script, command,
                                             "--isolated-token", "--parent-stdin", "--data-dir", data,
                                             "--listen", "127.0.0.1:0"], stdin=subprocess.DEVNULL,
                                            timeout=10, capture_output=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    if command == "hub" or name == "state.db":
                        self.assertIn(name.encode(), result.stderr)
                    else:
                        self.assertRegex(result.stderr, b"nodes.json|registry|Expecting value|utf-8")
                    self.assertNotIn(b"Traceback", result.stderr)
                    self.assertNotIn(b"secret", result.stderr)
                    self.assertEqual((data / name).read_bytes(), raw)

    def test_excludes_other_process_even_in_demo_and_releases_on_close(self):
        with closing(gateway.Gateway(data_dir=self.data, demo=True)):
            script = Path(__file__).resolve().parents[3] / "scripts/hyperade.py"
            result = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", script, "demo",
                                     "--isolated-token", "--data-dir", self.data, "--listen", "127.0.0.1:0"],
                                    timeout=10, capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(b"already using this data directory", result.stderr)
            self.assertNotIn(b"Traceback", result.stderr)
        with closing(gateway.Gateway(data_dir=self.data, demo=True)):
            pass

    def test_early_and_recovery_failures_release_the_lock(self):
        with (patch.object(gateway, "ThemeStore", side_effect=ValueError("early")),
              self.assertRaisesRegex(ValueError, "early")):
            gateway.Gateway(data_dir=self.data)
        with (patch.object(gateway.Automations, "reconcile_stale_runs", side_effect=ValueError("late")),
              self.assertRaisesRegex(ValueError, "late")):
            gateway.Gateway(data_dir=self.data)
        with closing(gateway.Gateway(data_dir=self.data, local_node=UnavailableNode())) as hub:
            self.assertIsNotNone(hub.store)

    def test_timed_close_keeps_instance_through_live_open_recovery_and_last_store_close(self):
        for stage in ("open", "recover"):
            started, proceed, closing_store, finish = (Event() for _ in range(4))
            store_type = gateway.StateStore

            def block():
                started.set()
                self.assertTrue(proceed.wait(5))

            def construct(data):
                if stage == "open":
                    block()
                return store_type(data)

            original_close = store_type.close

            def close_store(store):
                closing_store.set()
                self.assertTrue(finish.wait(5))
                original_close(store)

            with (self.subTest(stage=stage), closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub,
                  patch.object(gateway, "StateStore", side_effect=construct) as opened,
                  patch.object(store_type, "close", autospec=True, side_effect=close_store) as closed,
                  patch.object(hub.automations, "reconcile_stale_runs", side_effect=block),
                  ThreadPoolExecutor(2) as pool):
                switch = pool.submit(hub.toggle_demo, False)
                try:
                    self.assertTrue(started.wait(3))
                    pool.submit(hub.close, timeout=0.01).result(timeout=2)
                    hub.close()
                    with self.assertRaises(InstanceBusy):
                        gateway.Gateway(data_dir=self.data)
                    proceed.set()
                    self.assertTrue(closing_store.wait(3))
                    with self.assertRaises(InstanceBusy):
                        gateway.Gateway(data_dir=self.data)
                finally:
                    proceed.set()
                    finish.set()
                with self.assertRaises(gateway.AdapterError):
                    switch.result(timeout=3)
                opened.assert_called_once()
                closed.assert_called_once()
            with closing(gateway.Gateway(data_dir=self.data, demo=True)):
                pass

    def test_timed_close_reclaims_late_local_node_before_releasing_instance(self):
        creating, resume, cleaning, finish = (Event() for _ in range(4))
        node = gateway.create_local_node(self.data, adapters={})
        self.addCleanup(node.app.close)

        def create(*args, **kwargs):
            creating.set()
            self.assertTrue(resume.wait(5))
            return node

        def cleanup():
            cleaning.set()
            self.assertTrue(finish.wait(5))
            node.app.close()

        node.close = Mock(side_effect=cleanup)
        with (closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub,
              patch.object(gateway, "create_local_node", side_effect=create),
              patch.object(node.app._drops, "close", wraps=node.app._drops.close) as close_drops,
              ThreadPoolExecutor(2) as pool):
            switch = pool.submit(hub.toggle_demo, False)
            try:
                self.assertTrue(creating.wait(3))
                pool.submit(hub.close, timeout=0.01).result(timeout=2)
                resume.set()
                self.assertTrue(cleaning.wait(2))
                self.assertIsNone(hub.local)
                with self.assertRaises(InstanceBusy):
                    gateway.Gateway(data_dir=self.data, demo=True)
            finally:
                resume.set()
                finish.set()
            with self.assertRaises(gateway.AdapterError) as error:
                switch.result(timeout=2)
            self.assertEqual(error.exception.code, "hub_closing")
            node.close.assert_called_once_with()
            self.assertTrue(node.app._closed.is_set())
            close_drops.assert_called_once()
            self.assertTrue(hub._instance_lock.closed)
        with closing(gateway.Gateway(data_dir=self.data, demo=True)):
            pass

    def test_sse_quota_leaves_health_available_and_releases_on_error_and_disconnect(self):
        with (closing(gateway.Gateway(data_dir=self.data, demo=True)) as hub,
              patch.object(gateway, "HEARTBEAT_INTERVAL", 0.05),
              running(GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)) as server):
            port = server.server_port
            slots = server._sse_slots
            # Reserve all but one of the 40 streams without starting 39 idle threads.
            for _ in range(39):
                self.assertTrue(server._slots.acquire(blocking=False))
                self.assertTrue(slots.acquire(blocking=False))

            def open_stream():
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                    client.request("GET", "/api/events", headers={HEADER_TOKEN: TOKEN})
                    return client.getresponse()  # Connection: close; the response owns the socket.

            self.assertEqual(request(port, "GET", "/api/events?since=99")[0], 409)
            with open_stream() as stream:
                self.assertEqual(stream.status, 200)
                with open_stream() as extra:
                    self.assertEqual(extra.status, 503)
                self.assertEqual(request(port, "GET", "/api/health", auth=False)[0], 200)
            self.assertTrue(slots.acquire(timeout=3))
            slots.release()
            with open_stream() as replacement:
                self.assertEqual(replacement.status, 200)
