"""Batch two: real extension dispatch, fake providers, no browser or credentials."""

import ast
from io import BytesIO
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from hyperade_git_ops.worktree import _task
from hyperade_ops_dx.ext_cli import check_extension
from hyperade_ops_dx.ext_scanner import scan_extension
from hyperade_protocol import validate_extension_manifest
from test_modules_catalog import MODULES_DIR, REQUIRED_FILES, ROOT, _call, _load_script, _mount_backend

PICKER, TRACKER, VM = "design-picker", "issue-tracker", "cloud-vm-recipes"
BATCH = (PICKER, TRACKER, VM)
NODE = shutil.which("node")
KEY = "fixture-key-73"
GITLAB = {"provider": "gitlab", "project": "org/demo", "base_url": "https://issues.example:8443", "api_key": KEY}
CAPTURE = {
    "tagName": "BUTTON", "selector": "main > button:nth-child(1)",
    "styles": {"color": "rgb(1, 2, 3)", "backgroundColor": "transparent", "fontSize": "14px",
               "padding": "4px 8px", "borderRadius": "6px"},
    "boundingRect": {"x": -2.5, "y": 1, "width": 20, "height": 12},
    "textPreview": "Save",
}


def _node(script):
    result = subprocess.run([NODE, "--input-type=module", "-", str(MODULES_DIR)], input=script,
                            capture_output=True, encoding="utf-8", timeout=15)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout


