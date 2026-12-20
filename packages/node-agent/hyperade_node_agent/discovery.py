"""Optional adapters for both the standalone node and embedded node."""

import logging
import os
from importlib import import_module
from pathlib import Path, PureWindowsPath

from hyperade_adapter_base.discovery import discover_cli as find_cli
from hyperade_adapter_base.probe import PROBE_ERRORS

_LOG = logging.getLogger(__name__)


def acp_presets(custom_acp=()):
    try:
        from hyperade_adapter_acp import ACP_PRESETS, load_custom_acp_presets
    except Exception:  # A broken ACP installation must not hide independent engines.
        _LOG.warning("ACP presets unavailable")
        presets = {}
    else:
        try:
            custom = load_custom_acp_presets(os.environ.get("HYPERADE_ACP_CUSTOM"))
        except Exception:
            _LOG.warning("Ignoring invalid HYPERADE_ACP_CUSTOM")
            custom = []
        presets = ACP_PRESETS | {p["id"]: p for p in custom}
    return presets | {p["id"]: p for p in custom_acp}


def optional_adapters(node_id, data_dir, occupied=(), *, custom_acp=(), adapter_paths=None):
    enabled = {aid.strip() for aid in os.environ.get("HYPERADE_ENABLE_ADAPTERS", "").split(",")}
    presets = acp_presets(custom_acp)
    independent = {"pi-rpc": "PiRpcAdapter", "dsh": "DshAdapter"}
    for aid in (*presets, *independent):
        if aid in occupied:
            continue
        options = {"node_id": node_id, "data_dir": data_dir / "adapters" / aid}
        override = (adapter_paths or {}).get(aid)
        try:
            if aid in presets:
                from hyperade_adapter_acp import AcpAdapter
                preset = presets[aid]
                adapter = AcpAdapter(adapter_id=aid, display_name=preset["display_name"],
                                     cli_name=preset["command"], cli_args=preset["args"], exe=override, **options)
            else:
                module = import_module("hyperade_adapter_" + aid.replace("-", "_"))
                adapter = getattr(module, independent[aid])(**options, cli_path=override)
            if aid in enabled or adapter.health()["online"]:
                yield aid, adapter
            else:
                adapter.close()
        except ModuleNotFoundError as exc:
            if exc.name != "hyperade_adapter_" + aid.replace("-", "_"):
                _LOG.warning("Adapter discovery failed for %s", aid)
        except Exception:  # Optional CLIs must not prevent node startup.
            _LOG.warning("Adapter discovery failed for %s", aid)


_PROFILES = {
    "codex": ("Codex", "codex", "npm install -g @openai/codex", "codex login"),
    "agy-acp": ("Antigravity ACP", "agy",
                "irm https://antigravity.google/cli/install.ps1 | iex" if os.name == "nt"
                else "curl -fsSL https://antigravity.google/cli/install.sh | bash", "agy login"),
    "claude-code": ("Claude Code", "claude", "npm install -g @anthropic-ai/claude-code", "claude"),
    "opencode": ("OpenCode", "opencode", "npm install -g opencode-ai", "opencode"),
    "gemini-cli": ("Gemini CLI", "gemini", "npm install -g @google/gemini-cli", "gemini"),
    "kimi-code": ("Kimi Code", "kimi", "npm install -g @moonshot-ai/kimi-code", "kimi"),
    "qwen-code": ("Qwen Code", "qwen", "npm install -g @qwen-code/qwen-code", "qwen"),
    "pi-rpc": ("Pi RPC", "pi", "npm install -g @mariozechner/pi-coding-agent", "pi"),
    "dsh": ("DeepSeek Harness", "dsh", "npm install -g @deepseek-ai/dsh", "dsh web"),
    "goose": ("Goose", "goose", "", ""),
    "auggie": ("Augment Code", "auggie", "", ""),
    "cline": ("Cline", "cline", "", ""),
    "copilot": ("GitHub Copilot", "copilot", "", ""),
    "claude-acp": ("Claude ACP", "claude-agent-acp", "npm install -g @agentclientprotocol/claude-agent-acp", "claude"),
}


