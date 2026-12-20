import json
import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Event, Lock, RLock
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from weakref import WeakValueDictionary

from hyperade_adapter_acp import AcpAdapter, probe_acp_command
from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.probe import READY, probe_version, receipt
from hyperade_adapter_agy_acp import AgyAcpAdapter
from hyperade_adapter_claude_code import ClaudeCodeAdapter
from hyperade_adapter_codex import CodexAdapter
from hyperade_adapter_dsh import DshAdapter
from hyperade_adapter_pi_rpc import PiRpcAdapter
from hyperade_loopback_auth.fs import write_private
from hyperade_node_agent import NodeApp
from hyperade_node_agent.agents import _has_probe, read_agent_config
from hyperade_node_agent.discovery import acp_presets
from probe_fixture import cli


def _posix_cli(source, target, links):
    """Fake POSIX discovery for one installed CLI; keep native private config I/O."""
    files = {source: target}  # None means present but not executable.
    if target:
        files[target] = target

    class FixturePath(PurePosixPath):
        def exists(self):
            return str(self) in files

        def is_symlink(self):
            return str(self) in links

        def readlink(self):
            return PurePosixPath(links[str(self)])

    def local(value):
        path = PurePosixPath(value)
        return path.is_absolute() and ".." not in path.parts

    return patch.multiple("hyperade_node_agent.agents", os=SimpleNamespace(name="posix"), Path=FixturePath,
                          local_executable_path=local, plain_executable=lambda path: path if path == target else None,
                          find_cli=lambda aid, *, explicit: files.get(explicit))


