"""Summarize reported turn metrics and suggest online alternatives on quota failures."""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from sys import float_info

DEFAULT_ADAPTER_PRIORITY: tuple[str, ...] = (
    "claude-code", "codex", "gemini-cli", "opencode", "agy-acp", "kimi-code",
    "qwen-code", "pi-rpc", "dsh", "goose", "auggie", "cline", "copilot",
)


@dataclass(frozen=True)
class ThreadUsageSummary:
    turns_with_metrics: int
    has_tokens: bool
    total_input_tokens: int
    total_output_tokens: int
    total_duration_ms: float
    total_files_changed: int
    last_model: str | None
    last_effort: str | None
    has_input_tokens: bool = False
    has_output_tokens: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class QuotaFallbackHint:
    is_quota_error: bool
    suggested_adapters: tuple[str, ...]
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def summarize_thread_usage(messages: Iterable[object]) -> ThreadUsageSummary:
    totals = Counter()
    by_turn = {}
    anonymous = 0
    model = effort = None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        meta = msg.get("meta")
        turn_id = ""
        if msg.get("type") == "turn.metrics":
            payload = msg.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            turn_id = (
                _text(msg.get("turn_id")) or _text(msg.get("turnId"))
                or _text(payload.get("turn_id")) or _text(payload.get("turnId"))
            )
            if not isinstance(meta, dict):
                nested = (payload.get("meta"), payload.get("metrics"))
                meta = next((item for item in nested if isinstance(item, dict)), payload)
        if not isinstance(meta, dict):
            continue

        model = _text(meta.get("model")) or model
        effort = _text(meta.get("effort")) or effort
        values = {}
        for field in ("input_tokens", "output_tokens", "files_changed"):
            value = meta.get(field)
            if type(value) is int and value >= 0:
                values[field] = value
        ms = meta.get("duration_ms")
        if type(ms) in (int, float) and 0 <= ms <= float_info.max:
            values["duration_ms"] = float(ms)
        if not values:
            continue
        if turn_id:
            by_turn.setdefault(turn_id, {}).update(values)
        else:
            totals.update(values)
            anonymous += 1

    for metrics in by_turn.values():
        totals.update(metrics)
    has_input = "input_tokens" in totals
    has_output = "output_tokens" in totals
    # All durations are nonnegative, so one final clamp covers both accumulation paths.
    duration = min(totals.get("duration_ms", 0.0), float_info.max)
    return ThreadUsageSummary(
        anonymous + len(by_turn), has_input or has_output,
        totals["input_tokens"], totals["output_tokens"], duration,
        totals["files_changed"], model, effort,
        has_input_tokens=has_input, has_output_tokens=has_output,
    )


_QUOTA_CODES = {
    "429", "rate_limit", "rate_limited", "rate_limit_exceeded", "rate_limit_error", "too_many_requests",
    "quota_exceeded", "insufficient_quota", "usage_limit", "usage_limit_reached", "usage_limit_exceeded",
    "resource_exhausted",
}
_MESSAGE_CODES = "|".join(sorted(_QUOTA_CODES - {"429"}))
# Consume exclusions with their own match, never the rest of the message.
_QUOTA_MESSAGE = re.compile(
    r"^429$|(?<!\w)\(\s*429\s*\)(?!\s*:)"
    r"|\b(?P<excluded>"
    r"(?:not|no|never|without)\s+(?:(?:a|an|the|any|being|longer)\s+){0,2}"
    r"|(?:disk|media\s+vault|storage|upload)\s+(?=quota)"
    r"|(?:exit(?:ed)?(?:\s+with)?(?:\s+return)?|return|(?:(?:sub)?process|command|worker)(?:\s+returned)?)\s+(?=code|status|returned)"
    r")?"
    r"(?:(?:http(?:/\d+(?:\.\d+)?)?|status(?:[_ -]?code)?|code|error|returned)\b"
    r"\s*(?:[:=]\s*)?429"
    rf"|{_MESSAGE_CODES}|rate[_ -]?limit(?:ed|s|ing)?|too many requests|quota[_ -]?exceeded"
    r"|insufficient[_ -]?quota|usage[_ -]?limit(?:ed|s)?|resource[_ -]?exhausted"
    r"|exceeded (?:your |the )?(?:current )?(?:api )?quota|out of quota"
    r"|credit balance is too low|hit (?:your |the )?(?:usage|rate) limit)\b",
    re.IGNORECASE,
)


def classify_quota_failure(
    error_code: object,
    error_message: object,
    *,
    current_adapter: str | None = None,
    available_adapters: Iterable[object] | None = None,
) -> QuotaFallbackHint:
    code = re.sub(r"[-\s]+", "_", _text(error_code).lower())
    if (type(error_code) is int and error_code == 429) or code in _QUOTA_CODES:
        reason = "quota_error_code"
    elif any(not hit["excluded"] for hit in _QUOTA_MESSAGE.finditer(_text(error_message))):
        reason = "quota_error_message"
    else:
        return QuotaFallbackHint(False, ())

    if available_adapters is None or isinstance(available_adapters, str):
        return QuotaFallbackHint(True, (), reason)
    current = _text(current_adapter).casefold()
    online = {}
    for adapter in available_adapters:
        name = _text(adapter)
        key = name.casefold()
        if name and key != current:
            online.setdefault(key, name)

    suggestions = [key for key in DEFAULT_ADAPTER_PRIORITY if key in online]
    suggestions.extend(name for key, name in online.items() if key not in DEFAULT_ADAPTER_PRIORITY)
    return QuotaFallbackHint(True, tuple(suggestions), reason)
