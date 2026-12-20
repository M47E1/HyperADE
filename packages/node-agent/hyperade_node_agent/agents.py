"""Private node-owned executable preferences and bounded probe scheduling."""

from contextlib import nullcontext
import os
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from hyperade_adapter_base import AdapterError, AgentEvent, utc_now
from hyperade_adapter_base.discovery import find_cli, local_executable_path, plain_executable
from hyperade_adapter_base.probe import (
    ERROR, MISSING, PROBE_ERRORS, acquire_probe_lock, missing, probe_cancelled, probe_error, receipt, stop_probe_on,
)
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_protocol import ADAPTER_IDS, decode_json, encode_json, validate_adapter_id
from hyperade_protocol.acp import acp_conflict_views, partition_stored_acp, validate_custom_acp

from .discovery import _PROFILES, acp_presets

LIMIT = 64 << 10
_CREDENTIAL_DIRS = frozenset((".ssh", ".gnupg", ".aws"))


def _has_probe(adapter):
    return callable(getattr(type(adapter), "probe", None)) or callable(getattr(adapter, "__dict__", {}).get("probe"))


def _credential_path(path):
    return any(part.casefold() in _CREDENTIAL_DIRS for part in path.parts)


def _adapter_executable(aid, value, *, stored=False):
    """Apply the same CLI policy at setup and reload."""
    def valid(name):
        return (isinstance(name, str) and len(name) <= 4096 and local_executable_path(name)
                and (os.name != "posix" or not _credential_path(Path(name))))

    if not valid(value):
        return None
    if stored and os.name != "posix":
        return value  # Windows revalidates the saved preference at launch.
    try:
        if os.name == "posix" and not plain_executable(value):
            # A link may legitimately use ../Cellar or ../lib. Only check for
            # credential directories that would disappear during resolution.
            path = Path(value)
            linked = False
            for part in (*reversed(path.parents), path):
                if part.is_symlink():
                    linked = True
                    if _credential_path(part.readlink()):
                        return None
            if stored and not linked and not path.exists():
                return value  # Keep missing ordinary paths repairable, never dangling links.
        target = find_cli(aid, explicit=value)
    except (OSError, RuntimeError):
        return None
    return target if valid(target) else None


def _stored_executable(aid, value):
    target = _adapter_executable(aid, value, stored=True)
    if not target:
        raise ValueError("Invalid adapter paths")
    return target


def read_agent_config(path, initial=()):
    try:
        path.lstat()
        value = decode_json(read_private(path, max_bytes=LIMIT), max_bytes=LIMIT)
    except FileNotFoundError:
        return {}, *partition_stored_acp(list(initial), [])
    if not isinstance(value, dict) or value.keys() - {"custom_acp_conflicts"} != {"adapter_paths", "custom_acp"}:
        raise ValueError("Invalid agent config")
    paths = value["adapter_paths"]
    if not isinstance(paths, dict) or len(paths) > 32 or paths.keys() - _PROFILES.keys():
        raise ValueError("Invalid adapter paths")
    paths = {aid: _stored_executable(aid, exe) for aid, exe in paths.items()}
    return paths, *partition_stored_acp(value["custom_acp"], value.get("custom_acp_conflicts", []))