class AgentProbeTests(unittest.TestCase):
    def test_legacy_acp_collisions_are_inactive_and_individually_removable(self):
        custom = dict(id="extra", display_name="Extra", command="extra-cli", args=["--extra"])
        conflicts = [dict(custom, id=aid, command="legacy-" + aid, args=["--mode", aid])
                     for aid in ("goose", "auggie", "cline", "copilot")]
        public = [dict(id=r["id"], display_name="Extra", command=r["command"], source="node") for r in conflicts]
        rows = [custom, *conflicts]
        for on_disk in (False, True):
            with self.subTest(on_disk=on_disk), TemporaryDirectory() as tmp, \
                    patch.object(NodeApp, "_discover_adapters"), \
                    patch("hyperade_node_agent.discovery._locate", return_value=(False, "not_in_path")):
                path = Path(tmp) / "agent-config.json"
                if on_disk:
                    write_private(path, json.dumps(dict(adapter_paths={}, custom_acp=rows)).encode())
                options = dict(data_dir=tmp, adapters={}, auto_probe=False, drop_enabled=False)
                with closing(NodeApp(custom_acp=[] if on_disk else rows, **options)) as app:
                    state = app.setup_state()
                    self.assertEqual(state["custom_acp_conflicts"], public)
                    self.assertNotIn("--mode", json.dumps(state))
                    self.assertEqual(app._custom_acp_conflicts, conflicts)
                    self.assertEqual(app._custom_acp, [custom])
                    presets = acp_presets(app._custom_acp)
                    self.assertEqual(presets["extra"], custom)
                    for row in conflicts:
                        self.assertEqual(presets[row["id"]]["command"], row["id"])
                        with self.assertRaises(ValueError):
                            app.update_custom_acp(dict(action="add", **row))
                    self.assertEqual(path.exists(), on_disk)
                    app.set_adapter_path("codex", None)
                    self.assertEqual(json.loads(path.read_bytes())["custom_acp"], [custom])
                    self.assertEqual(json.loads(path.read_bytes())["custom_acp_conflicts"], conflicts)
                    with self.assertRaises(ValueError):
                        app._save_agents({}, rows)
                    remaining = app.update_custom_acp(dict(action="remove", id="goose"))
                    self.assertEqual(remaining["custom_acp_conflicts"], public[1:])
                with closing(NodeApp(**options)) as app:
                    self.assertEqual(app.setup_state()["custom_acp_conflicts"], public[1:])
                    self.assertEqual(app._custom_acp_conflicts, conflicts[1:])
                    for row in conflicts[1:]:
                        app.update_custom_acp(dict(action="remove", id=row["id"]))
                    self.assertEqual(app.setup_state()["custom_acp_conflicts"], [])
                    self.assertEqual(json.loads(path.read_bytes()), dict(adapter_paths={}, custom_acp=[custom]))

    def management_fixture(self, adapters=()):
        app = NodeApp.__new__(NodeApp)
        app._lock, app._discovery_lock, app._workspace_lock, app._closed = Lock(), RLock(), Lock(), Event()
        app._probe_locks, app._probe_thread = WeakValueDictionary(), None
        app._adapters = {adapter.id: adapter for adapter in adapters}
        app._health = {aid: {"online": True} for aid in app._adapters}
        app._adapter_paths, app._custom_acp, app._managed_custom, app._retired = {}, [], {}, set()
        app._skip_agy_permissions = False
        app._discover_adapters = app._agents_changed = Mock()
        app.events, app.extensions, app._drops = Mock(), None, None
        self.addCleanup(app.close)
        return app

    def test_probe_support_does_not_synthesize_mock_children(self):
        adapter = Mock(id="codex")
        self.assertFalse(_has_probe(adapter))
        _ = adapter.probe  # Access elsewhere must not turn a dynamic child into a declared method.
        self.assertFalse(_has_probe(adapter))
        adapter.probe = Mock()
        self.assertTrue(_has_probe(adapter))
        self.assertTrue(_has_probe(CodexAdapter.__new__(CodexAdapter)))

    def test_probe_reason_reaches_setup_and_clears_on_recovery(self):
        adapter = Mock(id="dsh", exe="fixture", health=Mock(return_value={"online": True}))
        adapter.probe = lambda timeout: probe_version("dsh", ["fixture"], timeout)
        app = self.management_fixture([adapter])
        with patch("hyperade_adapter_base.probe.run_check", side_effect=[
                subprocess.TimeoutExpired("private-command", 1), (2, "private-output"), (0, "ok")]), \
                patch("hyperade_node_agent.discovery.find_cli", return_value=None):
            for expected in ("timeout", "nonzero_exit", None):
                app.probe_adapter("dsh")
                row = next(r for r in app.setup_state()["diagnostics"] if r["id"] == "dsh")
                self.assertEqual(row.get("reason_code"), expected)
                self.assertEqual(bool(row.get("reason_text")), bool(expected))
                self.assertEqual(row["status"], "error" if expected else "ready")
                self.assertTrue(row["executable_found"])
                self.assertNotIn("private-", str(row))

    def test_mock_keeps_legacy_health_snapshot_on_attach_and_rescan(self):
        metadata = {"id": "codex", "display_name": "Fixture", "online": True, "capabilities": {"steer": True}}
        adapter = Mock(id="codex", display_name="Fixture", capabilities=metadata["capabilities"])
        adapter.health.return_value = {"online": True}
        app = NodeApp.__new__(NodeApp)
        app._lock, app._discovery_lock, app._workspace_lock, app._closed = Lock(), RLock(), Lock(), Event()
        app._probe_locks, app._probe_generation, app._probe_thread = WeakValueDictionary(), 0, None
        app._adapters, app._health, app._retired, app._workspaces = {}, {}, set(), {}
        app._custom_acp, app._skip_agy_permissions = [], False
        app._relay = app._discover_adapters = app._agents_changed = Mock()
        app._drops, app.extensions, app.events = None, None, Mock()
        try:
            app._attach("codex", adapter)
            self.assertEqual(app.adapter_metadata("codex"), metadata)
            app.rescan_adapters()
            self.assertEqual(app.adapter_metadata("codex"), metadata)
            self.assertEqual(app.probe_adapter("codex")["probe_status"], "error")
            self.assertEqual(app.adapter_metadata("codex"), metadata)
            self.assertNotIn("probe", adapter._mock_children)
        finally:
            app.close()

    def test_real_zero_prompt_probes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            factories = {
                "codex": lambda p: CodexAdapter(exe=p, codex_home=root),
                "acp": lambda p: AcpAdapter(adapter_id="fixture", display_name="Fixture",
                                             cli_name="fixture", exe=p, history_store=Mock()),
                "agy": lambda p: AgyAcpAdapter(exe=p, app_data_dir=root, brain_dir=root / "brain"),
                "claude": lambda p: ClaudeCodeAdapter(cli_path=p, projects_dir=root),
                "pi": lambda p: PiRpcAdapter(cli_path=p, data_dir=root / "pi"),
                "dsh": lambda p: DshAdapter(cli_path=p, data_dir=root / "dsh"),
            }
            for aid, make in factories.items():
                scenarios = {"ready": "ready", "broken": "error", "missing": "not_installed"}
                if aid not in ("pi", "dsh"):
                    scenarios["login"] = "needs_login"
                if aid in ("codex", "claude"):
                    scenarios["legacy"] = "ready"
                if aid == "pi":
                    scenarios["version-only"] = "error"
                for mode, expected in scenarios.items():
                    with self.subTest(adapter=aid, mode=mode):
                        path, trace = (root / "missing.exe", None) if mode == "missing" else cli(root, aid + "-" + mode, mode)
                        adapter = make(path)
                        try:
                            result = adapter.probe(timeout=4.0)
                            self.assertEqual(result["probe_status"], expected, result)
                            self.assertIs(result["online"], expected == "ready")
                            if mode == "broken" and aid in ("dsh", "claude"):
                                self.assertEqual(result["reason_code"], "nonzero_exit")
                            self.assertNotIn("fixture-sensitive-output", result["message"])
                            self.assertEqual(adapter.id, result["adapter_id"])
                            if trace:
                                received = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
                                self.assertFalse(any("prompt" in str(row) or row == "-p" for row in received), received)
                                if mode in ("ready", "legacy") and aid in ("codex", "acp", "agy"):
                                    self.assertIn("initialize", received)
                                if aid == "claude" and mode == "legacy":
                                    self.assertIn(["--version"], received)
                                if aid == "pi" and mode == "ready":
                                    self.assertEqual(received, [["--mode", "rpc"], "get_state"])
                                if expected == "ready" and (aid == "dsh" or aid == "claude" and mode == "legacy"):
                                    self.assertEqual(result["message"], "程序可启动（未提供登录态检测，将在首次使用时确认）")
                        finally:
                            adapter.close()

    def test_custom_probe_rejects_non_protocol_and_times_out(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for mode in ("slow", "broken"):
                path, _ = cli(root, mode, mode)
                result = probe_acp_command(path, [], timeout=0.5)
                self.assertEqual(result["probe_status"], "error")
                if mode == "slow":
                    self.assertEqual(result["reason_code"], "timeout")
                self.assertLess(result["latency_ms"], 4000)
                self.assertNotIn("fixture-sensitive-output", result["message"])

    def test_custom_handshake_cancels_promptly_and_does_not_save_on_shutdown(self):
        with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as pool:
            root = Path(tmp).resolve()
            for managed in (False, True):
                with self.subTest(managed=managed):
                    path, trace = cli(root, f"cancel-{managed}", "slow")
                    app = self.management_fixture()
                    app._save_agents = Mock()
                    cancel = app._closed if managed else Event()
                    if managed:
                        payload = dict(action="add", id="fixture", display_name="Fixture", command=str(path), args=[])
                        task = pool.submit(app.update_custom_acp, payload)
                    else:
                        task = pool.submit(probe_acp_command, path, [], 8, cancel=cancel)
                    try:
                        bound = monotonic() + 3
                        while not trace.exists() and monotonic() < bound:
                            sleep(.02)
                        self.assertTrue(trace.exists())
                        started = monotonic()
                    finally:
                        cancel.set()
                    if managed:
                        with self.assertRaises(AdapterError) as error:
                            task.result(timeout=1.5)
                        self.assertEqual(error.exception.code, "closing")
                        app._save_agents.assert_not_called()
                    else:
                        self.assertEqual(task.result(timeout=1.5)["probe_status"], "error")
                    self.assertLess(monotonic() - started, 1.5)

    def test_adapter_path_disk_failure_never_changes_live_executable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            old, _ = cli(root, "original", "ready")
            candidate, _ = cli(root, "candidate", "ready")
            adapter = DshAdapter(cli_path=old, data_dir=root)
            app = self.management_fixture([adapter])
            app._adapter_paths = {adapter.id: str(old)}
            app._agent_config = root / "agent-config.json"

            def deny_write(*_):
                self.assertEqual(adapter.argv[0], str(old))
                raise OSError("fixture")

            with patch("hyperade_node_agent.agents.write_private", side_effect=deny_write) as write:
                with self.assertRaises(AdapterError) as error:
                    app.set_adapter_path(adapter.id, str(candidate))
            self.assertEqual(error.exception.code, "agent_config_write_failed")
            write.assert_called_once()
            self.assertEqual(adapter.argv, [str(old)])
            self.assertEqual(app._adapter_paths, {adapter.id: str(old)})
            self.assertFalse(app._agent_config.exists())

            adapter.active["busy"] = {}
            with patch.object(app, "_save_agents") as save, self.assertRaises(AdapterError) as error:
                app.set_adapter_path(adapter.id, str(candidate))
            self.assertEqual(error.exception.code, "adapter_busy")
            save.assert_not_called()
            adapter.active.clear()
            app.close()
            with patch.object(app, "_save_agents") as save, self.assertRaises(AdapterError) as error:
                app.set_adapter_path(adapter.id, str(candidate))
            self.assertEqual(error.exception.code, "closing")
            save.assert_not_called()

    def test_legacy_setter_busy_rolls_back_saved_path(self):
        with TemporaryDirectory() as tmp:
            candidate, _ = cli(Path(tmp).resolve(), "candidate", "ready")
            adapter = Mock(id="dsh", set_executable=Mock(return_value=False))
            app = self.management_fixture([adapter])
            app._save_agents = Mock()
            with self.assertRaises(AdapterError) as error:
                app.set_adapter_path("dsh", str(candidate))
            self.assertEqual(error.exception.code, "adapter_busy")
            self.assertEqual([call.args for call in app._save_agents.call_args_list],
                             [({"dsh": str(candidate)}, []), ({}, [])])

    def test_posix_cli_install_paths_round_trip_through_setup_and_reload(self):
        brew, npm = "/opt/homebrew/bin/codex", "/usr/local/bin/claude"
        js = "/usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js"
        local = "/home/alice/.claude/local/claude"
        nvm = "/home/alice/.config/nvm/versions/node/v22/bin/codex"
        codex = "/home/alice/.codex/bin/codex"
        links = {brew: "../Cellar/codex/1/bin/codex", npm: "../lib/node_modules/@anthropic-ai/claude-code/cli.js",
                 "/tmp": "/private/tmp"}
        cases = (("codex", brew, "/opt/homebrew/Cellar/codex/1/bin/codex"),
                 ("claude-code", npm, js), ("claude-code", js, js), ("claude-code", local, local),
                 ("codex", nvm, nvm), ("codex", codex, codex), ("codex", "/tmp/bin/codex", "/private/tmp/bin/codex"))
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "agent-config.json"
            for aid, value, target in cases:
                with self.subTest(path=value), _posix_cli(value, target, links):
                    app = self.management_fixture()
                    app._agent_config = config
                    app.set_adapter_path(aid, value)
                    self.assertEqual(json.loads(config.read_bytes())["adapter_paths"], {aid: target})
                    self.assertEqual(read_agent_config(config)[0], {aid: target})
                    if value != target:
                        # Hand-written preferences still contain the alias, not the pinned path.
                        raw = json.dumps(dict(adapter_paths={aid: value}, custom_acp=[])).encode()
                        write_private(config, raw)
                        self.assertEqual(read_agent_config(config)[0], {aid: target})
                        self.assertEqual(config.read_bytes(), raw)

    def test_posix_cli_setup_and_reload_reject_credential_paths_and_nonexecutables(self):
        alias, good = "/opt/bin/codex", "/opt/bin/good"
        cases = [(alias, None, {}), (alias, None, {alias: "inactive"}),
                 ("/opt/bin/../bin/good", good, {}), (alias, "/opt/bin/../bin/good", {alias: "good"})]
        for vault in (".ssh", ".gnupg", ".aws"):
            hidden = f"/opt/bin/{vault}/codex"
            cases.extend([(hidden, hidden, {}), (alias, hidden, {alias: "next"}),
                          (alias, good, {alias: f"{vault}/../good"}),
                          (alias, "/opt/tools/codex", {"/opt/bin": f"{vault}/../tools"})])
        app = self.management_fixture()
        with TemporaryDirectory() as tmp:
            app._agent_config = Path(tmp) / "agent-config.json"
            for value, target, links in cases:
                with self.subTest(path=value, target=target, links=links), _posix_cli(value, target, links):
                    raw = json.dumps(dict(adapter_paths={"codex": value}, custom_acp=[])).encode()
                    write_private(app._agent_config, raw)
                    with self.assertRaises(AdapterError) as rejected:
                        app.set_adapter_path("codex", value)
                    self.assertEqual(rejected.exception.code, "unsafe_executable")
                    with self.assertRaisesRegex(ValueError, "Invalid adapter paths"):
                        read_agent_config(app._agent_config)
                    self.assertEqual(app._agent_config.read_bytes(), raw)
        self.assertEqual(app._adapter_paths, {})
        app._discover_adapters.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX CLI symlinks")
    def test_manual_symlink_is_pinned_on_load_without_rewriting_preferences(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target, _ = cli(root, "approved", "ready")
            alias = root / "bin" / "dsh"
            alias.parent.mkdir()
            alias.symlink_to(Path("..") / target.name)
            config = root / "agent-config.json"
            raw = json.dumps(dict(adapter_paths={"dsh": str(alias), "codex": str(root / "missing")},
                                  custom_acp=[])).encode()
            write_private(config, raw)
            paths, custom, conflicts = read_agent_config(config)
            self.assertEqual(paths, {"dsh": str(target), "codex": str(root / "missing")})
            self.assertFalse(custom or conflicts)
            self.assertEqual(config.read_bytes(), raw)
            alias.unlink()
            alias.symlink_to("missing")
            with closing(DshAdapter(cli_path=paths["dsh"], data_dir=root)) as adapter:
                self.assertEqual(adapter.probe()["probe_status"], READY)
            self.assertEqual(config.read_bytes(), raw)

    @unittest.skipUnless(os.name == "posix", "POSIX CLI symlinks")
    def test_manual_symlinks_reject_unsafe_missing_and_non_executable_targets(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            protected = root / ".ssh"
            protected.mkdir()
            target = protected / "fixture"
            target.touch(mode=0o700)
            inactive = root / "inactive"
            inactive.touch(mode=0o600)
            good, _ = cli(root, "approved", "ready")
            alias, config = root / "dsh", root / "agent-config.json"
            for dest in (target, inactive, root / "missing", root, alias, protected / ".." / good.name):
                with self.subTest(target=dest.name):
                    alias.symlink_to(dest)
                    write_private(config, json.dumps(dict(adapter_paths={"dsh": str(alias)}, custom_acp=[])).encode())
                    with self.assertRaises(ValueError):
                        read_agent_config(config)
                    alias.unlink()
            alias.symlink_to(good)
            broken = root / "broken"
            broken.symlink_to("missing", target_is_directory=True)
            for value in ("dsh", str(root / "child" / ".." / "dsh"), str(protected / ".." / "dsh"),
                          str(broken / "dsh")):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    write_private(config, json.dumps(dict(adapter_paths={"dsh": value}, custom_acp=[])).encode())
                    read_agent_config(config)

    @unittest.skipUnless(os.name == "posix", "POSIX CLI symlinks")
    def test_save_symlink_persists_and_probes_regular_target(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target, _ = cli(root, "approved", "ready")
            link = root / "dsh"
            link.symlink_to(target.name)
            adapter = DshAdapter(cli_path=root / "missing", data_dir=root)
            app = self.management_fixture([adapter])
            app._agent_config = root / "agent-config.json"
            self.assertEqual(app.set_adapter_path(adapter.id, str(link))["probe_status"], READY)
            self.assertEqual(json.loads(app._agent_config.read_bytes())["adapter_paths"], {adapter.id: str(target)})
            link.unlink()
            self.assertEqual(read_agent_config(app._agent_config)[0], {adapter.id: str(target)})
            self.assertEqual(app.probe_adapter(adapter.id)["probe_status"], READY)

    def test_saved_path_rejects_symlink_swap_before_probe_and_spawn(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original, _ = cli(root, "approved", "ready")
            replacement, _ = cli(root, "replacement", "ready")
            spawn = Mock(side_effect=AssertionError("unsafe executable must never be spawned"))
            adapter = AcpAdapter(adapter_id="opencode", display_name="Fixture", cli_name="fixture",
                                 exe=original, history_store=Mock(), spawn=spawn)
            app = self.management_fixture([adapter])
            app._adapter_paths = {adapter.id: str(original)}
            app._agent_config = root / "agent-config.json"
            # This test targets revalidation at launch, not native storage ACLs.
            with patch("hyperade_node_agent.agents.write_private", side_effect=Path.write_bytes):
                app._save_agents(app._adapter_paths, [])
            self.assertEqual(json.loads(app._agent_config.read_bytes())["adapter_paths"][adapter.id], str(original))
            try:
                # Attempt a real link first; emulate lstat's reparse marker
                # on Windows installations without symlink privileges.
                link = root / ("swap" + original.suffix)
                link.symlink_to(replacement)
            except OSError:
                lstat = Path.lstat
                guard = patch.object(type(original), "lstat", lambda path: SimpleNamespace(
                    st_mode=stat.S_IFREG, st_file_attributes=0x400) if path == original else lstat(path))
            else:
                link.replace(original)
                guard = patch.object(app, "_agents_changed")
            with guard:
                self.assertNotEqual(app.probe_adapter(adapter.id)["probe_status"], READY)
                with self.assertRaises(AdapterError):
                    adapter.client.connect()
                self.assertEqual(probe_acp_command(original, [])["probe_status"], "not_installed")
            spawn.assert_not_called()

    def test_background_probe_only_serializes_the_same_agent(self):
        entered, release, changing = Event(), Event(), Event()

        def slow_probe(timeout):
            started = monotonic()
            entered.set()
            if not release.wait(6):
                raise TimeoutError("fixture was not released")
            return receipt("agy-acp", started, READY, "fixture ready")

        slow = Mock(health=Mock(return_value={"online": True}), probe=Mock(side_effect=slow_probe))
        fast = Mock(health=Mock(return_value={"online": True}),
                    probe=Mock(side_effect=lambda timeout: receipt("opencode", monotonic(), READY, "fixture ready")))
        app = NodeApp.__new__(NodeApp)
        app.node_id = "fixture"
        app._lock, app._discovery_lock, app._workspace_lock, app._closed = Lock(), RLock(), Lock(), Event()
        app._probe_locks, app._probe_generation, app._probe_thread = WeakValueDictionary(), 0, None
        app._adapters = {"agy-acp": slow, "opencode": fast}
        app._health = {aid: {"online": True} for aid in app._adapters}
        app._retired, app._adapter_paths, app._custom_acp, app._skip_agy_permissions = set(), {}, [], False
        app._save_agents = app._discover_adapters = Mock()
        app.events, app.extensions, app._drops = Mock(), None, None
        try:
            with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=3) as pool:
                exe = Path(tmp).resolve() / "fixture.exe"
                exe.touch()
                exe.chmod(0o700)

                def change_path():
                    changing.set()
                    return app.set_adapter_path("agy-acp", str(exe))

                app._schedule_probes()
                try:
                    self.assertTrue(entered.wait(2))
                    waiting = pool.submit(change_path)
                    self.assertTrue(changing.wait(2))
                    other = pool.submit(app.probe_adapter, "opencode")
                    self.assertEqual(other.result(timeout=2)["probe_status"], READY)
                    with self.assertRaises(TimeoutError):
                        waiting.result(timeout=0.1)
                    self.assertEqual(app.probe_adapter("agy-acp", timeout=0.1)["probe_status"], "error")
                    slow.probe.assert_called_once_with(timeout=8.0)
                    slow.set_executable.assert_not_called()
                finally:
                    release.set()
                self.assertEqual(waiting.result(timeout=2)["probe_status"], READY)
                slow.set_executable.assert_called_once_with(str(exe))
        finally:
            app.close()

    def test_close_joins_worker_with_real_pending_handshake(self):
        with TemporaryDirectory() as tmp:
            exe, trace = cli(Path(tmp).resolve(), "waiting", "slow")
            adapter = AcpAdapter(adapter_id="fixture", display_name="Fixture", cli_name="fixture",
                                 exe=exe, history_store=Mock())
            adapter.probe = Mock(wraps=adapter.probe)
            app = NodeApp.__new__(NodeApp)
            app._lock, app._discovery_lock, app._workspace_lock, app._closed = Lock(), RLock(), Lock(), Event()
            app._probe_locks, app._probe_generation, app._probe_thread = WeakValueDictionary(), 0, None
            app._adapters, app._health, app._retired = {adapter.id: adapter}, {adapter.id: {"online": True}}, set()
            app.events, app.extensions, app._drops = Mock(), None, None
            try:
                app._schedule_probes()
                worker = app._probe_thread
                deadline = monotonic() + 2
                while not trace.exists() and monotonic() < deadline:
                    sleep(0.02)
                self.assertTrue(trace.exists())
                started = monotonic()
                app.close()
                self.assertFalse(worker.is_alive())
                self.assertLess(monotonic() - started, 5)
                self.assertFalse(app.events.publish.called)
                adapter.probe.assert_called_once_with(timeout=8.0)
            finally:
                app.close()
