"""Optional adapters for both the standalone node and embedded node."""

import logging
import os
from importlib import import_module
from pathlib import Path

from hyperade_adapter_base.discovery import discover_cli as find_cli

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
}


def diagnostics(adapters, custom_acp, metadata=None):
    profiles = dict(_PROFILES)
    for aid, row in acp_presets(custom_acp).items():
        profiles.setdefault(aid, (row["display_name"], row["command"], "", ""))
    result = []
    for aid, (label, command, install, login) in profiles.items():
        adapter, health = adapters.get(aid), {}
        try:
            if adapter is not None:
                health = adapter.health()
        except Exception:
            pass  # Never surface raw CLI output or paths.
        try:
            if adapter is not None:
                found = bool(health.get("online"))
            elif aid == "dsh":
                from hyperade_adapter_dsh import _discover
                argv, _ = _discover(None)
                found = bool(argv and os.path.isfile(argv[0]))
            elif Path(command).is_absolute():
                found = bool(find_cli(command, command))
            else:
                suffixes = (".exe", ".cmd", ".ps1") if aid == "claude-code" else (
                    (".exe", ".cmd", ".bat", ".ps1") if aid not in ("agy-acp", "codex") else None)
                found = bool(find_cli(command, windows_suffixes=suffixes))
        except (OSError, ImportError, ValueError):
            found = False
        found = found or bool(health.get("online"))
        probe = (metadata or {}).get(aid, {})
        status = probe.get("probe_status")
        if status in ("ready", "needs_login", "error", "not_installed", "unverified") and (found or status == "not_installed"):
            hint = probe.get("probe_message") or ("等待握手检测" if status == "unverified" else "未找到可执行程序")
        elif found and (health.get("needs_login") is True or health.get("authenticated") is False):
            status, hint = "needs_login", "该 CLI 报告尚未登录。登录后重新检测。"
        elif health.get("online"):
            status, hint = "unverified", "已找到程序，等待握手检测。"
        elif found:
            status, hint = "error", "已找到程序，但适配器未加载。请重新检测。"
        else:
            status, hint = "not_installed", "未找到可执行程序。请安装并确保本机可以找到它。"
        if aid == "kimi-code" and found:
            hint += " 登录时运行 kimi，再输入 /login。"
        group = "core" if aid in tuple(_PROFILES)[:3] else "optional" if aid in _PROFILES else "custom"
        argv = getattr(adapter, "argv", ())
        exe = getattr(adapter, "exe", None) or health.get("cli_path") or (argv[0] if argv else None)
        result.append(dict(id=aid, display_name=label, group=group, status=status, executable_found=found,
                           hint=hint, install_cmd=install, login_cmd=login,
                           **({"executable_path": Path(exe).name} if found and isinstance(exe, str) and aid in _PROFILES else {}),
                           **{k: probe[k] for k in ("probe_message", "probe_latency_ms", "probed_at") if k in probe}))
    return result
