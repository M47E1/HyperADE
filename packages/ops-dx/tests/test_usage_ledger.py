import json
import unittest
from dataclasses import FrozenInstanceError
from sys import float_info

from hyperade_ops_dx.usage_ledger import (
    DEFAULT_ADAPTER_PRIORITY,
    QuotaFallbackHint,
    ThreadUsageSummary,
    classify_quota_failure,
    extract_retry_after,
    summarize_thread_usage,
)


class ThreadUsageTests(unittest.TestCase):
    def test_multiple_turns_and_independent_last_labels(self):
        summary = summarize_thread_usage([
            {"role": "assistant", "text": "ok", "meta": {
                "input_tokens": 12, "output_tokens": 3, "duration_ms": 10,
                "files_changed": 2, "model": "first", "effort": "low",
            }},
            {"meta": {"input_tokens": 4, "output_tokens": 9, "duration_ms": 2.5,
                      "files_changed": 1, "model": " next ", "effort": " "}},
            {"meta": {"model": None, "effort": " high ", "additions": 8}},
        ])
        self.assertIsInstance(summary, ThreadUsageSummary)
        self.assertEqual(summary.to_dict(), {
            "turns_with_metrics": 2, "has_tokens": True,
            "has_input_tokens": True, "has_output_tokens": True,
            "total_input_tokens": 16, "total_output_tokens": 12,
            "total_duration_ms": 12.5, "total_files_changed": 3,
            "last_model": "next", "last_effort": "high",
        })
        with self.assertRaises(FrozenInstanceError):
            summary.has_tokens = False

    def test_zero_is_a_measurement(self):
        for field in ("input_tokens", "output_tokens", "duration_ms", "files_changed"):
            with self.subTest(field=field):
                summary = summarize_thread_usage([{"meta": {field: 0}}])
                self.assertEqual(summary.turns_with_metrics, 1)
                self.assertIs(summary.has_tokens, field.endswith("_tokens"))
                self.assertIs(summary.has_input_tokens, field == "input_tokens")
                self.assertIs(summary.has_output_tokens, field == "output_tokens")

    def test_single_sided_tokens_preserve_missing_side(self):
        only_out = summarize_thread_usage([{"type": "turn.metrics", "turn_id": "t1", "payload": {"output_tokens": 120}}])
        self.assertEqual(only_out, ThreadUsageSummary(1, True, 0, 120, 0.0, 0, None, None, False, True))
        only_in = summarize_thread_usage([{"type": "turn.metrics", "turn_id": "t1", "payload": {"input_tokens": 300}}])
        self.assertEqual(only_in, ThreadUsageSummary(1, True, 300, 0, 0.0, 0, None, None, True, False))

    def test_no_estimates(self):
        for messages in ([], [{"text": "x" * 100_000}], [{"meta": {"duration_ms": 9}}]):
            summary = summarize_thread_usage(messages)
            self.assertFalse(summary.has_tokens)
            self.assertEqual((summary.total_input_tokens, summary.total_output_tokens), (0, 0))

    def test_event_payload_and_meta_are_not_double_counted(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "payload": {"output_tokens": 7, "model": "a"}},
            {"type": "turn.metrics", "meta": {"files_changed": 3}, "payload": {"output_tokens": 7}},
            {"type": "other", "payload": {"input_tokens": 10}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(2, True, 0, 7, 0.0, 3, "a", None, False, True))

    def test_nested_metrics_use_first_dict_even_if_empty(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "payload": {
                "meta": {"input_tokens": 5}, "metrics": {"input_tokens": 99}, "input_tokens": 88,
            }},
            {"type": "turn.metrics", "meta": None, "payload": {
                "meta": False, "metrics": {"output_tokens": 3}, "output_tokens": 77,
            }},
            {"type": "turn.metrics", "payload": {"meta": {}, "metrics": {"duration_ms": 9}}},
            {"type": "turn.metrics", "meta": {}, "payload": {"meta": {"files_changed": 6}}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(2, True, 5, 3, 0.0, 0, None, None, True, True))

    def test_repeated_turn_replaces_cumulative_tokens(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "turn_id": " t1 ", "payload": {"output_tokens": 7}},
            {"type": "turn.metrics", "turn_id": " ", "payload": {"turn_id": "t1", "output_tokens": 9}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(1, True, 0, 9, 0.0, 0, None, None, False, True))

    def test_payload_camel_case_turn_id(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "payload": {"turnId": " t1 ", "output_tokens": 7}},
            {"type": "turn.metrics", "payload": {"turnId": "t1", "output_tokens": 9}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(1, True, 0, 9, 0.0, 0, None, None, False, True))

    def test_mixed_turn_id_spellings_use_first_nonempty_string(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "turn_id": "a", "turnId": "b", "meta": {"input_tokens": 10}},
            {"type": "turn.metrics", "turn_id": " ", "turnId": " a ",
             "payload": {"turn_id": "b", "output_tokens": 7}},
            {"type": "turn.metrics", "payload": {"turn_id": "a", "turnId": "b", "input_tokens": 15}},
            {"type": "turn.metrics", "payload": {"turn_id": 1, "turnId": "a", "output_tokens": 9}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(1, True, 15, 9, 0.0, 0, None, None, True, True))

    def test_duration_overflow_saturates_for_strict_json(self):
        summary = summarize_thread_usage([
            {"meta": {"duration_ms": 1e308}},
            {"type": "turn.metrics", "turnId": "a", "payload": {"duration_ms": 1e308}},
        ])
        self.assertEqual(summary.turns_with_metrics, 2)
        self.assertEqual(summary.total_duration_ms, float_info.max)
        json.dumps(summary.to_dict(), allow_nan=False)

    def test_partial_updates_keep_prior_valid_fields(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "turn_id": "a", "payload": {"meta": {"input_tokens": 100}}},
            {"type": "turn.metrics", "payload": {"turn_id": "a", "metrics": {
                "input_tokens": False, "output_tokens": 20, "duration_ms": 50,
            }}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(1, True, 100, 20, 50.0, 0, None, None, True, True))

    def test_interleaved_turns_preserve_label_arrival_order(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "turn_id": "a", "meta": {
                "output_tokens": 7, "duration_ms": 32, "files_changed": 4, "model": "first",
            }},
            {"type": "turn.metrics", "turn_id": "b", "payload": {
                "turn_id": "a", "output_tokens": 8, "duration_ms": 3, "model": "second", "effort": "high",
            }},
            {"type": "turn.metrics", "turn_id": "a", "meta": {
                "output_tokens": 0, "duration_ms": 4, "files_changed": 2, "model": "last", "effort": " ",
            }},
        ])
        self.assertEqual(summary, ThreadUsageSummary(2, True, 0, 8, 7.0, 2, "last", "high", False, True))

    def test_anonymous_records_remain_independent(self):
        summary = summarize_thread_usage([
            {"type": "turn.metrics", "turn_id": " ", "payload": {"input_tokens": 3}},
            {"type": "turn.metrics", "turn_id": 1, "payload": {"input_tokens": 3}},
            {"meta": {"input_tokens": 3}}, {"meta": {"input_tokens": 3}},
        ])
        self.assertEqual(summary, ThreadUsageSummary(4, True, 12, 0, 0.0, 0, None, None, True, False))

    def test_invalid_records_and_values(self):
        messages = [None, 42, "text", [], {}, {"meta": None}, {"meta": ["x"]},
                    {"type": "turn.metrics", "payload": True}]
        for value in (True, False, -1, -0.5, float("nan"), float("inf"), "12", None):
            messages.append({"meta": dict.fromkeys(
                ("input_tokens", "output_tokens", "duration_ms", "files_changed"), value
            )})
        messages.append({"meta": {"input_tokens": 1.0, "output_tokens": 2.5,
                                  "files_changed": 3.0, "model": 7, "effort": " "}})
        self.assertEqual(summarize_thread_usage(messages),
                         ThreadUsageSummary(0, False, 0, 0, 0.0, 0, None, None))


