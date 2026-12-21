"""Loopback owner setup and the lifetime of optional private listeners."""

import errno
import os
from contextlib import contextmanager, suppress
from hashlib import sha256
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from threading import Event, RLock

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.discovery import running_wsl_distros
from hyperade_mesh_auth import parse_public_key
from hyperade_ops_dx.firewall import probe_firewall
from hyperade_protocol._extension_runtime import resolve_ext_dirs
from hyperade_protocol.acp import acp_conflict_views
from hyperade_protocol.listeners import start_listener, stop_listener, tailnet_ipv4
from hyperade_qr import public_https_qr

from .access import AccessVerifier
from .cloudflare_tunnel import CloudflareTunnel, validate_token
from .extensions import reload_registries, trusted_ext_path
from .local import EmbeddedNode
from .setup import CLOUDFLARE_DEFAULTS, SetupStore, ext_path, merge_dirs, validate_cloudflare, validate_setup


def _host_bind_failure(exc, port):
    # Classify the actual bind, not a second probe. Winsock may report access
    # denied for an exclusive or reserved port; that does not identify its owner.
    number = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    if number in (errno.EADDRINUSE, 10048):
        return AdapterError(503, "host_port_in_use",
                            f"本机被控端口 {port} 已被占用。请检查是否同时运行了独立节点或另一份桌面端，确认空闲后再重试。")
    if number in (errno.EADDRNOTAVAIL, 10049):
        return AdapterError(503, "host_address_unavailable",
                            "本机无法绑定当前 Tailscale 地址。请确认本机已连接 Tailscale，再刷新监听状态。")
    if number in (errno.EACCES, errno.EPERM, 10013):
        return AdapterError(503, "host_port_restricted",
                            f"系统拒绝监听本机端口 {port}。请检查端口是否被独占或保留。")
    return AdapterError(503, "host_node_bind_failed",
                        f"无法启动本机被控监听（端口 {port}）。请检查本机 Tailscale 和监听服务后重试。")


def _host_diagnostic(exc, port):
    return {"error": exc.message, "error_code": exc.code, "error_port": port}


