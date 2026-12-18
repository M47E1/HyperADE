import json
import os
import re
from time import perf_counter
import unittest
from unittest.mock import patch

from hyperade_ops_dx.export_thread import export_thread


def steps(page):
    return json.loads(re.search(r'<script type="application/json" id="steps">(.*?)</script>', page, re.S)[1])


def markdown(text, *, redact=True):
    return export_thread({"messages": [{"role": "user", "text": text}]}, "markdown", redact=redact)


class ExportTests(unittest.TestCase):
    def test_closed_multiline_secrets_and_truncated_value_share_a_message(self):
        body = ('DB_PASSWORD="first\nsecond\\"part"\nAPI_KEY=\'third\r\nfourth\'\n'
                'APP_SECRET="clipped words\nNEXT_TOKEN="hidden words"\npublic')
        thread = {"messages": [{"role": "user", "text": body}]}
        for fmt in ("markdown", "html"):
            clean = export_thread(thread, fmt)
            text = steps(clean)[0][1] if fmt == "html" else clean
            self.assertIn("[REDACTED]\n" * 4 + "public", text)
            self.assertNotRegex(text, "first|second|third|fourth|clipped|words")

    def test_remote_home_names_at_line_and_text_end(self):
        win = "\\".join(("C:", "Users", "Remote"))
        custom = "/".join(("/home", "team", "member"))
        body = f"{custom}/repo\n{win} Smith\r\n{win}&Jones;Smith\\work\n{win} A&&B  \n{win} A & B; Co"
        thread = {"messages": [{"role": "user", "text": body}]}
        expected = "~/repo\n~\r\n~\\work\n~  \n~"
        with patch.dict(os.environ, HOME=custom, USERPROFILE=win):
            self.assertEqual(steps(export_thread(thread, "html"))[0][1], expected)
            self.assertIn(expected, export_thread(thread, "markdown"))

    def test_clipped_secrets_session_cookie_and_browser_tickets(self):
        title = ('Deploy DB_PASSWORD="first second ' + "x" * 80)[:80]
        body = "\n".join(["APP_SECRET='open quoted secret", "still visible",
                          "hyperade_session=sessionvalue; Path=/", "https://unit.test/?ticket=firstticket&x=1",
                          "https://unit.test/?x=1&ticket=otherticket"])
        thread = {"title": title, "messages": [{"role": "user", "text": body}]}
        for fmt in ("markdown", "html"):
            clean = export_thread(thread, fmt)
            raw = export_thread(thread, fmt, redact=False)
            for value in ("first second", "quoted secret", "sessionvalue", "firstticket", "otherticket"):
                self.assertNotIn(value, clean)
                self.assertIn(value, raw)
            self.assertIn("still visible", clean)

    def test_home_at_quote_space_and_line_boundaries(self):
        win = "\\".join(("C:", "Users", "RemoteName"))
        unix = "/".join(("/home", "alice"))
        text = f'cwd="{win}"\ncd "{unix}"\ncd {unix} && ls /tmp\ncd {unix}\nnext'
        text += f"\ncd '{win} Cooper'\ncd {unix}O'Connor"
        thread = {"messages": [{"role": "user", "text": text}]}
        self.assertEqual(steps(export_thread(thread, "html"))[0][1],
                         'cwd="~"\ncd "~"\ncd ~ && ls /tmp\ncd ~\nnext\ncd \'~\'\ncd ~')

    def test_separator_runs_do_not_restart_a_greedy_match(self):
        text = "/" * 8000 + "\n" + "\\" * 8000 + "\n" + "x-" * 8000 + "-----BEGIN " * 800
        start = perf_counter()
        md = export_thread({"messages": [{"role": "user", "text": text}]}, "markdown")
        self.assertLess(perf_counter() - start, 0.25)
        self.assertIn(text, md)

    @patch.dict(os.environ, HOME="/profiles/example", USERPROFILE=r"D:\Test Profiles\Example")
    def test_default_redaction_in_both_formats_and_explicit_opt_out(self):
        secrets = [
            "sk-test123456", "ghp_fake123", "gho_fake456", "AIzaExample_789", "xoxb-123-demo",
            "Bearer abc.def-ghi", "Authorization: Basic YWJjZA==", "SERVICE_KEY=alice",
            "DEPLOY_TOKEN='two words'", 'CLIENT_SECRET="a value"', "DB_PASSWORD=opaque,tail",
            "token=example", "--token example", '{"api_key":"example"}', "github_pat_example123_456",
            "令牌sk-test123456", "使用Bearer abc.def-ghi", "参见Authorization: Basic YWJjZA==",
            "/profiles/example/src", r"\profiles\example\repo", "d:/test profiles/example/code",
            r"D:\Test Profiles\Example\Folder", 'cwd="/profiles/example"',
            "-----BEGIN RSA PRIVATE KEY-----\nexample-key-material\n-----END RSA PRIVATE KEY-----",
            "-----BEGIN PRIVATE KEY-----\r\nmore-key-material\r\n-----END PRIVATE KEY-----",
        ]
        thread = {"title": "Release ghp_inTitle", "messages": [
            {"role": "user", "text": "\n".join(secrets)},
            {"role": "assistant", "text": "done", "blocks": [
                {"kind": "tool_call", "summary": "checked xoxb-inTool", "output": "not part of the export"}]},
        ]}
        for fmt in ("markdown", "html"):
            with self.subTest(fmt=fmt):
                result = export_thread(thread, fmt)
                text = result if fmt == "markdown" else str(steps(result))
                self.assertIn("[REDACTED]", text)
                for value in ("test123456", "fake123", "fake456", "Example", "example", "123-demo", "abc.def",
                              "YWJjZA", "alice", "two words", "a value", "opaque", "tail", "PRIVATE KEY", "key-material",
                              "inTool", "not part of the export"):
                    self.assertNotIn(value, text)
                self.assertNotIn("ghp_inTitle", result)
                self.assertIn("~/src", text)
                self.assertIn("~/code", text)
                raw = export_thread(thread, fmt, redact=False)
                self.assertIn("ghp_inTitle", raw)
                body = raw if fmt == "markdown" else steps(raw)[0][1]
                for secret in secrets:
                    self.assertIn(secret, body)

    def test_remote_home_paths_and_capabilities_in_all_display_fields(self):
        cap = "/api/nodes/desk/artifacts/file/desk_" + "a" * 32
        paths = ["/".join((root, "RemoteName", "repo")) for root in ("/Users", "/home")]
        paths += ["\\".join(("C:", "Users", "RemoteName", "code")),
                  "/".join(("d:", "users", "Remote O'Connor", "work"))]
        thread = {"title": "Notes " + cap, "messages": [
            {"role": "user", "text": "\n".join(paths + ["[file](https://unit.test" + cap + ")"])},
            {"role": "assistant", "blocks": [{"kind": "tool_call", "summary": "Saved " + cap}]},
        ]}
        for fmt in ("markdown", "html"):
            for redact in (True, False):
                with self.subTest(fmt=fmt, redact=redact):
                    result = export_thread(thread, fmt, redact)
                    self.assertNotIn("desk_", result)
                    self.assertNotIn("/artifacts/", result)
                    self.assertIn("[attachment]", result)
                    self.assertIn("Saved [attachment]", result)
                    self.assertEqual("Remote" in result, not redact)
                    if redact:
                        self.assertIn("~/repo", result)
                        self.assertIn("~/work", result)

    def test_markdown_preserves_text_but_not_embedded_images_or_html(self):
        attack = '![alt](https://unit.test/a) ![ref][id] <img src="x"> <script>alert(1)</script>'
        attack += '\n[plain](https://unit.test) [label][id] [id][]\n[id]: https://unit.test'
        for redact in (True, False):
            md = export_thread({"title": attack, "messages": [{"role": "user", "text": attack}]},
                               "markdown", redact)
            self.assertNotRegex(md, r"!\[|<img|<script|\][(:\[]|https?://")
            self.assertIn("plain", md)
            self.assertIn("label", md)
            self.assertEqual(md.count("&lt;img"), 2)
            self.assertIn("alt", md)

    def test_markdown_preserves_closed_fences_and_shorter_nested_fences(self):
        code = "<tag> & https://unit.test ![alt][id]"
        for fence, body in (("```", code), ("~~~", code), ("````", f"```html\n{code}\n```\n{code}")):
            with self.subTest(fence=fence):
                block = f"{fence}md\n{body}\n{fence}"
                self.assertIn(f"{block}\n&lt;after&gt;", markdown(f"{block}\n<after>"))

    def test_markdown_preserves_inline_spans_but_escapes_surrounding_text(self):
        raw = "<tag> & https://unit.test ![alt][id]"
        escaped = "&lt;tag&gt; &amp; https&#58;//unit.test &#33;&#91;alt&#93;[id]"
        spans = f"`{raw}` and ``a`{raw}`b``"
        self.assertIn(f"{escaped} {spans} {escaped}", markdown(f"{raw} {spans} {raw}"))

    def test_markdown_backslashes_only_escape_opening_backticks(self):
        for count in (1, 3):
            self.assertIn("[x&#93;(doc)", markdown("\\" * count + "`[x](doc)`"))
        for span in (r"\\`[x](doc)`", r"`[x](doc)\`"):
            self.assertIn(span + " &lt;after&gt;", markdown(span + " <after>"))

    def test_markdown_fences_only_recognize_cr_lf_and_crlf(self):
        for end in ("\r", "\n", "\r\n"):
            block = f"~~~{end}<code>{end}~~~{end}"
            self.assertIn(block + "&lt;after&gt;", markdown(block + "<after>"))
            self.assertIn("\\~\\~\\~" + end + "&lt;script&gt;", markdown("~~~" + end + "<script>"))
        for separator in ("\x85", "\u2028", "\u2029"):
            self.assertIn("&lt;script&gt;", markdown(f"text{separator}~~~\n<script>\n~~~"))

    def test_markdown_unclosed_fence_cannot_capture_next_message(self):
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                text = f"{fence}html <img src=x> https://unit.test\n<script>\n`<ok>`"
                md = export_thread({"messages": [
                    {"role": "user", "text": text}, {"role": "assistant", "text": "<reply>"},
                ]}, "markdown")
                self.assertNotIn("<script>", md)
                # The heading can be present in the source but still inside a Markdown fence.
                self.assertNotRegex(md, r"(?m)^ {0,3}(?:`{3,}|~{3,})")
                self.assertIn("html &lt;img src=x&gt; https&#58;//unit.test\n&lt;script&gt;\n`<ok>`"
                              "\n\n## assistant\n\n&lt;reply&gt;", md)

    def test_markdown_escapes_fence_info_not_code(self):
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                md = markdown(f"{fence}html <img src=x> https://unit.test\n<img src=x>\n{fence}")
                self.assertIn(f"{fence}html &lt;img src=x&gt; https&#58;//unit.test\n<img src=x>\n{fence}", md)

    def test_markdown_redacts_inside_fences_and_at_end_of_inline_spans(self):
        cap = "https://unit.test/api/nodes/desk/artifacts/file/desk_" + "a" * 32
        home = "/".join(("/home", "RemoteName"))
        for value, masked in (("SERVICE_KEY=hidden", "[REDACTED]"), ("token=hidden", "[REDACTED]"),
                              (cap, "[attachment]"), (home, "~")):
            with self.subTest(value=value):
                raw, clean = f"<tag> & {value}", f"<tag> & {masked}"
                md = markdown(f"```\n{raw}\n```\n`{raw}` <after>", redact=True)
                self.assertNotIn(value, md)
                self.assertIn(f"```\n{clean}\n```\n`{clean}` &lt;after&gt;", md)

    def test_markdown_redaction_does_not_restore_backticks_from_secret_values(self):
        md = markdown("SERVICE_KEY=````\nSERVICE_KEY=hidden` <script> `ok`")
        self.assertIn("[REDACTED]\n[REDACTED] &lt;script&gt; `ok`", md)

    def test_markdown_inline_redaction_cannot_unmask_rest_of_authorization_header(self):
        md = markdown("`Authorization: Basic hidden` private-tail")
        self.assertIn("[REDACTED]", md)
        self.assertNotRegex(md, "hidden|private-tail")

    def test_markdown_unmatched_backtick_does_not_span_lines(self):
        md = markdown("open `\n<script> ![alt](https://unit.test)`")
        self.assertIn("open `\n&lt;script&gt; &#33;&#91;alt&#93;(https&#58;//unit.test)`", md)
        self.assertNotRegex(md, r"<script>|!\[|\]\(|://")

    def test_markdown_long_backtick_run_is_bounded(self):
        ticks = "`" * 10_000
        start = perf_counter()
        md = markdown(f"{ticks}\nliteral {ticks}")
        self.assertLess(perf_counter() - start, 0.25)
        self.assertIn(f"literal {ticks}", md)

    def test_markdown_long_fence_over_many_lines_is_bounded(self):
        fence = "~" * 10_000
        block = fence + "\n" + "<code>\n" * 10_000 + fence
        start = perf_counter()
        md = markdown(block)
        self.assertLess(perf_counter() - start, 0.25)
        self.assertIn(block, md)

    def test_markdown_title_does_not_open_multiline_code(self):
        for title in ("Notes `\n<img src=x> https://unit.test`", "Notes\n```\n<img src=x> https://unit.test\n```",
                      "Notes\r~~~\r<img src=x> https://unit.test"):
            with self.subTest(title=title):
                md = export_thread({"title": title, "messages": [{"role": "assistant", "text": "next"}]}, "markdown")
                self.assertIn("&lt;img src=x&gt; https&#58;//unit.test", md)
                self.assertNotRegex(md, r"<img|://|[\r\n] {0,3}(?:`{3,}|~{3,})")
                self.assertIn("\n## assistant\n\nnext", md)

    def test_embedded_steps_are_data_not_markup_even_without_redaction(self):
        attack = '</script><script>alert(1)</script>&\u2028\u2029'
        page = export_thread({"title": '<b>"&</b>', "messages": [
            {"role": "user", "text": attack},
            {"role": "assistant", "text": "", "blocks": [{"kind": "text", "text": "done"}]},
        ]}, "html", redact=False)
        self.assertEqual(steps(page), [["user", attack], ["assistant", "done"]])
        self.assertIn("&lt;b&gt;&quot;&amp;&lt;/b&gt;", page)
        self.assertNotIn("<script>alert", page)
        self.assertNotRegex(page, r"(?i)https?://|<img|<link|\bsrc=|innerHTML|border-left|border-inline-start|box-shadow")
        self.assertIn(r"\u003c/script\u003e", page)
        self.assertIn(r"\u0026\u2028\u2029", page)
        self.assertIn("textContent", page)
        self.assertIn('type="range"', page)
        for action in ("prev.onclick", "next.onclick", "slider.oninput"):
            self.assertIn(action, page)

    def test_empty_thread_and_invalid_format(self):
        self.assertEqual(steps(export_thread({"messages": []}, "html")), [])
        for fmt in ("markdown", "html"):
            self.assertIn("partial history", export_thread({"truncated": True, "messages": []}, fmt))
        with self.assertRaises(ValueError):
            export_thread({"messages": []}, "xml")