class ContractTests(unittest.TestCase):
    def test_schema_stdlib_and_ui_rules(self):
        audit = _load_script("_batch2_audit", ROOT / "scripts/audit_compliance.py")
        for name in BATCH:
            folder = MODULES_DIR / name
            with self.subTest(name=name):
                self.assertEqual(sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()),
                                 sorted(REQUIRED_FILES))
                manifest = validate_extension_manifest(json.loads((folder / "extension.json").read_bytes()))
                self.assertEqual((manifest["schema"], manifest["id"], manifest["target"]), (1, name, "hub"))
                self.assertEqual([s["kind"] for s in manifest["ui"]["slots"]], ["nav_tab"])
                source = (folder / "backend.py").read_text(encoding="utf-8")
                found = set()
                for node in ast.walk(ast.parse(source, feature_version=(3, 10))):
                    if isinstance(node, ast.Import):
                        found.update(a.name.split(".")[0] for a in node.names)
                    if isinstance(node, ast.ImportFrom):
                        self.assertFalse(node.level)
                        found.add(node.module.split(".")[0])
                self.assertLessEqual(found, sys.stdlib_module_names)
                if name != TRACKER:
                    self.assertFalse(found & {"http", "socket", "subprocess", "urllib", "os", "pathlib"})
                self.assertNotRegex(source, r"(?i)auth\.json|nodes\.json|loopback\.token|state_.*sqlite|\.claude|\.codex|\.home\(")
                for rel in ("ui/index.js", "ui/style.css"):
                    code = (folder / rel).read_text(encoding="utf-8")
                    self.assertNotRegex(code, r"innerHTML|dangerouslySetInnerHTML|outerHTML|insertAdjacentHTML|document\.write")
                    findings = []
                    audit.check_text(Path("packages/web-ui/src") / rel.replace(".js", ".ts"), code, findings)
                    self.assertEqual(findings, [])

    def test_scanner_and_cli(self):
        for name in BATCH:
            for check in (scan_extension, check_extension):
                with self.subTest(name=name, check=check.__name__):
                    report = check(MODULES_DIR / name)
                    self.assertTrue(report["ok"], report["findings"])
                    for finding in report["findings"]:
                        self.assertEqual((name, finding["severity"], finding["code"]),
                                         (TRACKER, "warning", "network_import"))

    @unittest.skipUnless(NODE, "Node required for module syntax checks")
    def test_javascript_syntax(self):
        for name in BATCH:
            result = subprocess.run([NODE, "--input-type=module", "--check"],
                                    input=(MODULES_DIR / name / "ui/index.js").read_bytes(),
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_core_zip_excludes_modules_and_tests(self):
        pack = _load_script("_batch2_portable", ROOT / "scripts/package_portable.py")
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "portable"
            pack.build_portable(ROOT, out, allow_demo_only=True, archive="zip")
            with zipfile.ZipFile(out / "HyperADE-portable.zip") as archive:
                names = archive.namelist()
                self.assertIn("manifest.json", names)
                self.assertFalse(any("modules" in Path(p).parts or p.endswith("test_p2_modules_batch2.py")
                                     for p in names))
        script = (ROOT / "scripts/package-win.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$packages = Join-Path $root 'packages'", script)
        self.assertNotRegex(script, r"""(?i)\$root[\\/\s'"]+modules\b""")


class DesignPickerTests(unittest.TestCase):
    def setUp(self):
        self.ctx = _mount_backend(PICKER)
        self.addCleanup(self.ctx._close)
        self.source = _call(self.ctx, "GET", "bookmarklet")[2]["bookmarklet"]

    def test_bookmarklet_size_and_offline_boundary(self):
        self.assertTrue(self.source.startswith("javascript:"))
        self.assertLess(len(self.source.encode()), 4096)
        self.assertNotRegex(self.source, r"(?i)document\.cookie|localStorage|\.value\b|fetch\(|XMLHttpRequest|sendBeacon|innerHTML")
        for fragment in (":hover", "getComputedStyle", "getBoundingClientRect", "input", "textPreview"):
            self.assertIn(fragment, self.source)

    @unittest.skipUnless(NODE, "Node required for picker fixture")
    def test_generated_picker_selects_once_and_skips_inputs_before_reading(self):
        script = r"""
import assert from "node:assert/strict";
const listeners = new Map();
globalThis.document = {
  addEventListener(k, fn) { listeners.set(k, fn); },
  removeEventListener(k, fn) { assert.equal(listeners.get(k), fn); listeners.delete(k); },
};
globalThis.alert = () => {};
let captured, styles = 0;
globalThis.prompt = (_, text) => { captured = JSON.parse(text); };
globalThis.getComputedStyle = () => { styles++; return {color: "red", fontSize: "12px"}; };
function start() {
""" + self.source + r"""
}
const pick = target => {
  start();
  listeners.get("click")({isTrusted: true, target, preventDefault() {}, stopImmediatePropagation() {}});
  assert.equal(listeners.size, 0);
};
const blocked = {matches: () => true, closest: query => query.includes("input"),
  get innerText() { throw Error("read a form field"); }};
pick(blocked);
pick({matches: () => true, closest: () => null, querySelector: () => true});
assert.equal(styles, 0);
assert.equal(captured, undefined);
start();
listeners.get("keydown")({key: "Escape"});
assert.equal(listeners.size, 0);
pick({matches: () => true, closest: () => null, querySelector: () => null, localName: "button",
      tagName: "BUTTON", innerText: "Save ".repeat(100),
      getBoundingClientRect: () => ({x: 1, y: 2, width: 80, height: 24})});
assert.equal(captured.textPreview.length, 200);
assert.equal(captured.styles.color, "red");
console.log(JSON.stringify(captured));
"""
        item = json.loads(_node(script))
        self.assertEqual(_call(self.ctx, "POST", "capture", body=item)[0], 200)
        self.assertEqual(_call(self.ctx, "GET", "captures")[2]["captures"], [item])

    def test_raw_byte_limit_eviction_and_clear(self):
        body = json.dumps(dict(CAPTURE, textPreview="✓"), ensure_ascii=False).encode().ljust(16384)
        self.assertEqual(_call(self.ctx, "POST", "capture", body=body)[0], 200)
        self.assertEqual(_call(self.ctx, "POST", "capture", body=body + b" ")[0], 413)
        for i in range(51):
            self.assertEqual(_call(self.ctx, "POST", "capture", body=dict(CAPTURE, textPreview=str(i)))[0], 200)
        items = _call(self.ctx, "GET", "captures")[2]["captures"]
        self.assertEqual([v["textPreview"] for v in items], [str(i) for i in range(50, 0, -1)])
        self.assertEqual(_call(self.ctx, "POST", "captures/clear")[2]["count"], 0)
        self.assertEqual(_call(self.ctx, "GET", "captures")[2]["captures"], [])

    def test_sensitive_or_invalid_capture_never_retained(self):
        for patch_data in (
            {"cookie": KEY}, {"password": KEY}, {"localStorage": {"id": KEY}}, {"tagName": "input"},
            {"selector": 'input[type="password"]'}, {"selector": "#password"}, {"tagName": "textarea"},
            {"styles": {"color": {"value": KEY}}}, {"styles": {"backgroundImage": "url(https://example.org)"}},
            {"styles": {"cookie": KEY}}, {"textPreview": "Password: " + KEY}, {"textPreview": "Cookie: sid=" + KEY},
            {"textPreview": "Bearer " + KEY}, {"textPreview": "pref=" + KEY + "; other=1"},
            {"textPreview": "x" * 201}, {"textPreview": "\ud800"},
            {"boundingRect": dict(CAPTURE["boundingRect"], height=-1)},
            {"boundingRect": dict(CAPTURE["boundingRect"], x=float("inf"))},
            {"boundingRect": dict(CAPTURE["boundingRect"], width=True)},
        ):
            status, _, _, raw = _call(self.ctx, "POST", "capture", body={**CAPTURE, **patch_data})
            self.assertEqual(status, 400)
            self.assertNotIn(KEY.encode(), raw)
        duplicate = '{"tagName":"INPUT",' + json.dumps(CAPTURE)[1:]
        for bad in ([], "{}", duplicate, b"\xff"):
            self.assertEqual(_call(self.ctx, "POST", "capture", body=bad)[0], 400)
        self.assertEqual(_call(self.ctx, "GET", "captures")[2]["captures"], [])


def _answer(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return family, socket.SOCK_STREAM, 6, "", (address, 8443)


class IssueTrackerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = _mount_backend(TRACKER, data_dir=self.root)
        self.addCleanup(self.ctx._close)

    def config(self, data=None, expected=200):
        status, _, result, raw = _call(self.ctx, "POST" if data is not None else "GET", "config", body=data)
        self.assertEqual(status, expected, result)
        self.assertNotIn(KEY.encode(), raw)
        self.assertNotIn("api_key", result)
        return result

    def pull(self, expected=200):
        status, _, result, raw = _call(self.ctx, "POST", "pull", body={})
        self.assertEqual(status, expected, result)
        self.assertNotIn(KEY.encode(), raw)
        return result

    def test_private_settings_mask_retain_clear_and_bind_to_origin(self):
        with (patch("socket.getaddrinfo", side_effect=AssertionError), patch("subprocess.run", side_effect=AssertionError)):
            self.assertFalse(self.config()["allow_loopback"])
            self.assertTrue(self.config(GITLAB)["has_api_key"])
            other = _mount_backend(TRACKER, data_dir=self.root)
            self.addCleanup(other._close)
            self.assertEqual(_call(other, "GET", "config")[2], self.config())
            self.assertTrue(self.config({"api_key": "", "base_url": "https://ISSUES.example:8443/team"})["has_api_key"])
            self.assertTrue(self.config({"project": "other"})["has_api_key"])
            self.assertFalse(self.config({"api_key": None})["has_api_key"])
            self.assertTrue(self.config(GITLAB)["has_api_key"])
            self.assertFalse(self.config({"base_url": "https://elsewhere.example:8443", "api_key": ""})["has_api_key"])
            self.assertTrue(self.config(GITLAB)["has_api_key"])
            self.assertFalse(self.config({"base_url": "https://issues.example"})["has_api_key"])
            self.assertTrue(self.config({"api_key": KEY})["has_api_key"])
            self.assertTrue(self.config({"base_url": "https://issues.example:443/"})["has_api_key"])
            self.assertFalse(self.config({"provider": "linear"})["has_api_key"])
            self.assertEqual([p.name for p in self.root.iterdir()], ["tracker.json"])
            self.assertNotIn(KEY.encode(), (self.root / "tracker.json").read_bytes())
            os.link(self.root / "tracker.json", self.root / "alias")
            self.config(expected=503)
            self.config(GITLAB, 503)
            self.pull(503)

    def test_invalid_config_and_unconfigured_pull(self):
        with patch("shutil.which", side_effect=AssertionError):
            self.pull(400)
            for repo in ("--help/repo", "owner/../repo", "x", "a/b/c", "a/.", "a/--help", "a/b;ls", "a/b\n", "a/ b"):
                self.config({"repo": repo}, 400)
        self.config(GITLAB)
        for change in ({"api_key": []}, {"api_key": "a\r\nX: spoof"}, {"project": "../escape"},
                       {"allow_loopback": "true"}, {"provider": "ftp"}, {"path": "/"}, "[]",
                       '{"provider":"gitlab","provider":"jira"}'):
            self.config(change, 400)
        self.config(b" " * 16385, 413)
        for url in ("http://issues.example", "https://user@issues.example", "https://host?key",
                    "https://host/#", "https://host:/", "https://[::1]junk/", "https://host/../x",
                    "https://host/%2f", "https://a\\b", "https://localhost", "https://[::1]",
                    "https://127.0.0.1", "https://10.0.0.1", "https://[fc00::1]", "https://224.0.0.1"):
            self.config({"base_url": url}, 400)
        self.assertTrue(self.config()["has_api_key"])
        self.assertEqual(_call(self.ctx, "POST", "pull", body={"base_url": "https://other.test"})[0], 400)

    def test_gh_exact_read_only_argv_timeout_and_branch(self):
        self.config({"repo": "org/demo"})
        with patch("shutil.which", return_value=None), patch("subprocess.run", side_effect=AssertionError):
            self.assertEqual(self.pull(503)["error"], "gh_unavailable")
        exe = str(self.root / "gh.exe")
        row = {"number": 17, "url": "https://github.com/org/demo/issues/17",
               "title": "Fix <button>", "state": "OPEN", "labels": [{"name": "ui"}]}
        with patch("shutil.which", return_value=exe), patch("subprocess.run") as run:
            run.return_value.stdout = json.dumps([row] * 21).encode()
            issues = self.pull()["issues"]
            self.assertEqual(len(issues), 20)
            self.assertEqual(run.call_args.args, ([exe, "issue", "list", "--json", "number,title,url,state,labels",
                                                  "--limit", "20", "--repo", "org/demo"],))
            options = run.call_args.kwargs
            self.assertIs(options["shell"], False)
            self.assertEqual(options["timeout"], 10)
            self.assertEqual(options["env"]["GH_TELEMETRY"], "0")
            item = issues[0]
            self.assertEqual(_task(item["task_id"]), "issue-17")
            self.assertEqual(item["branch"], "hyperade/issue-17")
            self.assertEqual(json.loads(item["prompt"].split("\n", 1)[1])["issue"]["labels"], ["ui"])
            for number in ("../escape", "bad/key", "1\n", True, "1" * 50):
                run.return_value.stdout = json.dumps([dict(row, number=number)]).encode()
                self.pull(502)
            run.side_effect = subprocess.TimeoutExpired(KEY, 10)
            self.pull(502)

    def test_all_dns_answers_must_be_public_even_with_loopback_opt_in(self):
        self.config(dict(GITLAB, allow_loopback=True))
        with patch("socket.socket", side_effect=AssertionError):
            for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "0.0.0.0", "192.168.1.1",
                       "100.64.0.1", "240.0.0.1", "224.0.0.1", "192.0.2.1", "::", "::1", "fe80::1",
                       "fc00::1", "ff02::1", "2001:db8::1", "2002:7f00:1::", "::ffff:127.0.0.1"):
                with self.subTest(ip=ip), patch("socket.getaddrinfo", return_value=[_answer("8.8.8.8"), _answer(ip)]):
                    self.assertEqual(self.pull(502)["error"], "endpoint_or_redirect_blocked")
        self.config({"base_url": "https://127.0.0.1:8443", "allow_loopback": True})
        self.exchange([], ip="127.0.0.1", host="127.0.0.1")
        self.config({"base_url": "https://10.0.0.1", "allow_loopback": True}, 400)

    def exchange(self, data, *, expected=200, status=200, ip="8.8.8.8", host="issues.example", port=8443):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        response = (f"HTTP/1.1 {status} Response\r\nContent-Length: {len(raw)}\r\n"
                    f"Location: https://redirect.example/{KEY}\r\n\r\n").encode() + raw
        with (patch.dict(os.environ, HTTPS_PROXY="http://proxy.invalid"),
              patch("socket.getaddrinfo", return_value=[_answer(ip)]) as dns,
              patch("socket.socket") as factory, patch("ssl.create_default_context") as tls):
            wrapped = tls.return_value.wrap_socket
            wrapped.return_value.makefile.return_value = BytesIO(response)
            result = self.pull(expected)
            dns.assert_called_once_with(host, port, type=socket.SOCK_STREAM)
            sock = factory.return_value.__enter__.return_value
            sock.settimeout.assert_called_once_with(10)
            sock.connect.assert_called_once_with((ip, port))
            wrapped.assert_called_once_with(sock, server_hostname=host)
            sent = b"".join(c.args[0] for c in wrapped.return_value.sendall.call_args_list)
            authority = host if port == 443 else f"{host}:{port}"
            self.assertIn(f"Host: {authority}\r\n".encode(), sent)
            return result, sent

    def test_pinned_tls_provider_templates_and_prompts(self):
        self.config(GITLAB)
        data, request = self.exchange([{"iid": 7, "title": "Investigate", "labels": ["triage"]}])
        self.assertIn(b"GET /api/v4/projects/org%2Fdemo/issues?", request)
        self.assertIn(b"PRIVATE-TOKEN: " + KEY.encode(), request)
        self.assertEqual(data["issues"][0]["branch"], "hyperade/issue-7")

        self.config({"provider": "jira", "project": "SDK", "api_key": "jira-fixture"})
        data, request = self.exchange({"issues": [{"key": "SDK-8", "fields": {"summary": "Review",
                                        "status": {"name": "To Do"}, "labels": ["test"]}}]}, ip="2606:4700:4700::1111")
        self.assertIn(b"GET /rest/api/3/search/jql?", request)
        self.assertIn(b"Authorization: Bearer jira-fixture", request)
        self.assertEqual(_task(data["issues"][0]["task_id"]), "issue-sdk-8")
        self.assertEqual(data["issues"][0]["state"], "To Do")

        self.config({"provider": "linear", "project": "Release Notes"})
        _, request = self.exchange({"issues": []})
        self.assertIn(b"GET /issues?project=Release+Notes&limit=20", request)
        self.config({"base_url": "https://api.linear.app", "api_key": KEY})
        row = {"identifier": "REL-9", "title": "Check", "state": {"name": "New"}, "labels": {"nodes": []}}
        data, request = self.exchange({"data": {"issues": {"nodes": [row]}}}, host="api.linear.app", port=443)
        self.assertIn(b"POST /graphql ", request)
        self.assertIn(b"Authorization: " + KEY.encode(), request)
        self.assertEqual(json.loads(request.split(b"\r\n\r\n")[1])["variables"], {"project": "Release Notes"})
        self.assertEqual(_task(data["issues"][0]["task_id"]), "issue-rel-9")

    def test_redirect_errors_oversize_and_echoed_secrets_fail_closed(self):
        self.config(GITLAB)
        for code in (301, 302, 307, 308, 401, 500):
            result, _ = self.exchange({"message": KEY}, status=code, expected=502)
            self.assertEqual(set(result), {"error"})
        self.exchange(b"[]" + b" " * (256 << 10), expected=502)
        self.exchange([{"iid": 1, "title": KEY}], expected=502)
        self.exchange([{"iid": 1, "title": "ok", "labels": [KEY.replace("-", "%2d")]}], expected=502)
        with patch("socket.getaddrinfo", side_effect=OSError(KEY)):
            self.pull(502)


class RecipeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = _mount_backend(VM, data_dir=self.root)
        self.addCleanup(self.ctx._close)

    def test_offline_cards_shell_quoting_and_real_worker_parser(self):
        worker = _load_script("_recipe_worker", ROOT / "packages/ephemeral-worker/hyperade_ephemeral_worker/worker.py")
        params = {"hub_url": "https://example.org:443/hub/", "gpu": "Ada's $(id); x", "region": "eu'west",
                  "invite_token": "<INVITE_TOKEN>"}
        with (patch("socket.getaddrinfo", side_effect=AssertionError),
              patch("socket.socket", side_effect=AssertionError), patch("subprocess.run", side_effect=AssertionError)):
            templates = _call(self.ctx, "GET", "recipes")[2]["recipes"]
            self.assertEqual([r["name"] for r in templates], ["RunPod", "Vast.ai", "Lambda"])
            cards = _call(self.ctx, "POST", "render", body=params)[2]["recipes"]
            self.assertEqual(len(cards), 3)
            for template, card in zip(templates, cards):
                self.assertEqual(card["steps"], template["steps"])
                self.assertGreaterEqual(len(card["steps"]), 3)
                single = _call(self.ctx, "POST", "render", body=dict(params, provider=card["provider"]))[2]
                self.assertEqual(single["recipes"], [card])
                command = card["command"]
                self.assertEqual(len(command.splitlines()), 1)
                self.assertIn("'\"'\"'", command)
                args = shlex.split(command)
                self.assertIn("getpass.getpass", args[args.index("-c") + 1])
                with patch.object(sys, "argv", args[args.index("worker.py"):]), patch.object(worker, "Worker") as fake:
                    worker.main()
                    kwargs = fake.call_args.kwargs
                    self.assertEqual(kwargs["provider"], card["name"] + " / Ada's $(id); x / eu'west")
                    self.assertEqual(kwargs["endpoint_url"], "https://example.org:443/hub")
                    self.assertEqual(kwargs["invite_token"], "<INVITE_TOKEN>")
                    self.assertEqual(kwargs["hub_public_key"], "<HUB_PUBLIC_KEY>")
                    self.assertEqual(kwargs["hub_node_id"], "<HUB_NODE_ID>")
                    self.assertFalse(kwargs["allow_commands"])
        self.assertFalse(list(self.root.iterdir()))

    def test_rejects_real_token_shapes_controls_and_invalid_urls(self):
        candidate = "ab" * 32
        for bad in (
            {"provider": "unknown"}, {"invite_token": candidate}, {"invite_token": KEY}, {"gpu": "a\r\nb"},
            {"region": "x\u2028y"}, {"gpu": "a\x00b"}, {"region": "a\x7fb"}, {"gpu": "a" * 65}, {"gpu": []},
            {"hub_url": "http://example.org"}, {"hub_url": "https://user@example.org"},
            {"hub_url": "https://example.org/../"}, {"hub_url": "https://example.org\n"},
            {"hub_url": "https://example.org:65536"}, {"hub_url": "https://example.org?token=" + candidate},
            {"gpu": candidate}, {"region": candidate.upper()},
            {"hub_url": "https://example.org/p/" + candidate}, {"hub_url": "https://example.org/" + candidate + "/x"},
        ):
            status, _, _, raw = _call(self.ctx, "POST", "render", body={"hub_url": "https://hub.example", **bad})
            self.assertEqual(status, 400)
            self.assertNotIn(candidate.encode(), raw)
            self.assertNotIn(KEY.encode(), raw)
        self.assertEqual(_call(self.ctx, "POST", "render", body=b"x" * 4097)[0], 413)
        self.assertFalse(list(self.root.iterdir()))


@unittest.skipUnless(NODE, "Node required for DOM fixture")
class InterfaceTests(unittest.TestCase):
    def test_import_pull_copy_and_render_without_browser(self):
        _node(r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
class Element {
  constructor(tag) { this.tag = tag; this.events = {}; this.children = []; this.value = ""; this.disabled = false; }
  append(...nodes) { this.children.push(...nodes); }
  get firstChild() { return this.children[0]; }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(k, v) { this[k] = v; }
  addEventListener(k, fn) { this.events[k] = fn; }
  all(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.all(tag)]); }
}
globalThis.document = {createElement: tag => new Element(tag)};
globalThis.window = {confirm: () => true};
let copied;
Object.defineProperty(globalThis, "navigator", {value: {clipboard: {writeText: async v => { copied = v; }}}});
const root = new Element("div");
const load = name => import(pathToFileURL(process.argv[2] + "/" + name + "/ui/index.js").href);
const flush = () => new Promise(resolve => setImmediate(resolve));
const submit = () => root.all("form")[0].events.submit({preventDefault() {}});
const click = label => root.all("button").find(el => el.textContent === label).events.click();
let captures = [];
const closeDesign = (await load("design-picker")).mount("nav_tab", root, {fetchExt: async (path, init) => {
  if (path === "bookmarklet") return {bookmarklet: "javascript:void(0)"};
  if (path === "capture") captures.push(JSON.parse(init.body));
  if (path === "captures/clear") captures = [];
  return {captures};
}});
await flush();
await click("Copy bookmarklet");
assert.equal(copied, "javascript:void(0)");
root.all("textarea")[0].value = JSON.stringify({tagName: "DIV", selector: ".test", styles: {color: "red"},
  boundingRect: {width: 4, height: 2}, textPreview: "<img onerror=bad>"});