class SetupOnboarding:
    def _init_setup(self):
        self._setup_lock = RLock()
        self._agent_setup_cancel = Event()
        self.setup_store = SetupStore(self.data)
        self._setup = validate_setup({})
        self._setup_loaded = False
        self._setup_error = self._host_error = self._mobile_error = None
        self._primary = self._host_server = self._mobile_server = None
        self._cloudflare_server = self._cloudflare_error = None
        self._cloudflare = CloudflareTunnel(self.data)
        self._host_revision = 0

    def _load_setup(self):
        if not self._setup_loaded:
            try:
                self._setup = self.setup_store.load()
            except (OSError, ValueError):
                self._setup_error = "无法读取本机配置：请检查 setup.json 的格式和文件权限。"
            self._setup_loaded = True

    def _is_closing(self):
        return getattr(self, "_closing", False) or self.closed.is_set()

    def _live_setup(self, *, write=False):
        if self._is_closing():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        if self.demo_mode:
            raise AdapterError(409, "setup_disabled_in_demo", "示范模式不修改本机配置。")
        if write and self._setup_error:
            raise AdapterError(409, "setup_invalid", self._setup_error)

    def _save_setup(self, *, remove_acp=None, **changes):
        # Incremental settings edits must not discard unresolved presets.
        keep = [row for row in self.setup_store.custom_acp_conflicts if row != remove_acp]
        try:
            self._setup = self.setup_store.save(dict(self._setup, **changes), keep_conflicts=keep)
        except ValueError:
            raise AdapterError(400, "invalid_setup", "配置格式不正确、存在重复 ID 或已超过大小限制。") from None
        except OSError:
            raise AdapterError(503, "setup_write_failed", "无法保存配置，请检查数据目录权限。") from None

    def _reload_extensions(self):
        with self._setup_lock:
            self._reload_extensions_locked()

    def _reload_extensions_locked(self):
        reload_registries(self, self.local.app if isinstance(self.local, EmbeddedNode) else None)

    @contextmanager
    def _extension_access(self, *, write=False):
        with self._setup_lock:
            self._live_setup(write=write)
            yield self.extensions.policy

    def reload_extensions(self):
        with self._extension_access():
            self._reload_extensions_locked()
            return self._extension_state()

    def extension_config(self, ext_id, values=None):
        with self._extension_access(write=values is not None) as policy:
            return policy.config(ext_id, values)

    def toggle_extension(self, ext_id, body):
        with self._extension_access(write=True) as policy:
            policy.toggle(ext_id, body, self._reload_extensions_locked)
            return self._extension_state()

    def delete_extension(self, ext_id):
        with self._extension_access(write=True) as policy:
            policy.delete(ext_id, self._reload_extensions_locked)
            return self._extension_state()

    def _reject_external_extension(self, ext_id, policy):
        from hyperade_ops_dx.ext_cli import ExtCliError, _has_external_extension, _is_under_dir

        managed = self.data / "extensions"
        if ext_id in policy.catalog and not _is_under_dir(policy.catalog[ext_id][0], managed):
            raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed externally")
        app = self.local.app if isinstance(self.local, EmbeddedNode) else None
        node_registry = app.extensions if app is not None else None
        if node_registry is not None:
            ctx = getattr(node_registry, "_contexts", {}).get(ext_id)
            if ctx is not None and not _is_under_dir(ctx.ext_dir, managed):
                raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed externally")
            if (ext_id not in policy.catalog
                    and any(row.get("id") == ext_id and row.get("status") != "error" for row in node_registry.listing())):
                raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed externally")
        cli = merge_dirs(resolve_ext_dirs(self._ext_dirs))
        if _has_external_extension(ext_id, self.data, external_dirs=(*cli, *self._setup["ext_dirs"])):
            raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed externally")

    def install_extension(self, ext_id, *, release_tag=None, expected_version=None, expected_sha256=None, trust=False, accept_warnings=False):
        from hyperade_ops_dx.ext_cli import _check_ext_id, install_extension

        ext_id = _check_ext_id(ext_id)
        state = {"ext_dirs": ()}
        with self._extension_access(write=True) as policy:
            self._reject_external_extension(ext_id, policy)
            state["ext_dirs"] = merge_dirs(resolve_ext_dirs(self._ext_dirs), self._setup["ext_dirs"])
            data = self.data

        @contextmanager
        def commit_scope():
            with self._extension_access(write=True) as policy:
                self._reject_external_extension(ext_id, policy)
                state["ext_dirs"] = merge_dirs(resolve_ext_dirs(self._ext_dirs), self._setup["ext_dirs"])
                try:
                    yield
                except BaseException:
                    if state.get("started"):
                        with suppress(Exception):
                            self._reload_extensions_locked()
                    raise

        def commit():
            state["started"] = True
            self._reload_extensions_locked()
            state["extensions"] = self._extension_state()

        result = install_extension(
            ext_id, data_dir=data, release_tag=release_tag, expected_version=expected_version,
            expected_sha256=expected_sha256, trust=trust, accept_warnings=accept_warnings,
            notify_hub=False, commit_lock=commit_scope, on_commit=commit, external_dirs=lambda: state["ext_dirs"],
        )
        return dict(result, reloaded=True, extensions=state["extensions"])

    def scaffold_extension(self, ext_id, template):
        from hyperade_ops_dx.ext_cli import (
            ExtCliError, _check_ext_id, _ensure_child_dir, _safe_remove_dir, _save_untrusted, init_extension,
        )

        ext_id = _check_ext_id(ext_id)
        with self._extension_access(write=True) as policy:
            store = policy.store
            with store.lock():
                self._reject_external_extension(ext_id, policy)
                target = _ensure_child_dir(self.data, "extensions") / ext_id
                if os.path.lexists(target):
                    raise ExtCliError(409, "already_installed", f"Extension '{ext_id}' is already installed")
                result = init_extension(ext_id, template, target)
                try:
                    _save_untrusted(store, ext_id)
                except (OSError, ValueError):
                    _safe_remove_dir(Path(result["path"]))
                    raise ExtCliError(500, "state_write_failed", "Failed to save extension state") from None
                except BaseException:
                    _safe_remove_dir(Path(result["path"]))
                    raise
            self._reload_extensions_locked()
            return dict(result, extensions=self._extension_state())

    def _extension_state(self):
        app = self.local.app if isinstance(self.local, EmbeddedNode) else None
        node_registry = app.extensions if app else None
        return {"hub": self.extensions.listing(), "node": node_registry.listing() if node_registry else []}

    def setup_state(self):
        with self._setup_lock:
            self._live_setup()
        running = running_wsl_distros()
        return dict(self._setup_snapshot(), wsl_running=running)

    def _setup_snapshot(self):
        with self._setup_lock:
            self._live_setup()
            app = self.local.app if isinstance(self.local, EmbeddedNode) else None
            agents = app.setup_state() if app else {
                "diagnostics": [], "custom_acp": [], "adapter_paths": {},
                "custom_acp_conflicts": acp_conflict_views((), self.setup_store.custom_acp_conflicts)}
            return {**agents,
                    "ext_dirs": list(self._setup["ext_dirs"]),
                    "fixed_ext_dirs": [path for path in merge_dirs(resolve_ext_dirs(self._ext_dirs))
                                       if Path(path).is_absolute()],
                    "extensions": self._extension_state(),
                    "host_node": deepcopy(self._setup["host_node"]),
                    "mobile_tailscale": deepcopy(self._setup["mobile_tailscale"]),
                    **({"error": self._setup_error} if self._setup_error else {})}

    def setup_firewall(self, epoch):
        def check_mode():
            if self.demo_mode or self.mode_epoch() != epoch:
                raise AdapterError(403, "local_setup_only", "Firewall checks require live mode")
            self._live_setup()

        with self._setup_lock:
            check_mode()
            ports = self.port, self._setup["host_node"]["port"]
        result = probe_firewall(ports)
        with self._setup_lock:
            check_mode()
            return result

    def _rescan(self):
        if not isinstance(self.local, EmbeddedNode):
            raise AdapterError(503, "node_agent_unavailable", "本机节点组件不可用。")
        return self.local.app.rescan_adapters()

    def setup_rescan(self):
        with self._setup_lock:
            self._live_setup()
            if not isinstance(self.local, EmbeddedNode):
                raise AdapterError(503, "node_agent_unavailable", "本机节点组件不可用。")
            app = self.local.app
        diagnostics = app.rescan_adapters()
        with self._setup_lock:
            self._live_setup()
            return {"diagnostics": diagnostics, "mesh": self.state()}

    def _resolve_acp_conflict(self, aid, source):
        """Both owner routes resolve the same private record, never two different presets by ID."""
        app = self.local.app
        with self._setup_lock, app._discovery_lock:
            self._live_setup(write=True)
            app._require_agent_setup()
            original = app._custom_acp_conflicts
            node = next((row for row in original if row["id"] == aid), None)
            setup = next((row for row in self.setup_store.custom_acp_conflicts if row["id"] == aid), None)
            if node and setup and node != setup and source not in ("node", "setup"):
                raise AdapterError(409, "ambiguous_acp_conflict", "同一 ID 有不同的配置，请指定来源 node 或 setup")
            if source is None or (source == "both" and node == setup):
                target = node or setup
            elif source in ("node", "setup"):
                target = node if source == "node" else setup
            else:
                raise ValueError("Invalid ACP conflict source")
            if not target:
                raise AdapterError(409, "acp_conflict_changed", "配置冲突已变更，请刷新后重试")
            if node == target:
                app._save_agents(app._adapter_paths, app._custom_acp, conflicts=[r for r in original if r != target])
            if setup == target:
                try:
                    self._save_setup(remove_acp=target)
                except AdapterError:
                    if node == target:
                        app._save_agents(app._adapter_paths, app._custom_acp, conflicts=original)
                    raise

    @contextmanager
    def _local_acp_edit(self):
        with self._setup_lock:
            self._live_setup(write=True)
            yield self._save_local_acp

    def _save_local_acp(self, aid, rows):
        """Apply only the requested preset under both setup and discovery locks."""
        app = self.local.app
        original, setup = app._custom_acp, self._setup["custom_acp"]
        existing = next((r for r in setup if r["id"] == aid), None)
        current = next((r for r in original if r["id"] == aid), None)
        target = next((r for r in rows if r["id"] == aid), None)
        if existing and any(r and r != existing for r in (current, target)):
            raise AdapterError(409, "acp_preset_conflict", "本机与节点的同名 ACP 配置不同，请换一个 ID")
        app._save_agents(app._adapter_paths, rows)
        if existing != target:
            updated = [r for r in setup if r["id"] != aid]
            if target:
                updated.append(target)
            try:
                self._save_setup(custom_acp=updated)
            except AdapterError:
                app._save_agents(app._adapter_paths, original)
                raise

    def setup_custom_acp(self, payload):
        with self.agent_setup_scope(write=True) as cancel:
            if not isinstance(self.local, EmbeddedNode):
                raise AdapterError(503, "node_agent_unavailable", "本机节点组件不可用。")
            app = self.local.app
            app.update_custom_acp(payload, legacy=True)
        with self._setup_lock:
            self._live_setup(write=True)
            if cancel.is_set():
                raise AdapterError(409, "setup_interrupted", "网关已退出本次 Agent 管理")
        result = self.setup_rescan()
        with self._setup_lock:
            self._live_setup()
            if cancel.is_set():
                raise AdapterError(409, "setup_interrupted", "网关已退出本次 Agent 管理")
            state = self._setup_snapshot()
            return dict(state, **result)

    def setup_ext_dirs(self, payload):
        with self._setup_lock:
            self._live_setup(write=True)
            if payload.keys() != {"action", "path"}:
                raise ValueError("Invalid extension directory action")
            try:
                path = ext_path(payload["path"])
            except ValueError:
                raise AdapterError(400, "unsafe_directory", "请输入本机绝对目录路径。") from None
            paths = self._setup["ext_dirs"]
            if payload["action"] == "add":
                if not trusted_ext_path(Path(path)):
                    raise AdapterError(400, "unsafe_directory", "目录不存在，或包含链接、重解析点或不安全的写入权限。")
                updated = list(merge_dirs(paths, [path]))
            elif payload["action"] == "remove":
                updated = [p for p in paths if os.path.normcase(p) != os.path.normcase(path)]
            else:
                raise ValueError("Invalid extension directory action")
            if updated != paths:
                self._save_setup(ext_dirs=updated)
                self._reload_extensions_locked()
            return self._setup_snapshot()

    def _tail_ip(self):
        found = self.discover_nodes().get("self") or {}
        return tailnet_ipv4(found.get("tailscale_ip")) if found.get("online") is not False else None

    def _start_host(self, ip, port):
        if self._is_closing():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        if not tailnet_ipv4(ip):
            raise AdapterError(503, "tailscale_unavailable", "未找到可用的 Tailscale IPv4，请先连接 Tailscale。")
        if self._host_server is not None:
            if self._host_server.server_address != (ip, port):
                raise AdapterError(409, "host_node_already_running", "请先关闭被控，再切换监听地址或端口。")
            return
        if not isinstance(self.local, EmbeddedNode):
            raise AdapterError(503, "node_agent_unavailable", "本机节点组件不可用。")
        from hyperade_node_agent import NodeServer
        try:
            self._host_server = start_listener(NodeServer(self.local.app, ip, port, owns_app=False))
        except (OSError, RuntimeError) as exc:
            raise _host_bind_failure(exc, port) from None
        if self._is_closing():
            self._stop_host()
            raise AdapterError(503, "hub_closing", "Hub is shutting down")

    def _stop_host(self):
        server, self._host_server = self._host_server, None
        if server is not None:
            server.app.cancel_pairing_code()
            stop_listener(server)

    def _mutual_host(self, ip):
        """Prepare a tailnet listener; the caller persists it only on mutual commit."""
        if not tailnet_ipv4(ip) or self._setup_error:
            return None, False
        server = self._host_server
        if server is not None:
            return (server, False) if server.server_address[0] == ip else (None, False)
        try:
            self._start_host(ip, self._setup["host_node"]["port"])
        except AdapterError as exc:
            self._host_error = _host_diagnostic(exc, self._setup["host_node"]["port"])
            return None, False
        self._host_error = None
        return self._host_server, True

    def host_node_state(self, *, ip=None):
        with self._setup_lock:
            self._live_setup()
            server = self._host_server
            app = self.local.app if isinstance(self.local, EmbeddedNode) else None
            code, pending, receipt = app.pairing_observation() if app and server else (None, None, None)
            ip = server.server_address[0] if server else ip or self._tail_ip()
            return {**self._setup["host_node"], "port": server.server_address[1] if server else self._setup["host_node"]["port"],
                    "running": server is not None, "tailscale_available": ip is not None, "tailscale_ip": ip,
                    "public_key": app.public_key if app else None, "node_id": app.mesh_node_id if app else None,
                    "name": app.name if app else None,
                    "fingerprint": sha256(parse_public_key(app.public_key)).hexdigest() if app else None,
                    **({"active_code": asdict(code)} if code else {}),
                    **({"pending_challenge_id": pending} if pending else {}),
                    **({"pair_receipt": receipt} if receipt else {}),
                    **(self._host_error or ({"error": self._setup_error} if self._setup_error else {}))}

    def host_node_action(self, action, payload):
        with self._setup_lock, self.pair_lock:
            self._live_setup(write=action != "code")
            if action == "enable":
                if not isinstance(payload, dict) or payload.keys() - {"port"}:
                    raise ValueError("Expected optional host port")
                # An empty retry must not silently switch a configured listener back to 18090.
                requested = payload or {"port": self._setup["host_node"]["port"]}
                port = validate_setup({"host_node": requested})["host_node"]["port"]
                ip = self._tail_ip()
                existing = self._host_server
                try:
                    self._start_host(ip, port)
                    self._save_setup(host_node={"enabled": True, "port": port})
                except AdapterError as exc:
                    if existing is None:
                        self._stop_host()
                    self._host_error = _host_diagnostic(exc, port)
                    raise
                self._host_error = None
                self._host_revision += 1
            else:
                if payload:
                    raise ValueError("Unexpected host node payload")
                if action == "disable":
                    self._save_setup(host_node=dict(self._setup["host_node"], enabled=False))
                    self._stop_host()
                    self._host_error = None
                    self._host_revision += 1
                    return self.host_node_state()
                if self._host_server is None or not self._setup["host_node"]["enabled"]:
                    raise AdapterError(409, "host_node_not_running", "请先开启被控。")
            code = self.local.app.issue_pairing_code()
            return dict(self.host_node_state(), **asdict(code))

    def _restore_host(self):
        with self._setup_lock:
            if not self._is_closing() and not self.demo_mode and self._setup["host_node"]["enabled"]:
                try:
                    self._start_host(self._tail_ip(), self._setup["host_node"]["port"])
                except AdapterError as exc:
                    self._host_error = _host_diagnostic(exc, self._setup["host_node"]["port"])
                else:
                    self._host_error = None

    def attach_primary(self, server):
        with self._setup_lock:
            if self._is_closing():
                raise AdapterError(503, "hub_closing", "Hub is shutting down")
            self._primary = server
            self._restore_mobile()
            self._restore_cloudflare()

    def _cloudflare_config(self):
        return self._setup["cloudflare_tunnel"]

    def cloudflare_state(self):
        with self._setup_lock:
            config = dict(self._cloudflare_config())
            error = self._cloudflare_error or self._setup_error
            try:
                stored = self._cloudflare.stored_token()
            except ValueError:
                stored, error = None, error or "无法读取私有隧道令牌，请检查权限或重新填写。"
            runtime = self._cloudflare.status()
            listener = self._cloudflare_server
            running = not self.demo_mode and listener is not None and not listener.listener_closed.is_set()
            result = dict(config=config, token_configured=stored is not None,
                          tunnel_id_prefix=stored[1][:8] if stored else None,
                          listener_running=running, demo_mode=self.demo_mode, runtime=runtime)
            if running and config["enabled"] and config["hostname"] == listener.tunnel_host:
                qr = public_https_qr(config["hostname"])
                result.update(url=qr["url"], svg=qr["svg"])
            if error:
                result["error"] = error
            return result

    def cloudflare_rescan(self, payload):
        if payload:
            raise ValueError("Unexpected rescan payload")
        with self._setup_lock:
            self._live_setup()
        self._cloudflare.scan(force=True)
        with self._setup_lock:
            self._live_setup()
            return self.cloudflare_state()

    def _cloudflare_prerequisites(self, config, token):
        if self._primary is None:
            raise AdapterError(409, "cloudflare_no_primary", "主网关尚未启动。")
        if config["port"] == self._primary.server_port:
            raise AdapterError(409, "cloudflare_port_conflict", "隔离端口不能与主网关端口相同。")
        if token is None or not all(config[k].strip() for k in ("hostname", "issuer", "aud", "owner_email")):
            raise AdapterError(409, "cloudflare_incomplete", "请填写完整的域名、Tunnel Token 和 Access 配置。")
        if not self._cloudflare.scan()["found"]:
            raise AdapterError(503, "cloudflared_unavailable", "未找到 cloudflared，请安装后重新检测。")

    def _start_cloudflare(self, config):
        if self._is_closing():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        verifier = AccessVerifier(enabled=True, issuer=config["issuer"], aud=config["aud"], owner_email=config["owner_email"])
        listener = None
        try:
            listener = start_listener(self._primary.tunnel_listener(config["port"], config["hostname"], verifier))
            verifier.prewarm()
            self._cloudflare.start()
        except (OSError, RuntimeError, ValueError):
            self._cloudflare.stop()
            stop_listener(listener)
            self._cloudflare_error = "无法启动隧道，请检查隔离端口和私有配置文件权限。"
            raise AdapterError(503, "cloudflare_start_failed", self._cloudflare_error) from None
        self._cloudflare_server = listener
        self._cloudflare_error = None
        if self._is_closing():
            self._stop_cloudflare(permanent=True)
            raise AdapterError(503, "hub_closing", "Hub is shutting down")

    def _stop_cloudflare(self, *, permanent=False):
        listener, self._cloudflare_server = self._cloudflare_server, None
        if listener is not None:
            listener.listener_closed.set()
        if permanent:
            self._cloudflare.close()
        else:
            self._cloudflare.stop()
        stop_listener(listener)
        if listener is not None:
            with self.log.ready:
                self.log.ready.notify_all()

    def _restore_cloudflare(self):
        with self._setup_lock:
            config = self._cloudflare_config()
            if (self._is_closing() or self.demo_mode or self._primary is None
                    or not config["enabled"] or self._cloudflare_server is not None):
                return
            try:
                self._cloudflare_prerequisites(config, self._cloudflare.stored_token())
                self._start_cloudflare(config)
            except AdapterError as exc:
                self._cloudflare_error = exc.message
            except ValueError:
                self._cloudflare_error = "无法读取私有隧道令牌，请检查权限或重新填写。"

    def cloudflare_save_config(self, payload):
        with self._setup_lock:
            self._live_setup(write=True)
            fields = CLOUDFLARE_DEFAULTS.keys() - {"enabled"}
            start, raw = payload.get("start", False), payload.get("token", "")
            if payload.keys() - fields - {"start", "token"} or type(start) is not bool or not isinstance(raw, str):
                raise ValueError("Invalid Cloudflare setup fields")
            old = self._cloudflare_config()
            updated = validate_cloudflare(dict(old, **{field: payload[field] for field in fields & payload.keys()},
                                               enabled=start or old["enabled"]))
            token = validate_token(raw) if raw.strip() else None
            try:
                previous = self._cloudflare.stored_token()
            except ValueError:
                if token is None:
                    raise AdapterError(409, "cloudflare_token_unreadable", "请重新填写私有隧道令牌。") from None
                previous = None
            restart = updated["enabled"] and (updated != old or token is not None and token != previous
                                              or start and self._cloudflare_server is None)
            if restart:
                self._cloudflare_prerequisites(updated, token or previous)
                self._stop_cloudflare()
            token_written = False
            try:
                if token is not None and token != previous:
                    try:
                        self._cloudflare.save_token(token[0])
                    except (OSError, ValueError):
                        raise AdapterError(503, "cloudflare_token_write_failed", "无法保存私有隧道令牌。") from None
                    token_written = True
                if restart:
                    self._start_cloudflare(updated)
                if updated != old:
                    self._save_setup(cloudflare_tunnel=updated)
            except AdapterError as exc:
                if restart:
                    self._stop_cloudflare()
                    if token_written and old["enabled"] and previous is not None:
                        try:
                            self._cloudflare.save_token(previous[0])
                        except (OSError, ValueError):
                            self._cloudflare_error = "无法恢复旧的私有隧道令牌，隧道已停止。"
                            raise AdapterError(503, "cloudflare_token_restore_failed", self._cloudflare_error) from None
                    if not token_written or previous is not None:
                        self._restore_cloudflare()
                self._cloudflare_error = exc.message
                raise
            self._cloudflare_error = None
            return self.cloudflare_state()

    def cloudflare_toggle(self, payload):
        with self._setup_lock:
            self._live_setup(write=True)
            if payload.keys() != {"enabled"} or type(payload["enabled"]) is not bool:
                raise ValueError("Expected enabled boolean")
            config = dict(self._cloudflare_config(), enabled=payload["enabled"])
            if config["enabled"]:
                try:
                    token = self._cloudflare.stored_token()
                except ValueError:
                    raise AdapterError(409, "cloudflare_token_unreadable", "请重新填写私有隧道令牌。") from None
                self._cloudflare_prerequisites(config, token)
                started = self._cloudflare_server is None
                if started:
                    self._start_cloudflare(config)
                try:
                    self._save_setup(cloudflare_tunnel=config)
                except AdapterError:
                    if started:
                        self._stop_cloudflare()
                    raise
            else:
                self._save_setup(cloudflare_tunnel=config)
                self._stop_cloudflare()
                self._cloudflare_error = None
            return self.cloudflare_state()

    def _restore_mobile(self):
        with self._setup_lock:
            if not self._is_closing() and not self.demo_mode and self._primary and self._setup["mobile_tailscale"]["enabled"]:
                try:
                    self._start_mobile(self._tail_ip())
                except AdapterError as exc:
                    self._mobile_error = exc.message
                else:
                    self._mobile_error = None

    def _start_mobile(self, ip):
        if self._is_closing():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        if not tailnet_ipv4(ip):
            raise AdapterError(503, "tailscale_unavailable", "未找到可用的 Tailscale IPv4，请先连接 Tailscale。")
        if self._primary is None or not self._primary.loopback_only or self.ingress != "tailscale-direct":
            raise AdapterError(409, "mobile_listener_unsupported", "仅回环主监听且未启用 Cloudflare Access 时才能开启此私网监听。")
        if self._mobile_server is not None:
            if self._mobile_server.server_address[0] != ip:
                raise AdapterError(409, "mobile_already_running", "请先关闭手机私网监听，再切换地址。")
            return
        try:
            self._mobile_server = start_listener(self._primary.mobile_listener(ip))
        except (OSError, RuntimeError):
            raise AdapterError(503, "mobile_bind_failed", "无法启动手机私网监听：Tailscale 地址不可用或端口已占用。") from None
        if self._is_closing():
            self._stop_mobile()
            raise AdapterError(503, "hub_closing", "Hub is shutting down")

    def _stop_mobile(self):
        server, self._mobile_server = self._mobile_server, None
        stop_listener(server)
        with self.log.ready:
            self.log.ready.notify_all()

    def mobile_access(self, payload):
        with self._setup_lock:
            self._live_setup(write=True)
            if payload.keys() != {"enabled"} or type(payload["enabled"]) is not bool:
                raise ValueError("Expected enabled boolean")
            enabled = payload["enabled"]
            existing = self._mobile_server
            try:
                if enabled:
                    self._start_mobile(self._tail_ip())
                self._save_setup(mobile_tailscale={"enabled": enabled})
            except AdapterError as exc:
                if existing is None:
                    self._stop_mobile()
                self._mobile_error = exc.message
                raise
            if not enabled:
                self._stop_mobile()
            self._mobile_error = None
            return self.onboarding_qr()
