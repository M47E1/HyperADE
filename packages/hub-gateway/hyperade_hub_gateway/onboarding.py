"""Loopback owner setup and the lifetime of optional private listeners."""

import os
from hashlib import sha256
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from threading import RLock

from hyperade_adapter_base import AdapterError
from hyperade_mesh_auth import parse_public_key
from hyperade_protocol import validate_adapter_id
from hyperade_protocol._extension_runtime import resolve_ext_dirs
from hyperade_protocol.listeners import start_listener, stop_listener, tailnet_ipv4

from .extensions import HubExtensions, checked_setup_extensions, trusted_ext_path
from .local import EmbeddedNode
from .setup import SetupStore, ext_path, merge_dirs, validate_setup


class SetupOnboarding:
    def _init_setup(self):
        self._setup_lock = RLock()
        self.setup_store = SetupStore(self.data)
        self._setup = validate_setup({})
        self._setup_loaded = False
        self._setup_error = self._host_error = self._mobile_error = None
        self._primary = self._host_server = self._mobile_server = None

    def _load_setup(self):
        if not self._setup_loaded:
            try:
                self._setup = self.setup_store.load()
            except (OSError, ValueError):
                self._setup_error = "无法读取本机配置：请检查 setup.json 的格式和文件权限。"
            self._setup_loaded = True

    def _live_setup(self, *, write=False):
        if self.demo_mode:
            raise AdapterError(409, "setup_disabled_in_demo", "示范模式不修改本机配置。")
        if self.closed.is_set():
            raise AdapterError(503, "closing", "网关正在关闭。")
        if write and self._setup_error:
            raise AdapterError(409, "setup_invalid", self._setup_error)

    def _save_setup(self, **changes):
        try:
            self._setup = self.setup_store.save(dict(self._setup, **changes))
        except ValueError:
            raise AdapterError(400, "invalid_setup", "配置格式不正确、存在重复 ID 或已超过大小限制。") from None
        except OSError:
            raise AdapterError(503, "setup_write_failed", "无法保存配置，请检查数据目录权限。") from None

    def _reload_extensions(self):
        gui = tuple(self._setup["ext_dirs"])
        cli = merge_dirs(resolve_ext_dirs(self._ext_dirs))
        paths = tuple(map(Path, merge_dirs(cli, gui)))
        # Explicit CLI/env trust is independent of GUI settings and is not removed by the GUI.
        gui_only = set(gui) - set(cli)
        checked = checked_setup_extensions(gui_only) if gui_only and not self.demo_mode else None
        old, old_node = getattr(self, "extensions", None), None
        app = self.local.app if isinstance(self.local, EmbeddedNode) else None
        if app is not None and (paths or getattr(self, "_managed_node_ext", False)):
            from hyperade_node_agent.extensions import NodeExtensions
            self._managed_node_ext = bool(paths)
            old_node = app.extensions
            # Close old callbacks and collectors before registering replacements.
            app.extensions = None
            if old_node is not None:
                old_node.close()
            if paths:
                app.extensions = NodeExtensions(app, paths, checked=checked)
        if old is not None:
            old.close()
        self.extensions = HubExtensions(self, paths, checked=checked)

    def _extension_state(self):
        app = self.local.app if isinstance(self.local, EmbeddedNode) else None
        node_registry = app.extensions if app else None
        return {"hub": self.extensions.listing(), "node": node_registry.listing() if node_registry else []}

    def setup_state(self):
        with self._setup_lock:
            self._live_setup()
            app = self.local.app if isinstance(self.local, EmbeddedNode) else None
            return {"diagnostics": app.diagnose_adapters(custom_acp=self._setup["custom_acp"]) if app else [],
                    # Arguments are deliberately write-only (they may contain credentials).
                    "custom_acp": [{k: row[k] for k in ("id", "display_name", "command")}
                                   for row in self._setup["custom_acp"]],
                    "ext_dirs": list(self._setup["ext_dirs"]),
                    "fixed_ext_dirs": [path for path in merge_dirs(resolve_ext_dirs(self._ext_dirs))
                                       if Path(path).is_absolute()],
                    "extensions": self._extension_state(),
                    "host_node": deepcopy(self._setup["host_node"]),
                    "mobile_tailscale": deepcopy(self._setup["mobile_tailscale"]),
                    **({"error": self._setup_error} if self._setup_error else {})}

    def _rescan(self):
        if not isinstance(self.local, EmbeddedNode):
            raise AdapterError(503, "node_agent_unavailable", "本机节点组件不可用。")
        return self.local.app.rescan_adapters(
            custom_acp=self._setup["custom_acp"],
            skip_agy_permissions=os.environ.get("HYPERADE_AGY_SKIP_PERMISSIONS") == "1")

    def setup_rescan(self):
        with self._setup_lock:
            self._live_setup()
            return {"diagnostics": self._rescan(), "mesh": self.state()}

    def setup_custom_acp(self, payload):
        with self._setup_lock:
            self._live_setup(write=True)
            if not isinstance(self.local, EmbeddedNode):
                raise AdapterError(503, "node_agent_unavailable", "本机节点组件不可用。")
            args = dict(payload)
            action = args.pop("action", None)
            rows = self._setup["custom_acp"]
            if action == "add":
                self._save_setup(custom_acp=[*rows, args])
            elif action == "remove" and args.keys() == {"id"}:
                aid = validate_adapter_id(args["id"])
                self._save_setup(custom_acp=[row for row in rows if row["id"] != aid])
            else:
                raise ValueError("Invalid ACP action")
            result = self.setup_rescan()
            state = self.setup_state()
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
                self._reload_extensions()
            return self.setup_state()

    def _tail_ip(self):
        found = self.discover_nodes().get("self") or {}
        return tailnet_ipv4(found.get("tailscale_ip")) if found.get("online") is not False else None

    def _start_host(self, ip, port):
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
        except (OSError, RuntimeError):
            raise AdapterError(503, "host_node_bind_failed", "无法启动被控监听：Tailscale 地址不可用或端口已占用。") from None

    def _stop_host(self):
        server, self._host_server = self._host_server, None
        if server is not None:
            server.app.cancel_pairing_code()
            stop_listener(server)

    def host_node_state(self, *, ip=None):
        with self._setup_lock:
            self._live_setup()
            server = self._host_server
            app = self.local.app if isinstance(self.local, EmbeddedNode) else None
            code = app.active_pairing_code() if app and server else None
            ip = server.server_address[0] if server else ip or self._tail_ip()
            return {**self._setup["host_node"], "port": server.server_address[1] if server else self._setup["host_node"]["port"],
                    "running": server is not None, "tailscale_available": ip is not None, "tailscale_ip": ip,
                    "public_key": app.public_key if app else None, "node_id": app.mesh_node_id if app else None,
                    "name": app.name if app else None,
                    "fingerprint": sha256(parse_public_key(app.public_key)).hexdigest() if app else None,
                    **({"active_code": asdict(code)} if code else {}),
                    **({"error": self._host_error or self._setup_error} if self._host_error or self._setup_error else {})}

    def host_node_action(self, action, payload):
        with self._setup_lock:
            self._live_setup(write=action != "code")
            if action == "enable":
                port = validate_setup({"host_node": payload})["host_node"]["port"]
                if payload.keys() - {"port"}:
                    raise ValueError("Expected optional host port")
                ip = self._tail_ip()
                existing = self._host_server
                try:
                    self._start_host(ip, port)
                    self._save_setup(host_node={"enabled": True, "port": port})
                except AdapterError as exc:
                    if existing is None:
                        self._stop_host()
                    self._host_error = exc.message
                    raise
                self._host_error = None
            else:
                if payload:
                    raise ValueError("Unexpected host node payload")
                if action == "disable":
                    self._save_setup(host_node=dict(self._setup["host_node"], enabled=False))
                    self._stop_host()
                    self._host_error = None
                    return self.host_node_state()
                if self._host_server is None:
                    raise AdapterError(409, "host_node_not_running", "请先开启被控。")
            code = self.local.app.issue_pairing_code()
            return dict(self.host_node_state(), **asdict(code))

    def _restore_host(self):
        if self._setup["host_node"]["enabled"]:
            try:
                self._start_host(self._tail_ip(), self._setup["host_node"]["port"])
            except AdapterError as exc:
                self._host_error = exc.message
            else:
                self._host_error = None

    def attach_primary(self, server):
        with self._setup_lock:
            self._primary = server
            self._restore_mobile()

    def _restore_mobile(self):
        if not self.demo_mode and self._primary and self._setup["mobile_tailscale"]["enabled"]:
            try:
                self._start_mobile(self._tail_ip())
            except AdapterError as exc:
                self._mobile_error = exc.message
            else:
                self._mobile_error = None

    def _start_mobile(self, ip):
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
