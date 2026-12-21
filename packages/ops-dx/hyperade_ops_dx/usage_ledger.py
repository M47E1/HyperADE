"""Summarize reported turn metrics and suggest online alternatives on quota failures."""

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from sys import float_info
from time import time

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


_MAX_RETRY_AFTER_S = 86400.0
_RETRY_KEYS = (
    "retry_after_s", "retry_after", "retryAfter", "retry-after", "Retry-After",
    "retry_after_seconds", "retryAfterSeconds",
)
_RETRY_MS_KEYS = ("retry_after_ms", "retryAfterMs")
_RETRY_AT_KEYS = ("retry_at", "retryAt", "reset_at", "resetAt")
_RETRY_NUM = re.compile(
    r"(\d{1,7}(?:\.\d{1,3})?)\s*(ms|milliseconds?|s|sec(?:ond)?s?|m|min(?:ute)?s?)?",
    re.IGNORECASE,
)
_RETRY_ISO_FULL = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})"
)
_RETRY_TEXT = re.compile(
    r"\b(?:retry[-_ ]?after\s*(?:[:=]|in)?|(?:try|retry)\s+(?:again\s+)?(?:in|after))\s*"
    r"(\d{1,6}(?:\.\d{1,3})?)\s*(ms|milliseconds?|s|sec(?:ond)?s?|m|min(?:ute)?s?)?\b",
    re.IGNORECASE,
)
_RETRY_ISO_TEXT = re.compile(
    r"\b(?:retry[-_ ]?after|try\s+again\s+(?:at|after)|resets?\s+at)\s*[:=]?\s*"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2}))",
    re.IGNORECASE,
)


def _clamp_retry(seconds: float) -> float | None:
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(float(seconds), _MAX_RETRY_AFTER_S)


def _scale_unit(amount: float, unit: str | None) -> float | None:
    u = (unit or "s").lower()
    if u.startswith("ms") or u.startswith("millisecond"):
        return _clamp_retry(amount / 1000.0)
    if u.startswith("m"):
        return _clamp_retry(amount * 60.0)
    return _clamp_retry(amount)


def _parse_iso_delta(text: str, now: float) -> float | None:
    if not _RETRY_ISO_FULL.fullmatch(text):
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _clamp_retry(dt.timestamp() - now)


def _parse_retry_value(value: object, now: float, *, is_ms: bool = False, is_epoch: bool = False) -> float | None:
    if type(value) in (int, float):
        num = float(value)
        if not math.isfinite(num):
            return None
        if is_epoch:
            return _clamp_retry(num - now)
        return _clamp_retry(num / 1000.0 if is_ms else num)
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or len(s) > 128:
        return None
    if is_epoch:
        if iso := _parse_iso_delta(s, now):
            return iso
        if re.fullmatch(r"\d{1,12}(?:\.\d{1,3})?", s):
            return _clamp_retry(float(s) - now)
        return None
    if match := _RETRY_NUM.fullmatch(s):
        amount = float(match[1])
        if is_ms and not match[2]:
            return _clamp_retry(amount / 1000.0)
        return _scale_unit(amount, match[2])
    return _parse_iso_delta(s, now)


def _retry_from_text(text: object, now: float) -> float | None:
    if not isinstance(text, str):
        return None
    snippet = text.strip()[:2048]
    if not snippet:
        return None
    if match := _RETRY_TEXT.search(snippet):
        return _scale_unit(float(match[1]), match[2])
    if match := _RETRY_ISO_TEXT.search(snippet):
        return _parse_iso_delta(match[1], now)
    return None


def extract_retry_after(
    error_data: object = None,
    error_message: object = None,
    *,
    now: float | None = None,
) -> float | None:
    """Extract a bounded positive retry-after delay in seconds (max 86400s)."""
    current = time() if now is None else float(now)
    if isinstance(error_data, dict):
        mappings = [error_data]
        for nested_key in ("error", "details", "headers"):
            nested = error_data.get(nested_key)
            if isinstance(nested, dict):
                mappings.append(nested)
        for mapping in mappings:
            for key in _RETRY_KEYS:
                if key in mapping:
                    if (parsed := _parse_retry_value(mapping[key], current)) is not None:
                        return parsed
            for key in _RETRY_MS_KEYS:
                if key in mapping:
                    if (parsed := _parse_retry_value(mapping[key], current, is_ms=True)) is not None:
                        return parsed
            for key in _RETRY_AT_KEYS:
                if key in mapping:
                    if (parsed := _parse_retry_value(mapping[key], current, is_epoch=True)) is not None:
                        return parsed
        for mapping in mappings:
            for key in ("message", "detail", "reason"):
                if (parsed := _retry_from_text(mapping.get(key), current)) is not None:
                    return parsed
    elif isinstance(error_data, str):
        if (parsed := _retry_from_text(error_data, current)) is not None:
            return parsed
    return _retry_from_text(error_message, current)
