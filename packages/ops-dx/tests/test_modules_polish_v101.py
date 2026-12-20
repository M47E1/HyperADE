"""W3-M3: exercise real module dispatch and DOM code with offline transports."""

from base64 import b64encode
from io import BytesIO
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import quote

from hyperade_ops_dx.ext_cli import check_extension
from hyperade_protocol import validate_extension_manifest
from test_modules_catalog import MODULES_DIR, _call, _mount_backend
from test_p2_modules_batch2 import NODE, _node


def _reply(body=b"", code=200, location=None):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = f"HTTP/1.1 {code} Response\r\nContent-Length: {len(raw)}\r\n"
    if location:
        headers += f"Location: {location}\r\n"
    return BytesIO(headers.encode() + b"\r\n" + raw)


def _feed(*titles):
    return _reply({"items": [{"id": title, "title": title} for title in titles]})


class ModuleTests(unittest.TestCase):
    def test_manifests_and_single_compute_slot(self):
        manifests = {}
        for name in ("info-feed", "openai-compute", "issue-tracker"):
            directory = MODULES_DIR / name
            manifests[name] = validate_extension_manifest(json.loads((directory / "extension.json").read_bytes()))
            report = check_extension(directory)
            self.assertTrue(report["ok"], report["findings"])
            for finding in report["findings"]:
                self.assertEqual((finding["severity"], finding["code"]), ("warning", "network_import"))
        fields = {f["key"]: f["type"] for f in manifests["info-feed"]["config_schema"]}
        self.assertEqual(fields["feed_urls"], "string")
        slots = manifests["openai-compute"]["ui"]["slots"]
        self.assertEqual([(s["kind"], s["id"]) for s in slots], [("fleet_compute_card", "compute-card")])


class FeedTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = _mount_backend("info-feed", data_dir=self.root)
        self.addCleanup(self.ctx._close)
        connection = patch("socket.create_connection")
        self.connect = connection.start()
        self.addCleanup(connection.stop)
        self.connect.return_value.getpeername.return_value = ("192.0.2.10", 80)

    def refresh(self, *responses, paths=("/start",), cap=30):
        self.ctx.config = {"feed_urls": "\n".join("http://news.example" + p for p in paths), "max_items": cap}
        self.connect.reset_mock()
        self.connect.return_value.makefile.side_effect = responses
        status, _, result, _ = _call(self.ctx, "POST", "refresh")
        self.assertEqual(status, 200, result)
        return result

    def test_relative_301_absolute_302_and_https_upgrade_keep_peer_and_hostname(self):
        with patch("ssl.create_default_context") as tls:
            wrap = tls.return_value.wrap_socket
            wrap.return_value.makefile.return_value = _feed("News + updates")
            result = self.refresh(_reply(code=301, location="dir/one"),
                                  _reply(code=302, location="http://NEWS.example:80/two"),
                                  _reply(code=301, location="https://news.example/rss?q=a%2Fb"))
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["items"][0]["title"], "News + updates")
        self.assertEqual([c.args[0] for c in self.connect.call_args_list],
                         [("news.example", 80), ("192.0.2.10", 80), ("192.0.2.10", 80), ("192.0.2.10", 443)])
        wrap.assert_called_once_with(self.connect.return_value, server_hostname="news.example")
        sent = b"".join(c.args[0] for c in wrap.return_value.sendall.call_args_list)
        self.assertIn(b"GET /rss?q=a%2Fb HTTP/1.1\r\n", sent)
        self.assertIn(b"Host: news.example\r\n", sent)

    def test_block_redirects_before_connecting_again(self):
        for location in ("//other.example/rss", "http://news.example:8080/x", "https://news.example:444/x",
                         "http://127.0.0.1/rss", "http://10.0.0.2/", "http://user@news.example/",
                         "file:///rss", "http://[::1", "/start", "/x#fragment"):
            with self.subTest(location=location):
                result = self.refresh(_reply(code=302, location=location))
                self.assertIn("redirect blocked", result["errors"][0])
                self.assertEqual(self.connect.call_count, 1)
        for chain in (("/next", "/start"), ("/1", "/2", "/3", "/4")):
            result = self.refresh(*(_reply(code=301, location=p) for p in chain))
            self.assertIn("redirect blocked", result["errors"][0])
            self.assertEqual(self.connect.call_count, len(chain))
        self.assertIn("redirect blocked", self.refresh(_reply(code=307, location="/next"))["errors"][0])
        with patch("ssl.create_default_context") as tls:
            tls.return_value.wrap_socket.return_value.makefile.return_value = _reply(
                code=302, location="http://news.example/plain")
            result = self.refresh(_reply(code=301, location="https://news.example/secure"))
            self.assertIn("redirect blocked", result["errors"][0])
            self.assertEqual(self.connect.call_count, 2)

    def test_redirect_does_not_bypass_feed_limits(self):
        for body, reason in ((b"x" * ((1 << 20) + 1), "1 MiB"), (b"\xff\xfe<rss/>", "encoding"),
                             (b"<!DOCTYPE rss><rss/>", "DOCTYPE")):
            result = self.refresh(_reply(code=302, location="/rss"), _reply(body), _feed("Sibling"),
                                  paths=("/start", "/good"))
            self.assertIn(reason, result["errors"][0])
            self.assertEqual([v["title"] for v in result["items"]], ["Sibling"])

    def test_round_robin_skips_duplicates_and_rotates_if_cap_is_smaller_than_feed_count(self):
        def refresh(cap):
            return self.refresh(_feed("A1", "A2", "A3", "A4", "A5"), _feed("A1", "B1", "B2"),
                                _feed("C1"), paths=("/a", "/b", "/c"), cap=cap)

        first = refresh(5)
        self.assertEqual([v["title"] for v in first["items"]], ["A1", "B1", "C1", "A2", "B2"])
        self.assertEqual(first["unread"], 5)
        self.assertEqual(_call(self.ctx, "POST", "read", body={"id": first["items"][1]["id"]})[0], 200)
        again = refresh(5)
        self.assertEqual(again["unread"], 4)
        self.assertTrue(again["items"][1]["read"])
        rotation = [self.refresh(_feed("A"), _feed("B"), paths=("/a", "/b"), cap=1) for _ in range(3)]
        self.assertEqual([page["items"][0]["title"] for page in rotation], ["A", "B", "A"])

    def test_read_failure_keeps_previous_memory_badge_and_file(self):
        items = self.refresh(_feed("First", "Second"))["items"]
        self.assertEqual(_call(self.ctx, "POST", "read", body={"id": items[0]["id"]})[0], 200)
        path = self.root / "read.json"
        previous = path.read_bytes()
        for target in ({"all": True}, {"id": items[1]["id"]}):
            with patch("os.replace", side_effect=OSError("private path")):
                status, _, data, _ = _call(self.ctx, "POST", "read", body=target)
            self.assertEqual((status, data), (500, {"error": "read_state_save_failed"}))
            self.assertEqual(_call(self.ctx, "GET", "badge")[2], {"unread": 1, "count": 1})
            self.assertEqual([i["read"] for i in _call(self.ctx, "GET", "items")[2]["items"]], [True, False])
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(_call(self.ctx, "POST", "read", body={"all": True})[2]["unread"], 0)


