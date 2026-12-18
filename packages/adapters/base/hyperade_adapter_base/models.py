"""Small model catalogs for discovery without starting an adapter."""

_DEFAULTS = {
    "codex": ([("gpt-6.2-sol", "GPT-6.2 Sol"), ("gpt-5.4", "GPT-5.4"), ("o3", "o3")],
              ["low", "medium", "high", "xhigh"]),
    "claude-code": ([("sonnet", "Claude Sonnet"), ("opus", "Claude Opus"), ("haiku", "Claude Haiku")],
                    ["low", "medium", "high", "xhigh", "max"]),
    "agy-acp": ([("gemini-3.1-pro-preview", "Gemini 3.1 Pro"), ("gemini-3-flash-preview", "Gemini 3 Flash")],
                ["low", "medium", "high"]),
    "opencode": ([("default", "OpenCode default")], []),
    "gemini-cli": ([("default", "Gemini CLI default")], []),
    "kimi-code": ([("default", "Kimi Code default")], []),
    "qwen-code": ([("default", "Qwen Code default")], []),
    "pi-rpc": ([("default", "Pi configured model")], []),
    "dsh": ([("default", "DSH profile model")], []),
}
_GENERIC = ([("default", "Configured model")], [])


def model_row(model, label, efforts, default):
    levels = list(dict.fromkeys(efforts))
    return {"id": model, "label": label, "efforts": levels,
            "default_effort": default if default in levels else next(iter(levels), None)}


def model_catalog(models, default_model):
    default = next((row for row in models if row["id"] == default_model), models[0])
    return {"models": models, "default_model": default["id"], "efforts": list(default["efforts"]),
            "default_effort": default["default_effort"]}


def curated_models(adapter_id):
    pairs, efforts = _DEFAULTS.get(adapter_id, _GENERIC)
    return model_catalog([model_row(key, label, efforts, "medium") for key, label in pairs], pairs[0][0])