class QuotaFailureTests(unittest.TestCase):
    def test_codes_without_message_or_online_inventory(self):
        for code in (429, "429", "rate_limit", "rate_limited", "rate_limit_exceeded", "rate_limit_error",
                     "too_many_requests", "quota_exceeded", "insufficient_quota",
                     "usage_limit", "usage_limit_reached", "usage_limit_exceeded", "resource_exhausted",
                     " RATE-LIMITED ", " Too Many Requests ", " USAGE-LIMIT-EXCEEDED "):
            with self.subTest(code=code):
                hint = classify_quota_failure(code, None)
                self.assertTrue(hint.is_quota_error)
                self.assertEqual(hint.suggested_adapters, ())

    def test_status_context_and_explicit_phrases(self):
        for message in (
            "429", "HTTP 429", "status 429", "status_code=429", "code: 429",
            "error 429", "returned 429", "HTTP 429 Too Many Requests", "failed (429)",
            "Too Many Requests", "rate_limit", "RATE-LIMITED", "rate limits", "ratelimiting",
            "quota exceeded", "insufficient_quota", "usage-limit", "usage limited", "usage limits",
            "resource_exhausted", "exceeded your current API quota", "exceeded the quota",
            "out of quota", "credit balance is too low", "hit your usage limit", "hit the rate limit",
            "rate_limit_exceeded", "upstream error: usage_limit_reached", "usage_limit_exceeded",
            "too_many_requests", "rate_limit_error",
            "upstream: INSUFFICIENT_QUOTA", "quota_exceeded", "upload rate_limit_exceeded",
            "not rate limited locally; upstream: usage_limit_reached",
            "API returned 429", "process returned 429; HTTP 429",
            "process returned code 429; HTTP 429 Too Many Requests",
            "Command failed with return code 429; HTTP 429 Too Many Requests",
            "not a syntax error; rate limit exceeded", "not a rate limit error; quota exceeded",
        ):
            with self.subTest(message=message):
                self.assertTrue(classify_quota_failure(None, message).is_quota_error)

    def test_process_return_codes_never_suggest_switching(self):
        for code in (None, "process_error"):
            for message in ("process returned code 429", "process returned status 429",
                            "command exited with return code 429", "return code 429",
                            "Command failed with return code 429"):
                with self.subTest(code=code, message=message):
                    hint = classify_quota_failure(code, message, available_adapters=["codex"])
                    self.assertEqual(hint, QuotaFallbackHint(False, ()))

    def test_normal_errors_never_suggest_switching(self):
        for code, message in (
            ("not_found", "404 thread not found"), ("syntax_error", "syntax error 4290"),
            ("compile_error", "line 429: expected ';'"), ("network_error", "connection refused on port 429"),
            ("process_error", "pid 429 exited"), ("invalid_request", "context length exceeded"),
            (500, "internal server error"), (True, None), (4290, None), (429.0, None),
            ("issue", "issue #429"), ("4290", "HTTP 429x"), (None, "prorate limit"),
            ("not_rate_limited", "quota exceededness"), (None, "rate limiter"),
            ("compile_error", "main.cpp(429): error C2143"), (None, "source(429)"),
            (None, "(429): invalid token"), (None, "Disk quota exceeded"),
            (None, "Media vault quota exceeded"), (None, "Storage quota exceeded"),
            (None, "Upload quota exceeded"), (None, "not rate limited"), (None, "no rate limit"),
            (None, "not quota exceeded"), (None, "not_rate_limited"), (None, "not rate_limit_exceeded"),
            ("process_error", "exit code 429"), ("process_error", "process returned 429"),
            ("process_error", "command exited with code 429"), (None, "subprocess returned 429"),
            (None, "worker returned 429"), (None, "not a rate limit error"),
            (None, "You are not being rate limited"), (None, "no longer rate limited"),
            (None, "not a quota exceeded error"), (None, "never being rate limited"),
            (None, "without any rate limit"), (None, "no longer being rate limited"),
        ):
            with self.subTest(code=code, message=message):
                hint = classify_quota_failure(code, message, available_adapters=["codex"])
                self.assertEqual(hint, QuotaFallbackHint(False, ()))

    def test_online_only_in_priority_order(self):
        online = [" customZ ", " GEMINI-CLI ", None, "CODEX", " ", "customA",
                  "claude-code", "customz", 7, "gemini-cli", "codex"]
        hint = classify_quota_failure(429, None, current_adapter=" Codex ", available_adapters=online)
        expected = ("claude-code", "gemini-cli", "customZ", "customA")
        self.assertEqual(hint.suggested_adapters, expected)
        self.assertEqual(hint.to_dict(), {
            "is_quota_error": True, "suggested_adapters": expected, "reason": hint.reason,
        })
        with self.assertRaises(FrozenInstanceError):
            hint.is_quota_error = False
        all_online = classify_quota_failure(429, "", available_adapters=reversed(DEFAULT_ADAPTER_PRIORITY))
        self.assertEqual(all_online.suggested_adapters, DEFAULT_ADAPTER_PRIORITY)

    def test_no_other_adapter(self):
        for online in (None, [], ["codex", " CODEX ", "", None]):
            hint = classify_quota_failure(429, None, current_adapter="codex", available_adapters=online)
            self.assertTrue(hint.is_quota_error)
            self.assertEqual(hint.suggested_adapters, ())