class TrackerTests(unittest.TestCase):
    email = "Team+reader@Example.org"
    key = "fixture:read-only/12"
    basic = b64encode(f"{email}:{key}".encode()).decode()

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = _mount_backend("issue-tracker", data_dir=self.root)
        self.addCleanup(self.ctx._close)

    def call(self, path, body=None, expected=200):
        status, _, result, raw = _call(self.ctx, "GET" if body is None else "POST", path, body=body)
        self.assertEqual(status, expected, result)
        for private in (self.email, self.key, self.basic):
            self.assertNotIn(private.encode(), raw)
        return result

    def test_gh_cmd_exact_read_only_argv_and_issue_urls(self):
        repo = "Org-1/project_v2.test"
        self.call("config", {"repo": repo})
        exe = str(self.root / "CLI tools" / "gh.cmd")
        urls = ["https://example.org/a", "http://example.org/b", "javascript:alert(1)"]
        rows = [{"number": i, "title": "Fix <button>", "url": url} for i, url in enumerate(urls, 1)]
        with patch("shutil.which", return_value=exe) as lookup, patch("subprocess.run") as run:
            if os.name == "nt":
                lookup.side_effect = [None, exe]
            run.return_value.stdout = json.dumps(rows).encode()
            items = self.call("pull", {})["issues"]
        self.assertEqual([v["url"] for v in items], urls[:2] + [""])
        self.assertEqual([c.args[0] for c in lookup.call_args_list], ["gh", "gh.cmd"] if os.name == "nt" else ["gh"])
        self.assertEqual(run.call_args.args, ([exe, "issue", "list", "--json", "number,title,url,state,labels",
                                              "--limit", "20", "--repo", repo],))
        options = run.call_args.kwargs
        self.assertIs(options["shell"], False)
        self.assertEqual(options["timeout"], 10)
        self.assertEqual(options["env"]["GH_PROMPT_DISABLED"], "1")

    def test_reject_non_cli_paths_and_shell_characters(self):
        self.call("config", {"repo": "org/test"})
        with patch("subprocess.run") as run:
            for bad in ("gh.cmd", self.root / "other.cmd", self.root / "gh.bat", self.root / ".." / "gh.cmd",
                        self.root / "bad&path" / "gh.cmd", self.root / "%name%" / "gh.cmd"):
                with patch("shutil.which", return_value=str(bad)):
                    self.assertEqual(self.call("pull", {}, 503)["error"], "gh_unavailable")
            for repo in ("--help/repo", "org/..", "org/a&b", "org/a|b", "org/%name%", "org/a\n"):
                self.call("config", {"repo": repo}, 400)
            run.assert_not_called()

    def jira_pull(self, summary="Review 100% + QA", expected=200):
        response = _reply({"issues": [{"key": "APP-17", "fields": {"summary": summary}}]})
        answer = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        with (patch("socket.getaddrinfo", return_value=[answer]),
              patch("socket.socket"), patch("ssl.create_default_context") as tls):
            sock = tls.return_value.wrap_socket.return_value
            sock.makefile.return_value = response
            result = self.call("pull", {}, expected)
            sent = b"".join(c.args[0] for c in sock.sendall.call_args_list)
        if expected == 200:
            item = result["issues"][0]
            self.assertEqual(item["title"], summary)
            self.assertEqual(item["url"], "https://team.example/jira/browse/APP-17")
        else:
            self.assertEqual(result, {"error": "issue_pull_failed"})
        return sent

    def test_legacy_bearer_basic_and_private_echo_rejection(self):
        legacy = {"provider": "jira", "base_url": "https://team.example/jira", "project": "APP", "api_key": self.key}
        (self.root / "tracker.json").write_bytes(json.dumps(legacy).encode())
        bearer = f"Authorization: Bearer {self.key}\r\n".encode()
        self.assertIn(bearer, self.jira_pull())
        self.assertTrue(self.call("config", {"jira_email": self.email})["has_jira_email"])
        self.assertNotIn("jira_email", self.call("config"))
        sent = self.jira_pull()
        self.assertIn(f"Authorization: Basic {self.basic}\r\n".encode(), sent)
        self.assertNotIn(bearer, sent)
        for secret in (self.email, self.key, self.basic, "Basic " + self.basic, quote(self.basic, safe="")):
            self.jira_pull("x" * 290 + secret, 502)
        self.assertFalse(self.call("config", {"jira_email": ""})["has_jira_email"])
        self.assertIn(bearer, self.jira_pull())
        self.call("config", {"jira_email": self.email})
        changed = self.call("config", {"base_url": "https://other.example"})
        self.assertFalse(changed["has_api_key"] or changed["has_jira_email"])

    def test_jira_rejects_invalid_credentials_before_saving(self):
        self.call("config", {"provider": "jira", "project": "APP", "base_url": "https://team.example"})
        for bad in ("no-at", "a:b@example.org", "a..b@example.org", "a@@example.org", "a@-example.org",
                    "a b@example.org", self.email + "\r\n", "a\x00@example.org", "a\x7f@example.org", []):
            self.call("config", {"jira_email": bad, "api_key": self.key}, 400)
        for bad in ("a\n", "a\rb", "a\x00", "a\x7f", "a\x85"):
            self.call("config", {"jira_email": self.email, "api_key": bad}, 400)
        self.assertFalse(self.call("config")["has_api_key"])