await submit();
await click("Copy for Commander");
assert.ok(copied.includes("<img onerror=bad>"));
assert.equal(root.all("img").length, 0);
await click("Clear all");
assert.equal(captures.length, 0);
closeDesign();

let saved;
const config = {provider: "gitlab", project: "test", repo: "", base_url: "https://gitlab.example", has_api_key: true};
const closeTracker = (await load("issue-tracker")).mount("nav_tab", root, {fetchExt: async (path, init) => {
  if (path === "pull") return {issues: [{number: "5", title: "Fix", labels: [], branch: "hyperade/issue-5", prompt: "plan"}]};
  if (init) saved = JSON.parse(init.body);
  return config;
}});
await flush();
const secret = root.all("input").find(n => n.type === "password");
assert.equal(secret.value, "");
secret.value = "new-fixture";
await submit();
assert.equal(secret.value, "");
assert.equal(saved.api_key, "new-fixture");
await click("Pull issues");
await click("Copy for Commander");
assert.equal(copied, "plan");
closeTracker();

const closeVM = (await load("cloud-vm-recipes")).mount("nav_tab", root, {fetchExt: async (path, init) => {
  if (init) saved = JSON.parse(init.body);
  return {recipes: [{name: "RunPod", steps: ["Check"], command: init && "worker.py"}]};
}});
await flush();
root.all("input")[0].value = "https://hub.example";
await submit();
assert.equal(saved.invite_token, "<INVITE_TOKEN>");
await click("Copy command");
assert.equal(copied, "worker.py");
closeVM();
assert.deepEqual(root.children, []);
""")


if __name__ == "__main__":
    unittest.main()
