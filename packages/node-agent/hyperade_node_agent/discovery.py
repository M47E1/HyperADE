"""Optional adapters for both the standalone node and embedded node."""

import logging
import os
from importlib import import_module
from pathlib import Path

from hyperade_adapter_base.discovery import find_cli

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


def optional_adapters(node_id, data_dir, occupied=(), *, custom_acp=()):
    enabled = {aid.strip() for aid in os.environ.get("HYPERADE_ENABLE_ADAPTERS", "").split(",")}
    presets = acp_presets(custom_acp)
    independent = {"pi-rpc": "PiRpcAdapter", "dsh": "DshAdapter"}
    for aid in (*presets, *independent):
        if aid in occupied:
            continue
        options = {"node_id": node_id, "data_dir": data_dir / "adapters" / aid}
        try:
            if aid in presets:
                from hyperade_adapter_acp import AcpAdapter
                preset = presets[aid]
                adapter = AcpAdapter(adapter_id=aid, display_name=preset["display_name"],
                                     cli_name=preset["command"], cli_args=preset["args"], **options)
            else:
                module = import_module("hyperade_adapter_" + aid.replace("-", "_"))
                adapter = getattr(module, independent[aid])(**options)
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
}


def diagnostics(adapters, custom_acp):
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
            if aid == "dsh":
                from hyperade_adapter_dsh import _discover
                argv, _ = _discover(None)
                found = bool(argv and os.path.isfile(argv[0]))
            elif Path(command).is_absolute():
                found = os.path.isfile(command) and os.access(command, os.X_OK)
            else:
                suffixes = (".exe", ".cmd", ".ps1") if aid == "claude-code" else (
                    (".exe", ".cmd", ".bat", ".ps1") if aid not in ("agy-acp", "codex") else None)
                found = bool(find_cli(command, windows_suffixes=suffixes))
        except (OSError, ImportError, ValueError):
            found = False
        found = found or bool(health.get("online"))
        if found and (health.get("needs_login") is True or health.get("authenticated") is False):
            status, hint = "needs_login", "该 CLI 报告尚未登录。登录后重新检测。"
        elif health.get("online"):
            status, hint = "ready", "本机适配器可用。若 CLI 未报告登录状态，将在首次使用时确认。"
        elif found:
            status, hint = "unavailable", "已找到程序，但适配器尚不可用。请重新检测。"
        else:
            status, hint = "not_installed", "未找到可执行程序。请安装并确保本机可以找到它。"
        if aid == "kimi-code" and found:
            hint += " 登录时运行 kimi，再输入 /login。"
        group = "core" if aid in tuple(_PROFILES)[:3] else "optional" if aid in _PROFILES else "custom"
        result.append(dict(id=aid, display_name=label, group=group, status=status, executable_found=found,
                           hint=hint, install_cmd=install, login_cmd=login))
    return result