@unittest.skipUnless(NODE, "Node required for module DOM tests")
class InterfaceTests(unittest.TestCase):
    def test_source_editor_failed_read_jira_settings_and_safe_issue_links(self):
        _node(r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
class Element {
  constructor(tag) { this.tag = tag; this.events = {}; this.children = []; this.dataset = {}; this.value = ""; }
  append(...nodes) { this.children.push(...nodes); }
  get firstChild() { return this.children[0]; }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(k, v) { this[k] = v; }
  addEventListener(k, fn) { this.events[k] = fn; }
  all(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.all(tag)]); }
}
const root = new Element("div");
const load = name => import(pathToFileURL(process.argv[2] + "/" + name + "/ui/index.js").href);
const flush = () => new Promise(resolve => setImmediate(resolve));
const click = label => root.all("button").find(n => n.textContent === label).events.click();
globalThis.document = { createElement: tag => new Element(tag) };
const copies = [];
Object.defineProperty(globalThis, "navigator", {value: {clipboard: {writeText: async s => copies.push(s)}}});
const calls = [];
const closeFeed = (await load("info-feed")).mount("nav_tab", root, {
  notifyBadges() {},
  async fetchExt(path) {
    calls.push(path);
    if (path === "read") throw Error("read_state_save_failed");
    return {configured: true, unread: 1, items: [{id: "1", title: "First", read: false}]};
  },
});
await flush();
const editor = root.all("textarea")[0];
const first = "https://News.example/rss?q=a%2Fb+two";
editor.value = first + ", http://example.org/atom";
editor.events.input({inputType: "insertFromPaste"});
assert.equal(editor.value, first + "\nhttp://example.org/atom");
editor.value += "\r\n " + first;
await click("Copy for Settings");
assert.deepEqual(copies, [first + ", http://example.org/atom"]);
assert.equal(editor.value, first + "\nhttp://example.org/atom");
editor.value = "javascript:alert(1)";
await click("Copy for Settings");
assert.equal(copies.length, 1);
assert.deepEqual(calls, ["items"]);
await click("Mark all read");
await flush();
assert.deepEqual(calls, ["items", "read", "items"]);
assert.ok(root.all("p").some(p => !p.hidden && p.textContent.includes("Could not save")));
assert.ok(root.all("span").some(s => s.textContent === "1 unread"));
closeFeed();

const safe = ["https://tracker.example/one%20two", "http://tracker.example:8080/two"];
const urls = [...safe, "javascript:alert(1)", "data:text/html,hi", "//example.org", "https://a@b.example/",
              "https://[", "http:relative", "https://host\nname", null];
const config = {provider: "jira", base_url: "https://tracker.example", project: "APP"};
let saved;
const closeTracker = (await load("issue-tracker")).mount("nav_tab", root, {
  async fetchExt(path, init) {
    if (path === "pull") return {issues: urls.map((url, i) => ({
      number: String(i + 1), url, labels: [], title: "<img src=x>", branch: "fix", prompt: "Review",
    }))};
    if (init) {
      saved = JSON.parse(init.body);
      config.has_api_key = true;
      if ("jira_email" in saved) config.has_jira_email = Boolean(saved.jira_email);
    }
    return config;
  },
});
await flush();
const email = root.all("input").find(i => i.type === "email");
const submit = () => root.all("form")[0].events.submit({preventDefault() {}});
email.value = "Team+reader@Example.org";
await submit();
assert.equal(saved.jira_email, "Team+reader@Example.org");
assert.equal(email.value, "");
await submit();
assert.ok(!("jira_email" in saved));
const clear = root.all("label").find(l => l.firstChild.textContent.startsWith("Clear email")).children[1];
clear.checked = true;
clear.events.change();
await submit();
assert.equal(saved.jira_email, "");
await click("Pull issues");
assert.equal(root.all("article").length, urls.length);
assert.equal(root.all("img").length, 0);
assert.deepEqual(root.all("a").map(a => [a.href, a.target, a.rel]), safe.map(u => [u, "_blank", "noopener noreferrer"]));
closeTracker();
assert.deepEqual(root.children, []);
""")


if __name__ == "__main__":
    unittest.main()