class RetryAfterTests(unittest.TestCase):
    def test_extracts_structured_fields_and_clamps(self):
        self.assertEqual(extract_retry_after({"retry_after": 3}), 3.0)
        self.assertEqual(extract_retry_after({"retryAfter": "2.5"}), 2.5)
        self.assertEqual(extract_retry_after({"retry_after_s": 1.25}), 1.25)
        self.assertEqual(extract_retry_after({"headers": {"Retry-After": "15"}}), 15.0)
        self.assertEqual(extract_retry_after({"error": {"retry_after_ms": 2500}}), 2.5)
        self.assertEqual(extract_retry_after({"retry_after": 999999}), 86400.0)
        self.assertEqual(extract_retry_after({"retry_at": 1050}, now=1000.0), 50.0)
        self.assertEqual(extract_retry_after({"retry_after": "2026-06-10T09:01:30Z"}, now=1781082000.0), 90.0)

    def test_extracts_from_error_messages(self):
        self.assertEqual(extract_retry_after(None, "Rate limited. Retry after 4 seconds."), 4.0)
        self.assertEqual(extract_retry_after(None, "HTTP 429: try again in 2.5s"), 2.5)
        self.assertEqual(extract_retry_after(None, "Please retry in 1500ms"), 1.5)
        self.assertEqual(extract_retry_after(None, "Too many requests; retry after 2 minutes"), 120.0)
        self.assertEqual(extract_retry_after(None, "Retry-After: 999999"), 86400.0)
        self.assertEqual(extract_retry_after(None, "Try again at 2026-06-10T09:02:00Z", now=1781082000.0), 120.0)

    def test_rejects_invalid_nonpositive_or_past_values(self):
        for data, msg in (
            (None, None),
            (None, "Try again later"),
            ({"retry_after": 0}, None),
            ({"retry_after": -5}, None),
            ({"retry_after": True}, None),
            ({"retry_after": False}, None),
            ({"retry_after": float("nan")}, None),
            ({"retry_after": float("inf")}, None),
            ({"retry_after": "invalid"}, None),
            ({"retry_after": "2020-01-01T00:00:00Z"}, None),
            ({"retry_at": 900}, None),
            (None, "retry after 0 seconds"),
        ):
            with self.subTest(data=data, msg=msg):
                self.assertIsNone(extract_retry_after(data, msg, now=1781082000.0))