_REASONS = {
    **PROBE_ERRORS,
    "not_in_path": "在 PATH 和常用安装目录中未找到 CLI。",
    "path_unavailable": "指定的可执行文件不可用，请检查路径。",
    "shim_skipped": "已跳过 VS Code 的启动器，未找到独立的 Copilot CLI。",
    "adapter_unavailable": "已找到程序，但适配器未加载。请重新检测。",
}


def _locate(aid, command, explicit):
    """Explain a missing or offline adapter without launching the CLI."""
    rejected = set()
    if Path(command).is_absolute():
        explicit = command
    try:
        if aid == "dsh" and explicit is None:
            from hyperade_adapter_dsh import _discover
            argv, _ = _discover(None)
            found = bool(argv and os.path.isfile(argv[0]))
        else:
            suffixes = (".exe", ".cmd", ".ps1") if aid == "claude-code" else (
                (".exe", ".cmd", ".bat", ".ps1") if aid not in ("agy-acp", "codex") else None)
            found = bool(find_cli(command, explicit, windows_suffixes=suffixes, rejected=rejected))
    except PermissionError:
        return False, "unsafe_permissions"
    except (OSError, ImportError, ValueError):
        return False, "probe_failed"
    if found:
        return True, None
    for code in ("unsafe_permissions", "shim_skipped"):
        if code in rejected:
            return False, code
    return False, "path_unavailable" if explicit is not None else "not_in_path"


def diagnostics(adapters, custom_acp, metadata=None, *, adapter_paths=None):
    profiles = dict(_PROFILES)
    for aid, row in acp_presets(custom_acp).items():
        profiles.setdefault(aid, (row["display_name"], row["command"], "", ""))
    result = []
    for aid, (label, command, install, login) in profiles.items():
        adapter, health = adapters.get(aid), {}
        reason = None
        try:
            if adapter is not None:
                health = adapter.health()
        except Exception:
            reason = "probe_failed"
        found = bool(health.get("online"))
        if not found and not reason:
            located, reason = _locate(aid, command, (adapter_paths or {}).get(aid))
            # A fresh lookup must not promote an attached but offline adapter.
            found = adapter is None and located
            if located and not found:
                reason = "adapter_unavailable"
        probe = (metadata or {}).get(aid, {})
        status = probe.get("probe_status")
        hint = probe.get("probe_message") or "等待握手检测"
        if not found or status == "not_installed":
            status, reason = "not_installed", reason or "path_unavailable"
        elif status == "error":
            code = probe.get("reason_code")
            reason = code if isinstance(code, str) and code in PROBE_ERRORS else "probe_failed"
        elif status not in ("ready", "needs_login", "unverified"):
            if health.get("needs_login") is True or health.get("authenticated") is False:
                status, hint = "needs_login", "该 CLI 报告尚未登录。登录后重新检测。"
            elif health.get("online"):
                status, hint = "unverified", "已找到程序，等待握手检测。"
            else:
                status, reason = "error", "adapter_unavailable"
        if reason:
            hint = _REASONS[reason]
        if aid == "kimi-code" and found:
            hint += " 登录时运行 kimi，再输入 /login。"
        group = "core" if aid in tuple(_PROFILES)[:3] else "optional" if aid in _PROFILES else "custom"
        argv = getattr(adapter, "argv", ())
        exe = getattr(adapter, "exe", None) or health.get("cli_path") or (argv[0] if argv else None)
        row = dict(id=aid, display_name=label, group=group, status=status, executable_found=found,
                   hint=hint, install_cmd=install, login_cmd=login)
        if reason:
            row.update(reason_code=reason, reason_text=_REASONS[reason])
        if found and isinstance(exe, str) and aid in _PROFILES:
            row["executable_path"] = PureWindowsPath(exe).name
        if "probe_message" in probe:
            row["probe_message"] = _REASONS[reason] if reason else probe["probe_message"]
        row.update({k: probe[k] for k in ("probe_latency_ms", "probed_at") if k in probe})
        result.append(row)
    return result