class AgentManagement:
    _custom_acp_conflicts = ()
    _read_setup_conflicts = _resolve_setup_conflict = _local_acp_edit = None

    def _require_agent_setup(self):
        if self._closed.is_set():
            raise AdapterError(503, "closing", "节点正在关闭")
        if probe_cancelled():
            raise AdapterError(409, "setup_interrupted", "网关已退出本次 Agent 管理")

    def _probe_lock_for(self, adapter_id):
        with self._lock:
            return self._probe_locks.setdefault(adapter_id, Lock())

    def _agents_changed(self):
        if not self._closed.is_set():
            self.events.publish("system", AgentEvent(0, utc_now(), self.node_id, "system", "mesh.updated", {}))

    def _save_agents(self, paths, custom, *, conflicts=None):
        custom = validate_custom_acp(custom)
        if conflicts is None:
            conflicts = self._custom_acp_conflicts
        config = dict(adapter_paths=paths, custom_acp=custom)
        if conflicts:
            config["custom_acp_conflicts"] = conflicts
        raw = encode_json(config)
        if len(raw) > LIMIT:
            raise AdapterError(400, "invalid_request", "Agent 配置过大")
        try:
            write_private(self._agent_config, raw)
        except OSError:
            raise AdapterError(503, "agent_config_write_failed", "无法保存 Agent 配置，请检查节点数据目录权限") from None
        self._adapter_paths, self._custom_acp = paths, custom
        self._custom_acp_conflicts = conflicts

    def setup_state(self, *, remote=False):
        with self._discovery_lock:
            setup = self._read_setup_conflicts() if not remote and self._read_setup_conflicts else ()
            conflicts = acp_conflict_views(self._custom_acp_conflicts, setup)
            custom = [{k: row[k] for k in ("id", "display_name", "command")} for row in self._custom_acp]
            # Existing setup clients render the removal action from this display list only.
            ids = [row["id"] for row in conflicts]
            for row in conflicts:
                aid = row["id"]
                if ids.count(aid) > 1:
                    aid += "#" + row["source"]  # Not a legal adapter ID. Removal only.
                label = f'{row["display_name"]}（{row["source"]} · 内置 ID 冲突，已停用）'
                custom.append(dict(row, id=aid, display_name=label, conflict=True))
            return {"diagnostics": self.diagnose_adapters(), "adapter_paths": self._adapter_paths.copy(),
                    "custom_acp": custom, "custom_acp_conflicts": conflicts}

    def _schedule_probes(self, *, clear_status=False):
        with self._lock:
            if self._closed.is_set():
                return
            if clear_status:
                # Reset the snapshots atomically with invalidating in-flight receipts.
                for aid, row in self._health.items():
                    if aid in self._retired or not _has_probe(self._adapters[aid]):
                        continue
                    for key in ("probe_message", "probe_latency_ms", "probed_at", "reason_code"):
                        row.pop(key, None)
                    row["probe_status"] = "unverified" if row["online"] else "not_installed"
            self._probe_generation += 1
            if self._probe_thread is not None and self._probe_thread.is_alive():
                return
            self._probe_thread = Thread(target=self._probe_worker, name="hyperade-agent-probe", daemon=True)
            self._probe_thread.start()

    def _probe_worker(self):
        while True:
            with self._lock:
                generation = self._probe_generation
                ids = [aid for aid, row in self._health.items() if row["online"] and aid not in self._retired
                       and _has_probe(self._adapters[aid])]
            for aid in ids:
                if self._closed.is_set() or generation != self._probe_generation:
                    break
                try:
                    self.probe_adapter(aid, generation=generation)
                except AdapterError:
                    continue
            with self._lock:
                if self._closed.is_set() or generation == self._probe_generation:
                    self._probe_thread = None
                    return

    def probe_adapter(self, adapter_id, *, timeout=8.0, generation=None):
        started = monotonic()
        lock = self._probe_lock_for(adapter_id)
        with stop_probe_on(self._closed):
            if not acquire_probe_lock(lock, timeout):
                return receipt(adapter_id, started, ERROR, "检测队列繁忙，请稍后重试")
            try:
                # A background check gets its full budget after waiting in the queue.
                remaining = timeout if generation is not None else max(0.01, timeout - (monotonic() - started))
                return self._probe_one(adapter_id, remaining, generation)
            finally:
                lock.release()

    def _probe_one(self, aid, timeout=8.0, generation=None, *, cancel=None):
        started = monotonic()
        with self._lock:
            adapter = self._adapters.get(aid)
            self._require_agent_setup()
            if generation is not None and generation != self._probe_generation:
                raise AdapterError(409, "probe_superseded", "检测已被新的重扫替换")
            if aid in self._retired:
                raise AdapterError(404, "not_found", "Agent 已移除")
        if adapter is None:
            if aid not in _PROFILES and aid not in acp_presets(self._custom_acp):
                raise AdapterError(404, "not_found", "未知 Agent")
            return missing(aid, started)
        supported = _has_probe(adapter)
        try:
            if not adapter.health()["online"]:
                result = missing(aid, started)
            elif supported:
                with stop_probe_on(cancel if cancel is not None else self._closed):
                    self._require_agent_setup()
                    result = adapter.probe(timeout=timeout)
            else:
                result = receipt(aid, started, ERROR, "该适配器不支持握手检测")
        except Exception as exc:
            result = probe_error(aid, started, exc)
        if supported:
            self._record_probe(aid, adapter, result, generation)
        return result

    def _record_probe(self, aid, adapter, result, generation=None):
        with self._lock:
            if (self._closed.is_set() or aid in self._retired or self._adapters.get(aid) is not adapter
                    or (generation is not None and generation != self._probe_generation)):
                return
            row = self._health[aid]
            row.pop("reason_code", None)
            code = result.get("reason_code")
            if isinstance(code, str) and code in PROBE_ERRORS:
                row["reason_code"] = code
            row.update(probe_status=result["probe_status"], probe_message=result["message"],
                       probe_latency_ms=result["latency_ms"], probed_at=result["checked_at"],
                       online=result["probe_status"] != MISSING)
        self._agents_changed()

    def set_adapter_path(self, adapter_id, path):
        if adapter_id not in _PROFILES or (path is not None and not (path := _adapter_executable(adapter_id, path))):
            raise AdapterError(400, "unsafe_executable", "请选择普通本地可执行文件的绝对路径")
        with self._probe_lock_for(adapter_id):
            with self._discovery_lock:
                self._require_agent_setup()
                old = self._adapter_paths
                paths = old.copy()
                if path is None:
                    paths.pop(adapter_id, None)
                else:
                    paths[adapter_id] = path
                with self._lock:
                    adapter = self._adapters.get(adapter_id)

                def save():
                    self._require_agent_setup()
                    self._save_agents(paths, self._custom_acp)

                if adapter is None:
                    save()
                elif commit := getattr(type(adapter), "commit_executable", None):
                    # Hold the adapter's turn/connection locks across the write and swap.
                    if not commit(adapter, path, before_apply=save):
                        raise AdapterError(409, "adapter_busy", "Agent 正在使用中，请稍后再试")
                else:
                    busy = AdapterError(409, "adapter_busy", "Agent 正在使用中，请稍后再试")
                    if not callable(set_path := getattr(adapter, "set_executable", None)):
                        raise busy
                    save()
                    try:
                        if not set_path(path):
                            raise busy
                    except Exception:
                        self._save_agents(old, self._custom_acp)
                        raise
                self._discover_adapters(self._skip_agy_permissions, self._custom_acp)
            # Do not hold the shared configuration lock during the CLI handshake.
            result = self._probe_one(adapter_id, cancel=self._closed)
            self._require_agent_setup()
            return result

    def update_custom_acp(self, payload, *, legacy=False, remote=False):
        args = dict(payload)
        action = args.pop("action", None)
        if action == "remove" and isinstance(args.get("id"), str) and "#" in args["id"]:
            aid, _, source = args["id"].partition("#")
            if (not self._resolve_setup_conflict or aid not in ADAPTER_IDS
                    or source not in ("node", "setup") or "source" in args):
                raise ValueError("Invalid ACP removal ID")
            args.update(id=aid, source=source)
        aid = validate_adapter_id(args.get("id"))
        if action == "remove" and aid in ADAPTER_IDS:
            if args.keys() - {"id", "source"}:
                raise ValueError("Invalid ACP action")
            source = args.get("source")
            if self._resolve_setup_conflict:
                if remote:
                    raise AdapterError(403, "local_setup_only", "请在本机解决 ACP 配置冲突")
                self._resolve_setup_conflict(aid, source)
            else:
                with self._discovery_lock:
                    self._require_agent_setup()
                    if source not in (None, "node"):
                        raise ValueError("Invalid ACP conflict source")
                    keep = [row for row in self._custom_acp_conflicts if row["id"] != aid]
                    self._save_agents(self._adapter_paths, self._custom_acp, conflicts=keep)
            self._agents_changed()
            return self.setup_state(remote=remote)
        with self._probe_lock_for(aid):
            result = None
            if action == "add":
                test_first = args.pop("test_first", not legacy)
                if type(test_first) is not bool:
                    raise ValueError("Expected test_first boolean")
                with self._discovery_lock:
                    self._require_agent_setup()
                    self._custom_add_rows(aid, args, legacy)
                if test_first:
                    from hyperade_adapter_acp import probe_acp_command
                    self._require_agent_setup()
                    result = probe_acp_command(args["command"], args["args"], cancel=self._closed)
                    self._require_agent_setup()
                    if result["probe_status"] != "ready":
                        raise AdapterError(400, "acp_probe_failed", result["message"])
            # Only local owner edits span both stores. Take the Hub lock first, after any probe.
            edit = self._local_acp_edit() if not remote and self._local_acp_edit else nullcontext()
            with edit as save_local, self._discovery_lock:
                self._require_agent_setup()
                if action == "add":
                    rows = self._custom_add_rows(aid, args, legacy)
                elif action == "remove" and args.keys() == {"id"}:
                    rows = [row for row in self._custom_acp if row["id"] != aid]
                else:
                    raise ValueError("Invalid ACP action")
                self._require_agent_setup()
                if save_local:
                    save_local(aid, rows)
                else:
                    self._save_agents(self._adapter_paths, rows)
                self._discover_adapters(self._skip_agy_permissions, rows)
                if result is not None and (adapter := self._adapters.get(aid)) is not None:
                    self._record_probe(aid, adapter, result)
                else:
                    self._agents_changed()
                return self.setup_state(remote=remote)

    def _custom_add_rows(self, aid, args, legacy):
        rows = validate_custom_acp([*self._custom_acp, args])
        if not legacy and not plain_executable(args["command"]):
            raise AdapterError(400, "unsafe_executable", "请选择普通本地可执行文件的绝对路径")
        if (not legacy and aid in self._adapters and self._managed_custom.get(aid) != self._custom_key(args)):
            raise AdapterError(409, "conflict", "此 ID 已被当前或旧 Agent 使用，请换一个 ID")
        return rows
