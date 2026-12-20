"""Built-in and opt-in ACP CLI definitions."""

from hyperade_adapter_base import strict_json_loads
from hyperade_protocol.acp import validate_custom_acp

ACP_PRESETS = {
    "claude-acp": {"display_name": "Claude ACP", "command": "claude-agent-acp", "args": ()},
    "opencode": {"display_name": "OpenCode", "command": "opencode", "args": ("acp",)},
    "gemini-cli": {"display_name": "Gemini CLI", "command": "gemini", "args": ("--acp",)},
    "kimi-code": {"display_name": "Kimi Code", "command": "kimi", "args": ("acp",), "experimental": True},
    "qwen-code": {"display_name": "Qwen Code", "command": "qwen", "args": ("--acp",), "experimental": True},
    "goose": {"display_name": "Goose", "command": "goose", "args": ("acp",), "experimental": True},
    "auggie": {"display_name": "Augment Code", "command": "auggie", "args": ("--acp",), "experimental": True},
    "cline": {"display_name": "Cline", "command": "cline", "args": ("--acp",), "experimental": True},
    "copilot": {"display_name": "GitHub Copilot", "command": "copilot", "args": ("--acp", "--stdio"), "experimental": True},
}


def load_custom_acp_presets(raw_json):
    if raw_json is None or raw_json == "":
        return []
    rows = validate_custom_acp(strict_json_loads(raw_json, max_bytes=65536))
    return [dict(row, args=tuple(row["args"])) for row in rows]
