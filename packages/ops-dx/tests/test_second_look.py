"""Unit tests for single-chat Second Look validation, redaction, and prompt building."""

import json
import unittest
from unittest.mock import MagicMock

from hyperade_adapter_base import AdapterError
from hyperade_ops_dx.second_look import (
    MAX_DIFF_BYTES,
    MAX_FOCUS_CHARS,
    SECOND_LOOK_LIMIT,
    build_second_look_prompt,
    classify_read_only_mode,
    clip_utf8,
    decode_second_look_request,
    decode_thread_id,
    extract_latest_reply,
    prepare_second_look_diff,
    run_second_look,
    skip_permissions_enabled,
)

FAKE_HOME = "/".join(("/home", "RemoteName", "work"))
SAFE_DIFF = (
    "diff --git a/src/app.py b/src/app.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1 +1 @@\n"
    "-x = 1\n"
    "+x = 2\n"
)


class SecondLookUnitTests(unittest.TestCase):
    def test_decode_request_defaults_and_strict_validation(self):
        minimal = decode_second_look_request(json.dumps({"target_adapter_id": "claude-code"}).encode())
        self.assertEqual(minimal, {
            "target_node_id": None,
            "target_adapter_id": "claude-code",
            "focus": "",
            "include_diff": True,
            "confirm_sensitive": False,
            "confirm_target": False,
        })
        full = decode_second_look_request(json.dumps({
            "target_node_id": "peer-1",
            "target_adapter_id": "codex",
            "focus": "  check " + "a" * (MAX_FOCUS_CHARS - 8),
            "include_diff": False,
            "confirm_sensitive": True,
            "confirm_target": True,
        }).encode())
        self.assertEqual(full["target_node_id"], "peer-1")
        self.assertEqual(len(full["focus"]), MAX_FOCUS_CHARS - 2)
        self.assertFalse(full["include_diff"])
        self.assertTrue(full["confirm_sensitive"] and full["confirm_target"])

        for bad in (
            {},
            {"target_adapter_id": "codex", "extra": 1},
            {"target_adapter_id": "BAD"},
            {"target_adapter_id": "codex", "target_node_id": ""},
            {"target_adapter_id": "codex", "target_node_id": "../peer"},
            {"target_adapter_id": "codex", "include_diff": "yes"},
            {"target_adapter_id": "codex", "confirm_sensitive": 1},
            {"target_adapter_id": "codex", "confirm_target": None},
            {"target_adapter_id": "codex", "focus": "x" * (MAX_FOCUS_CHARS + 1)},
            {"target_adapter_id": "codex", "focus": "a\0b"},
            {"target_adapter_id": "codex", "focus": 42},
            ["codex"],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_second_look_request(json.dumps(bad).encode())

        with self.assertRaises(AdapterError) as ctx:
            decode_second_look_request(b" " * (SECOND_LOOK_LIMIT + 1))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (413, "payload_too_large"))

    def test_decode_thread_id(self):
        self.assertEqual(decode_thread_id("t-1"), "t-1")
        self.assertEqual(decode_thread_id("dir%2Fsub%201"), "dir/sub 1")
        for bad in ("", " ", "..", "a%2F..%2Fb", "a%2F%2Fb", "a%25b", "a%5Cb", "a%0Ab", "a%2F"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_thread_id(bad)

    def test_skip_permissions_and_read_only_classification(self):
        meta = {"policy_support": {"read_only": "enforced"}}
        self.assertEqual(classify_read_only_mode("codex", meta), "enforced")
        for flags in ({"skip_permissions": True}, {"capabilities": {"approvals": False}},
                      {"is_remote": True}, {"is_local_embedded": False}):
            self.assertEqual(classify_read_only_mode("agy-acp", meta | flags), "prompt_only")
        self.assertEqual(classify_read_only_mode("codex", {"policy_support": {"read_only": "prompt_only"},
                                                            "read_only_mode": "enforced"}), "prompt_only")
        self.assertTrue(skip_permissions_enabled({"HYPERADE_AGY_SKIP_PERMISSIONS": "1"}))
        for env in ({}, {"HYPERADE_AGY_SKIP_PERMISSIONS": "0"}, {"HYPERADE_AGY_SKIP_PERMISSIONS": "true"}):
            self.assertFalse(skip_permissions_enabled(env))

        self.assertEqual(classify_read_only_mode("codex", {"capabilities": {"approvals": True}}), "prompt_only")
        self.assertEqual(classify_read_only_mode("claude-code", {"capabilities": {"read_only": True}}), "prompt_only")
        self.assertEqual(classify_read_only_mode("codex", {"capabilities": {"read_only_enforced": True}}), "enforced")
        self.assertEqual(classify_read_only_mode("custom", {"read_only_mode": "enforced"}), "enforced")
        self.assertEqual(
            classify_read_only_mode("custom", {"read_only_mode": "enforced", "skip_permissions": True}),
            "prompt_only",
        )
        self.assertEqual(
            classify_read_only_mode("agy-acp", {"capabilities": {"read_only_enforced": True}}, skip_permissions=True),
            "prompt_only",
        )
        self.assertEqual(
            classify_read_only_mode("agy-acp", {"capabilities": {"read_only_enforced": True, "approvals": False}}),
            "prompt_only",
        )
        # Skip-permissions env targets agy-acp specifically; another enforced adapter stays enforced.
        self.assertEqual(
            classify_read_only_mode("codex", {"capabilities": {"read_only_enforced": True}}, skip_permissions=True),
            "enforced",
        )

    def test_extract_latest_reply_skips_the_whole_running_turn(self):
        detail = {
            "running": True,
            "messages": [
                {"role": "assistant", "text": "earlier commentary"},
                {"role": "assistant", "text": "first completed"},
                {"role": "user", "text": "next"},
                {"role": "assistant", "text": "interim", "status": "completed", "final": True},
                {"role": "assistant", "text": "still streaming"},
                {"role": "system", "text": "notice"},
            ],
        }
        self.assertEqual(extract_latest_reply(detail), "first completed")
        self.assertEqual(extract_latest_reply(dict(detail, messages=detail["messages"][3:])), "")
        by_id = [
            {"role": "assistant", "turn_id": "one", "text": "done"},
            {"role": "assistant", "turn_id": "two", "text": "analysis"},
            {"role": "assistant", "turn_id": "two", "text": "answer", "completed": True},
        ]
        self.assertEqual(extract_latest_reply({"running": True, "messages": by_id}), "done")
        self.assertEqual(extract_latest_reply({"running": False, "messages": by_id}), "answer")

    def test_extract_latest_reply_never_falls_back_to_an_interim_row(self):
        rows = [{"role": "assistant", "text": "previous"}, {"role": "user", "text": "next"},
                {"role": "assistant", "text": "interim"}]
        last = {"role": "assistant", "text": "answer"}
        for flags in ({"status": "failed"}, {"status": "cancelled"}, {"turn_status": "canceled"},
                      {"status": "inProgress"}, {"status": "streaming"}, {"completed": False},
                      {"final": False}, {"streaming": True}, {"failed": True}, {"cancelled": True}):
            with self.subTest(flags=flags):
                self.assertEqual(extract_latest_reply({"running": False, "messages": rows + [last | flags]}), "previous")
                self.assertEqual(extract_latest_reply({"running": False, "messages": rows + [last]} | flags), "previous")
        self.assertEqual(extract_latest_reply({"messages": [last]}), "")
        self.assertEqual(extract_latest_reply({"messages": [dict(last, status="completed")]}), "answer")
        self.assertEqual(extract_latest_reply({"running": False, "messages": [
            dict(last, text="draft", final=False), dict(last, status="completed"),
        ]}), "answer")
        self.assertEqual(extract_latest_reply({"running": False, "messages": rows + [dict(last, text="")]}), "previous")

    def test_codex_failed_drafts_never_replace_a_previous_answer(self):
        from hyperade_adapter_codex._projection import messages

        rows = [dict(role="assistant", text="last good")]
        items = [dict(type="userMessage", content=[dict(type="text", text="next")]),
                 dict(type="agentMessage", text="partial"), dict(type="agentMessage", text=" draft")]
        for room in (False, True):
            for state in ("failed", "interrupted", "aborted"):
                with self.subTest(room=room, state=state):
                    draft = list(messages(dict(items=items, status=state), room=room))
                    self.assertEqual(extract_latest_reply(dict(messages=rows + draft, running=False)), "last good")
                    self.assertEqual(extract_latest_reply(dict(messages=draft, running=False)), "")
                    flagged = [draft[0], dict(role="assistant", text="bad", **{state: True}),
                               dict(role="assistant", text="tail", final=True)]
                    self.assertEqual(extract_latest_reply(dict(messages=rows + flagged, running=False)), "last good")
            done = list(messages(dict(items=items, status="completed"), room=room))
            self.assertEqual(extract_latest_reply(dict(messages=rows + done, running=False)),
                             "partial draft" if room else " draft")

    def test_extract_latest_reply_uses_only_plain_text(self):
        tool = {"kind": "tool_call", "summary": "run private/path", "output": "private output"}
        blocks = [{"kind": "text", "text": "from "}, tool, {"kind": "thinking", "text": "private thought"},
                  {"type": "text", "text": "block"}, {"type": "tool_result", "text": "private result"}]
        for text, parts, expected in (("", blocks, "from block"), ("answer", blocks, "answer"),
                                      ("", [tool], ""), ("tool call × 1", [tool], "")):
            row = {"role": "assistant", "text": text, "blocks": parts}
            actual = extract_latest_reply({"running": False, "messages": [row]})
            self.assertEqual(actual, expected)
            self.assertNotIn("private", actual)

    def test_clip_utf8_preserves_multibyte_boundaries(self):
        text = "abc\U0001F680def"  # rocket is 4 bytes
        self.assertEqual(clip_utf8(text, 20), (text, False))
        self.assertEqual(clip_utf8(text, 5), ("abc", True))
        self.assertEqual(clip_utf8(text, 7), ("abc\U0001F680", True))

    def test_prepare_diff_strips_sensitive_paths_keeps_bytes_and_detects_secrets(self):
        env_section = (
            "diff --git a/.env b/.env\nnew file mode 100644\n--- /dev/null\n+++ b/.env\n"
            "@@ -0,0 +1 @@\n+API_KEY=hidden_env_value\n"
        )
        key_section = (
            "diff --git a/certs/prod.key b/certs/prod.key\n--- /dev/null\n+++ b/certs/prod.key\n"
            "@@ -0,0 +1 @@\n+KEY_DATA=hidden_key\n"
        )
        rename_section = (
            "diff --git a/plain.txt b/secrets.json\nrename from plain.txt\nrename to secrets.json\n"
            "@@ -1 +1 @@\n-a\n+b\n"
        )
        symlink_section = (
            "diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n"
            "@@ -0,0 +1 @@\n+/etc/passwd\n"
        )
        combined = env_section + SAFE_DIFF + key_section + rename_section + symlink_section
        diff, truncated, warnings, sensitive = prepare_second_look_diff(combined)
        self.assertEqual(diff, SAFE_DIFF)
        self.assertFalse(truncated)
        self.assertFalse(sensitive)
        self.assertEqual(len(warnings), 1)
        self.assertIn("4", warnings[0])
        self.assertNotIn("hidden_env_value", str((diff, warnings)))
        self.assertNotIn("hidden_key", str((diff, warnings)))

        # Literal diff-header text inside a hunk stays intact; spoofed extra section is stripped.
        hunk_literal = (
            "diff --git a/src/doc.py b/src/doc.py\n--- a/src/doc.py\n+++ b/src/doc.py\n"
            "@@ -1 +1,2 @@\n line\n+diff --git a/.env b/.env\n"
        )
        kept, _, warns, sens = prepare_second_look_diff(hunk_literal)
        self.assertEqual(kept, hunk_literal)
        self.assertFalse(sens)
        self.assertEqual(warns, [])

        files = [
            {"path": ".env.local", "orig_path": None, "redacted": True, "diff": ""},
            {"path": "src/app.py", "orig_path": None, "redacted": False, "diff": SAFE_DIFF + env_section},
        ]
        f_diff, _, f_warns, f_sens = prepare_second_look_diff("", files=files)
        self.assertEqual(f_diff, SAFE_DIFF)
        self.assertFalse(f_sens)
        self.assertIn("2", f_warns[0])

        # Suspected secret in surviving diff sets sensitive=True while leaving diff bytes untouched.
        secret_diff = SAFE_DIFF.replace("+x = 2", "+APP_TOKEN=secret_patch_token")
        s_diff, _, s_warns, s_flag = prepare_second_look_diff(secret_diff)
        self.assertEqual(s_diff, secret_diff)
        self.assertTrue(s_flag)
        self.assertTrue(any("unchanged" in w.lower() for w in s_warns))
        self.assertNotIn("secret_patch_token", str(s_warns))

        # Private path also triggers sensitive warning without modifying diff.
        path_diff = SAFE_DIFF.replace("+x = 2", f"+p = '{FAKE_HOME}'")
        p_diff, _, p_warns, p_flag = prepare_second_look_diff(path_diff)
        self.assertEqual(p_diff, path_diff)
        self.assertTrue(p_flag)
        self.assertNotIn("RemoteName", str(p_warns))

        # Clean diff with /dev/null and safe URL/API path stays non-sensitive.
        clean_new = (
            "diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n"
            "@@ -0,0 +2 @@\n+URL = 'https://example.com/a'\n+ROUTE = '/api/health'\n"
        )
        _, _, c_warns, c_flag = prepare_second_look_diff(clean_new)
        self.assertFalse(c_flag)
        self.assertEqual(c_warns, [])

    def test_review_scrubs_options_before_dispatch_and_warns_without_rewriting_diff(self):
        from hyperade_hub_gateway.local import EmbeddedNode

        hub = MagicMock()
        node = MagicMock(spec=EmbeddedNode)
        node.adapters = {"codex": {}, "claude-code": {}}
        hub._node.return_value = node
        hub.read_agent.return_value = ((200, {}, b""), dict(running=False, messages=[
            dict(role="assistant", text=r"cc -I/clientX\ data/headers --check /api/users/42")]))
        hub.task_request.return_value = (201, {}, b'{"thread_id":"review"}')
        args = dict(target_adapter_id="claude-code", confirm_target=True,
                    focus='inspect --config="/clientX dir/a" --verbose')
        status, _, raw = run_second_look(hub, "local", "codex", "source", json.dumps(args).encode())
        self.assertEqual(status, 201)
        prompt = json.loads(hub.task_request.call_args.args[4])["prompt"]
        self.assertIn("cc -I<path> --check /api/users/42", prompt)
        self.assertIn('inspect --config="<path>" --verbose', prompt)
        self.assertNotRegex(str((prompt, raw)), "clientX|headers")
        diff = SAFE_DIFF.replace("x = 2", "cc -I/clientX")
        clean, truncated, warnings, sensitive = prepare_second_look_diff(diff)
        self.assertEqual((clean, truncated, sensitive), (diff, False, True))
        self.assertNotIn("clientX", str(warnings))
        self.assertTrue(any("unchanged" in w for w in warnings))

    def test_prepare_diff_truncates_and_prompt_uses_safe_fence(self):
        big = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n@@ -1 +1 @@\n-a\n+" + ("z" * (MAX_DIFF_BYTES + 100)) + "\n"
        clipped, truncated, _, _ = prepare_second_look_diff(big)
        self.assertTrue(truncated)
        self.assertLessEqual(len(clipped.encode("utf-8")), MAX_DIFF_BYTES)

        prompt = build_second_look_prompt(
            source_node_id="local",
            source_adapter_id="codex",
            read_only_mode="prompt_only",
            reply_text="Contains ```triple``` ticks",
            diff_text=SAFE_DIFF + "+````four````\n",
            focus="check ```fences```",
            include_diff=True,
            diff_truncated=True,
        )
        self.assertIn("prompt-only", prompt.lower())
        self.assertIn("`````diff", prompt)
        self.assertIn("````", prompt)
        self.assertIn("(truncated)", prompt)

        no_diff = build_second_look_prompt(
            source_node_id="local",
            source_adapter_id="codex",
            read_only_mode="enforced",
            reply_text="done",
            include_diff=False,
        )
        self.assertIn("enforced", no_diff.lower())
        self.assertNotIn("## Uncommitted diff", no_diff)


if __name__ == "__main__":
    unittest.main()
