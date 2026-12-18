import json
import os
import re
import unittest
from unittest.mock import patch

from hyperade_ops_dx.export_thread import export_thread


def steps(page):
    return json.loads(re.search(r'<script type="application/json" id="steps">(.*?)</script>', page, re.S)[1])


class ExportTests(unittest.TestCase):
    @patch.dict(os.environ, HOME="/profiles/example", USERPROFILE=r"D:\Test Profiles\Example")
    def test_default_redaction_in_both_formats_and_explicit_opt_out(self):
        secrets = [
            "sk-test123456", "ghp_fake123", "gho_fake456", "AIzaExample_789", "xoxb-123-demo",
            "Bearer abc.def-ghi", "Authorization: Basic YWJjZA==", "SERVICE_KEY=alice",
            "DEPLOY_TOKEN='two words'", 'CLIENT_SECRET="a value"', "DB_PASSWORD=opaque,tail",
            "令牌sk-test123456", "使用Bearer abc.def-ghi", "参见Authorization: Basic YWJjZA==",
            "/profiles/example/src", r"\profiles\example\repo", "d:/test profiles/example/code",
            r"D:\Test Profiles\Example\Folder",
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
