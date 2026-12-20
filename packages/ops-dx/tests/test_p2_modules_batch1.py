"""Official usage and inbound modules, including real Hub HTTP and inbox settlement."""

import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
import zipfile

from hyperade_hub_gateway.extensions import (
    HubExtensionContext, _OFFICIAL_DIR_SHA256, _finalize_tree_hash, extension_tree_sha256,
)
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_loopback_auth.fs import write_private
from hyperade_ops_dx.ext_cli import check_extension
from hyperade_ops_dx.ext_scanner import scan_extension
from hyperade_protocol import validate_extension_manifest
from hyperade_state_store import events, tasks
from test_modules_catalog import MODULES_DIR, REQUIRED_FILES, ROOT, _call, _load_script, _mount_backend

QUOTA, BOT = "quota-panel", "bot-bridge"
INBOUND = "/api/ext/bot-bridge/inbound"
TOKEN = "ab" * 32
SECRET = "fixture-signing-value"
TG = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
TELEGRAM = {"enabled": True, "provider": "telegram", "secret": SECRET, "allowed_sender_ids": ["42"]}
FEISHU = dict(TELEGRAM, provider="feishu", allowed_sender_ids=["ou_user"])


def _fixture_digest(directory):
    """Hash the actual source bytes for the HTTP fixture, which skips filesystem discovery."""
    files = {}
    for path in directory.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            raw = path.read_bytes()
            files[path.relative_to(directory).as_posix()] = len(raw), hashlib.sha256(raw).digest()
    return _finalize_tree_hash(files)


def _modified_copy(parent, name):
    path = shutil.copytree(MODULES_DIR / name, parent / name)
    doc = path / "README.md"
    doc.write_bytes(b"!" + doc.read_bytes()[1:])  # One byte; manifest and backend unchanged.
    return path


def telegram(text, sender=42):
    return json.dumps({"message": {"from": {"id": sender}, "text": text}}).encode()


def feishu(text, nonce, sender="ou_user", offset=0):
    ts = str(int(time.time()) + offset)
    event = {"sender": {"sender_id": {"open_id": sender}},
             "message": {"message_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)}}
    raw = json.dumps({"event": event}, ensure_ascii=False, indent=1).encode()
    signature = hashlib.sha256(ts.encode() + nonce.encode() + SECRET.encode() + raw).hexdigest()
    return raw, {"X-Lark-Request-Timestamp": ts, "X-Lark-Request-Nonce": nonce, "X-Lark-Signature": signature}


class CatalogTests(unittest.TestCase):
    def test_contract_and_no_intrusive_io_or_dom_sinks(self):
        audit = _load_script("_p2_audit", ROOT / "scripts/audit_compliance.py")
        for name in (QUOTA, BOT):
            path = MODULES_DIR / name
            for rel in REQUIRED_FILES:
                self.assertTrue((path / rel).is_file(), rel)
            self.assertIn(_fixture_digest(path), _OFFICIAL_DIR_SHA256[name])
            manifest = validate_extension_manifest(json.loads((path / "extension.json").read_bytes()))
            self.assertEqual((manifest["id"], manifest["target"], manifest["backend"]), (name, "hub", "backend.py"))
            source = (path / "backend.py").read_text(encoding="utf-8")
            allowed = {"collections", "datetime", "hashlib", "hmac", "json", "os", "pathlib",
                       "re", "stat", "tempfile", "threading", "time"}
            if name == BOT:
                allowed.update({"http.client", "ipaddress", "socket", "ssl"})
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    self.assertTrue(all(alias.name in allowed for alias in node.names))
                if isinstance(node, ast.ImportFrom):
                    self.assertIn(node.module, allowed)
            self.assertNotRegex(source, r"(?i)auth\.json|nodes\.json|loopback\.token|state_.*sqlite|\.claude|\.codex|\.home\(")
            for rel in ("ui/index.js", "ui/style.css"):
                text = (path / rel).read_text(encoding="utf-8")
                self.assertNotRegex(text, r"innerHTML|dangerouslySetInnerHTML|outerHTML|insertAdjacentHTML|document\.write")
                # On the B3-02 base the production accent rule runs only for these source suffixes.
                findings = []
                audit.check_text(Path("packages/web-ui/src") / rel.replace(".js", ".ts"), text, findings)
                self.assertEqual(findings, [])

    def test_scanner_cli_and_catalog(self):
        for name in (QUOTA, BOT):
            for check in (scan_extension, check_extension):
                with self.subTest(module=name, check=check.__name__):
                    report = check(MODULES_DIR / name)
                    self.assertIs(report["ok"], True)
                    if name == BOT:
                        self.assertEqual({(f["severity"], f["code"]) for f in report["findings"]},
                                         {("warning", "network_import")})
                    else:
                        self.assertEqual(report["findings"], [])
        builder = _load_script("_p2_builder", ROOT / "scripts/build_modules.py")
        self.assertEqual(builder.build_modules(MODULES_DIR, check=True),
                         json.loads((MODULES_DIR / "registry.json").read_bytes()))

    def test_core_zip_excludes_optional_modules(self):
        pack = _load_script("_p2_portable", ROOT / "scripts/package_portable.py")
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "portable"
            pack.build_portable(ROOT, out, allow_demo_only=True, archive="zip")
            with zipfile.ZipFile(out / "HyperADE-portable.zip") as archive:
                self.assertIn("manifest.json", archive.namelist())
                self.assertFalse(any("modules" in Path(p).parts for p in archive.namelist()))
        # Windows Lite copies Python packages from packages/ only.
        script = (ROOT / "scripts/package-win.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("$packages = Join-Path $root 'packages'", script)
        self.assertNotRegex(script, r"""(?i)\$root[\\/\s'"]+modules\b""")

    def test_discovery_private_dirs_and_reload(self):
        with (TemporaryDirectory() as tmp, patch.dict(os.environ, HYPERADE_EXT_DIRS=""),
              patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError)):
            hub = Gateway(data_dir=tmp, local_node=UnavailableNode(),
                          ext_dirs=[MODULES_DIR / name for name in (BOT, QUOTA, "webhook-inbox")])
            try:
                self.assertTrue(hub.extensions.accepts_bot_inbound())
                self.assertEqual(len(hub.extensions._contexts), 3)
                for name in (QUOTA, BOT):
                    self.assertIn(extension_tree_sha256(MODULES_DIR / name), _OFFICIAL_DIR_SHA256[name])
                    self.assertEqual(hub.extensions._contexts[name].data_dir, Path(tmp) / "ext-data" / name)
                old = hub.extensions._contexts[BOT]
                self.assertEqual(_call(old, "POST", "config", body=TELEGRAM)[0], 200)
                hub.reload_extensions()
                self.assertTrue(_call(hub.extensions._contexts[BOT], "GET", "config")[2]["has_secret"])
                with self.assertRaises(PermissionError):
                    old.list_inbox()
                hub.toggle_extension(BOT, {"enabled": False})
                self.assertFalse(hub.extensions.accepts_bot_inbound())
            finally:
                hub.close()

    def test_explicit_load_and_normal_repin_never_grant_privileges(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name) / "source"
        bot, quota = (_modified_copy(source, name) for name in (BOT, QUOTA))
        with (patch.dict(os.environ, HYPERADE_EXT_DIRS=""),
              patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError)):
            hub = Gateway(data_dir=Path(tmp.name) / "data", local_node=UnavailableNode(), ext_dirs=[bot, quota])
            self.addCleanup(hub.close)
            store = hub.extensions.policy.store
            self.assertEqual(store.load(), {})
            self.assertFalse(hub.extensions.accepts_bot_inbound())
            for name in (BOT, QUOTA):
                self.assertEqual(hub.extensions._contexts[name].data_dir.parts[-2:], ("ext", name))
                self.assertEqual(hub.extensions.policy.granted_capabilities[name], ())

            digest = extension_tree_sha256(bot)
            enable = {"enabled": True, "confirm_trust_sha256": digest, "accept_warnings": True}
            with self.assertRaises(ValueError):
                hub.toggle_extension(BOT, dict(enable, privileged_grants=digest))
            hub.toggle_extension(BOT, enable)
            self.assertFalse(hub.extensions.accepts_bot_inbound())
            with store.lock():
                state = store.load()
                state[BOT]["privileged_grants"] = digest
                write_private(store.path, json.dumps(state).encode())
            hub.reload_extensions()
            self.assertTrue(hub.extensions.accepts_bot_inbound())
            previous = hub.extensions._contexts[BOT]
            previous.status_counts()

            doc = bot / "README.md"
            doc.write_bytes(b"?" + doc.read_bytes()[1:])
            hub.toggle_extension(BOT, dict(enable, confirm_trust_sha256=extension_tree_sha256(bot)))
            self.assertNotIn("privileged_grants", store.load()[BOT])
            self.assertFalse(hub.extensions.accepts_bot_inbound())
            for ctx in (previous, hub.extensions._contexts[BOT]):
                with self.assertRaises(PermissionError):
                    ctx.status_counts()

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the DOM fixture")
    def test_ui_reminders_masking_and_unmount(self):
        script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.events = {}; this.dataset = {}; }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, fn) { this.events[key] = fn; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  all(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.all(tag)]); }
}
globalThis.document = { createElement: tag => new Element(tag) };
let timer;
globalThis.setInterval = fn => (timer = fn);
globalThis.clearInterval = id => { assert.equal(id, timer); timer = null; };
const root = new Element("div");
const load = name => import(pathToFileURL(process.argv[1] + "/" + name + "/ui/index.js").href);
const flush = () => new Promise(resolve => setImmediate(resolve));
const submit = () => root.all("form")[0].events.submit({preventDefault() {}});
let saved;
const quota = await load("quota-panel");
const unloadUsage = quota.mount("nav_tab", root, {fetchExt: async (path, init) => {
  if (init) return saved = JSON.parse(init.body);
  if (path === "summary") return {groups: [], today: {turns: 0}, week: {turns: 0}, as_of: new Date()};
  return {reset_schedules: [{label: "Review", reset_at: "2030-01-02T03:04:00Z"}]};
}});
await flush();
assert.deepEqual(root.all("dd").slice(0, 3).map(x => x.textContent), [0, "N/A", "N/A"]);
root.all("input")[0].value = "Edited";
timer();
await submit();
assert.deepEqual(saved.reset_schedules, [{label: "Edited", reset_at: "2030-01-02T03:04:00Z"}]);
unloadUsage();
assert.equal(timer, null);
assert.equal(root.children.length, 0);
const bridge = await load("bot-bridge");
const unloadBridge = bridge.mount("nav_tab", root, {fetchExt: async (path, init) => {
  if (path === "audit") return {events: [{at: new Date(), status: 403, command: "denied", provider: "telegram"}]};
  if (init) saved = JSON.parse(init.body);
  return {enabled: false, provider: "telegram", has_secret: true, allowed_sender_ids: ["42"]};
}});
await flush();
assert.equal(root.all("li").length, 1);
const [toggle, secret] = root.all("input");
assert.equal(secret.type, "password");
assert.equal(secret.value, "");
toggle.checked = true;
secret.value = "changed";
await submit();
assert.deepEqual(saved, {enabled:true, provider:"telegram", secret:"changed", allowed_sender_ids:["42"]});
assert.equal(secret.value, "");
unloadBridge();
assert.equal(root.children.length, 0);
"""
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e", script, str(MODULES_DIR)],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class ModuleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_quota_empty_crud_validation_and_confinement(self):
        with (patch("socket.create_connection", side_effect=AssertionError),
              patch("socket.socket.connect", side_effect=AssertionError)):
            ctx = _mount_backend(QUOTA, data_dir=self.root)
            summary = _call(ctx, "GET", "summary")[2]
            self.assertEqual(summary["groups"], [])
            for period in ("today", "week"):
                self.assertEqual(summary[period], {"turns": 0, "duration_ms": None, "success_rate": None})
            self.assertEqual(_call(ctx, "GET", "schedules")[2], {"reset_schedules": []})
            row = {"label": "Weekly", "reset_at": "2030-01-07T12:34:00Z"}
            for saved in (row, dict(row, reset_at="2030-01-08T14:00+08:00")):
                data = {"reset_schedules": [saved]}
                self.assertEqual(_call(ctx, "POST", "schedules", body=data)[2], data)
                ctx = _mount_backend(QUOTA, data_dir=self.root)
                self.assertEqual(_call(ctx, "GET", "schedules")[2], data)
            for bad in (None, [row, row], [dict(row, extra=True)], [dict(row, label=" ")],
                        [dict(row, label="x" * 81)], [dict(row, reset_at="2030-02-30T09:20Z")],
                        [dict(row, reset_at="2030-01-07T12:34")], [dict(row, label=str(i)) for i in range(33)]):
                self.assertEqual(_call(ctx, "POST", "schedules", body={"reset_schedules": bad})[0], 400)
            self.assertEqual(_call(ctx, "POST", "schedules", body=b"x" * 16385)[0], 413)
            duplicate = b'{"reset_schedules":null,"reset_schedules":[]}'
            self.assertEqual(_call(ctx, "POST", "schedules", body=duplicate)[0], 400)
            self.assertEqual(_call(ctx, "GET", "schedules")[2], data)
            self.assertEqual(_call(ctx, "POST", "schedules", body={"reset_schedules": []})[0], 200)
            self.assertEqual(_call(_mount_backend(QUOTA, data_dir=self.root), "GET", "schedules")[2]["reset_schedules"], [])
            self.assertEqual([p.name for p in self.root.iterdir()], ["schedules.json"])
            os.link(self.root / "schedules.json", self.root / "alias")
            self.assertEqual(_call(ctx, "GET", "schedules")[0], 503)
            self.assertEqual(_call(ctx, "POST", "schedules", body=data)[0], 503)

    def test_utc_boundaries_and_unknown_duration(self):
        quota = _load_script("_p2_quota", MODULES_DIR / QUOTA / "backend.py")
        now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        rows = [dict(node_id="local", adapter_id=adapter, duration_ms=ms, state=state,
                     finished_at=now.timestamp() - age) for adapter, ms, state, age in (
                         ("a", 100, "DONE", 43200), ("a", 20, "ABORTED", 43201),
                         ("b", None, "DONE", 216000), ("b", 300, "DONE", 216001), ("a", 50, "DONE", -1))]
        output = quota._summary(rows, now)
        self.assertEqual(output["today"], {"turns": 1, "success_rate": 1, "duration_ms": 100})
        self.assertEqual(output["week"], {"turns": 3, "success_rate": 2 / 3, "duration_ms": None})
        self.assertEqual(output["groups"][0]["week"], {"turns": 2, "success_rate": 0.5, "duration_ms": 120})

    def test_bridge_config_masks_secret_and_blocks_unbound_senders(self):
        ctx = _mount_backend(BOT, data_dir=self.root)
        self.assertEqual(_call(ctx, "GET", "config")[2], {
            "enabled": False, "has_secret": False, "provider": "telegram", "allowed_sender_ids": []})
        for cfg in (dict(TELEGRAM, secret=""), dict(TELEGRAM, allowed_sender_ids=[]), dict(TELEGRAM, enabled=False)):
            self.assertEqual(_call(ctx, "POST", "config", body=cfg)[0], 200)
            self.assertEqual(_call(ctx, "POST", "inbound", body=telegram("/status"), headers=TG)[0], 403)
        for bad in ({"provider": "other"}, {"secret": 42}, {"enabled": 1}, {"url": "x"},
                    {"allowed_sender_ids": [42]}, {"allowed_sender_ids": [""]}, {"allowed_sender_ids": ["a"] * 65}):
            self.assertEqual(_call(ctx, "POST", "config", body=bad)[0], 400)
        for cfg in (TELEGRAM, {"secret": ""}):
            status, _, masked, raw = _call(ctx, "POST", "config", body=cfg)
            self.assertEqual(status, 200)
            self.assertTrue(masked["has_secret"])
            self.assertNotIn(SECRET.encode(), raw)
        ctx = _mount_backend(BOT, data_dir=self.root)
        self.assertEqual(_call(ctx, "GET", "config")[2], masked)
        self.assertNotIn("secret", masked)
        self.assertFalse(_call(ctx, "POST", "config", body={"secret": None})[2]["has_secret"])
        self.assertEqual(_call(ctx, "POST", "inbound", body=telegram("/status"), headers=TG)[0], 403)
        (self.root / "bridge.json").write_bytes(b"{" * 17000)
        self.assertEqual(_call(ctx, "POST", "inbound", body=telegram("/status"), headers=TG)[0], 403)

    def test_feishu_raw_bytes_expiry_replay_and_capacity(self):
        ctx = _mount_backend(BOT, data_dir=self.root)
        ctx.status_counts = lambda: {"nodes": 2}
        self.assertEqual(_call(ctx, "POST", "config", body=FEISHU)[0], 200)

        def send(raw, headers):
            return _call(ctx, "POST", "inbound", body=raw, headers=headers)[0]

        with patch("time.time", return_value=1800000000):
            for offset in (-301, 301):
                self.assertEqual(send(*feishu("/status", "fresh", offset=offset)), 403)
            raw, headers = feishu("/status", "fresh", offset=300)
            self.assertEqual(send(raw, {}), 403)
            self.assertEqual(send(raw + b" ", headers), 403)
            self.assertEqual(send(raw, dict(headers, **{"X-Lark-Signature": "0" * 64})), 403)
            self.assertEqual(send(*feishu("/status", "fresh", sender="ou_other")), 403)
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(lambda _: send(raw, headers), range(2))), [200, 403])
            ctx = _mount_backend(BOT, data_dir=self.root)
            ctx.status_counts = lambda: {"nodes": 2}
            self.assertEqual(send(raw, headers), 403)
            full = {f"{i:064x}": 1800000100 for i in range(1024)}
            (self.root / "replay.json").write_text(json.dumps(full), encoding="utf-8")
            self.assertEqual(send(*feishu("/status", "new")), 403)
        with patch("time.time", return_value=1800000101):
            self.assertEqual(send(*feishu("/status", "new", offset=-300)), 200)


class IngressTests(unittest.TestCase):
    """Exercise the HTTP policy and real B3-02 authority independently of filesystem discovery."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with (patch.dict(os.environ, HYPERADE_EXT_DIRS=""),
              patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError)):
            self.hub = Gateway(data_dir=tmp.name, local_node=UnavailableNode())
        server = GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)
        self.addCleanup(server.server_close)
        self.port = server.server_port
        self.root = Path(tmp.name)
        for name in (QUOTA, BOT):
            self.mount(MODULES_DIR / name)
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

    def mount(self, directory, record=None):
        registry = self.hub.extensions
        manifest = validate_extension_manifest(json.loads((directory / "extension.json").read_bytes()))
        name = manifest["id"]
        registry.policy.catalog[name] = directory, manifest
        registry.policy._bind_capabilities(name, manifest, _fixture_digest(directory), record)
        private = self.root / name
        private.mkdir(mode=0o700, exist_ok=True)
        ctx = HubExtensionContext(name, directory, private, self.hub, registry.policy)
        _load_script("_p2_" + name, directory / "backend.py").register_hub(ctx)
        ctx._activate()
        registry._contexts[name] = ctx
        return ctx

    def http(self, method, path, body=None, headers=None, *, owner=False, expected=200):
        headers = dict(headers or {})
        if owner:
            headers[HEADER_TOKEN] = TOKEN
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body, headers)
            with conn.getresponse() as response:
                data = json.loads(response.read())
                self.assertEqual(response.status, expected, data)
                return data
        finally:
            conn.close()

    def configure(self, cfg=TELEGRAM):
        return self.http("POST", "/api/ext/bot-bridge/config", cfg, owner=True)

    def assert_unprivileged(self, ctx):
        for call in (ctx.usage_turns, ctx.status_counts, ctx.list_inbox,
                     lambda: ctx.resolve_decision("id", "accept"), lambda: ctx._require("webhook.inbound")):
            with self.assertRaises(PermissionError):
                call()
        self.assertFalse(self.hub.extensions.accepts_bot_inbound())
        for owner in (False, True):
            self.http("POST", INBOUND, telegram("/status"), TG, owner=owner, expected=403)

    def test_one_byte_drift_denies_both_same_id_modules(self):
        self.configure()
        bot = self.mount(_modified_copy(self.root / "source", BOT))
        quota = self.mount(_modified_copy(self.root / "source", QUOTA))
        self.assert_unprivileged(bot)
        self.assert_unprivileged(quota)
        self.http("GET", "/api/ext/quota-panel/summary", owner=True, expected=403)

    def test_prefix_drift_and_missing_note_still_return_403(self):
        for tag, mutate in (("case", lambda note: note.replace("usage.read", "Usage.read").replace("inbox.list", "Inbox.list")),
                            ("empty", lambda _note: "")):
            self.hub.extensions.close()
            for ext_id, route in ((QUOTA, "/api/ext/quota-panel/summary"), (BOT, "/api/ext/bot-bridge/audit")):
                path = shutil.copytree(MODULES_DIR / ext_id, self.root / f"drift-{tag}-{ext_id}")
                manifest = path / "extension.json"
                data = json.loads(manifest.read_bytes())
                data["permissions_note"] = mutate(data.get("permissions_note", ""))
                manifest.write_text(json.dumps(data), encoding="utf-8")
                self.mount(path)
                self.http("GET", route, owner=True, expected=403)

    def test_copied_declaration_under_another_id_is_not_authority(self):
        self.hub.extensions.close()
        path = shutil.copytree(MODULES_DIR / BOT, self.root / "copy")
        manifest = path / "extension.json"
        manifest.write_text(json.dumps(dict(json.loads(manifest.read_bytes()), id="copy")), encoding="utf-8")
        self.assert_unprivileged(self.mount(path))
        digest = _fixture_digest(path)
        self.assert_unprivileged(self.mount(path, dict(enabled=True, trusted_sha256=digest, privileged_grants=digest)))
        self.http("POST", "/api/ext/copy/inbound", telegram("/status"), TG, owner=True, expected=403)

    def test_privileged_pin_cannot_follow_a_changed_tree(self):
        path = _modified_copy(self.root / "source", BOT)
        digest = _fixture_digest(path)
        record = dict(enabled=True, trusted_sha256=digest, privileged_grants=digest)
        self.mount(path, record)
        self.configure()
        self.http("POST", INBOUND, telegram("/status"), TG)
        doc = path / "README.md"
        doc.write_bytes(b"?" + doc.read_bytes()[1:])
        record["trusted_sha256"] = _fixture_digest(path)  # Only ordinary trust was renewed.
        self.assert_unprivileged(self.mount(path, record))

    def test_only_active_literal_post_and_never_trust_hub_cookie_as_signature(self):
        self.http("POST", INBOUND, telegram("/status"), TG, expected=403)
        self.configure()
        for method, path in (("GET", INBOUND), ("POST", INBOUND + "/"), ("POST", INBOUND + "?x=1"),
                             ("POST", INBOUND.replace("inbound", "%69nbound")), ("POST", "/" + INBOUND),
                             ("POST", "/api/ext/webhook-inbox/ingest"), ("POST", "/api/ext/bot-bridge/config"),
                             ("GET", "/api/ext/bot-bridge/audit"), ("GET", "/api/ext/quota-panel/summary"),
                             ("GET", "/api/inbox"), ("POST", "/api/inbox/id/resolve")):
            self.http(method, path, headers=TG, expected=401)
        self.http("POST", INBOUND, telegram("/status"), owner=True, expected=403)
        self.http("POST", INBOUND, headers=dict(TG, Origin="https://example.test"), expected=403)
        self.http("POST", INBOUND, headers={**TG, "Content-Length": "32769"}, expected=413)
        for headers in ({}, {"X-Telegram-Bot-Api-Secret-Token": "wrong"},
                        {**TG, "x-telegram-bot-api-secret-token": "conflict"}):
            self.http("POST", INBOUND, telegram("/status"), headers, expected=403)
        self.http("POST", INBOUND, telegram("/status", 43), TG, expected=403)
        self.http("POST", INBOUND, b'{"message":{"from":{"id":0,"id":42},"text":"/status"}}', TG, expected=403)
        self.assertEqual(self.http("POST", INBOUND, telegram("/status"), TG)["nodes"], 1)
        self.hub.extensions.close()
        self.http("POST", INBOUND, headers=TG, expected=403)

    def test_demo_never_accepts_provider_auth(self):
        self.configure()
        self.hub.toggle_demo(True)
        self.http("POST", INBOUND, headers=TG, expected=403)
        self.http("POST", INBOUND, headers=TG, owner=True, expected=409)

    def test_grants_deny_wrong_module_undeclared_capabilities_and_stale_context(self):
        reg = self.hub.extensions
        quota = reg._contexts[QUOTA]
        bridge = reg._contexts[BOT]
        with self.assertRaises(PermissionError):
            quota.resolve_decision("id", "accept")
        with self.assertRaises(PermissionError):
            bridge.usage_turns()
        with self.assertRaises(ValueError):
            bridge.resolve_decision("id", "allow_always")
        path, manifest = reg.policy.catalog[BOT]
        manifest = dict(manifest, permissions_note="status.read")
        reg.policy.catalog[BOT] = path, manifest
        reg.policy._bind_capabilities(BOT, manifest, _fixture_digest(path), None)
        ctx = HubExtensionContext(BOT, path, bridge.data_dir, self.hub, reg.policy)
        ctx.route("POST", "inbound", lambda _: {"ok": True})
        ctx._activate()
        reg._contexts[BOT] = ctx
        with self.assertRaises(PermissionError):
            ctx.status_counts()
        with self.assertRaises(PermissionError):
            bridge.list_inbox()
        self.http("POST", INBOUND, headers=TG, expected=403)

    def test_task_projection_counts_retained_prior_turns_not_lifetime_totals(self):
        now = time.time()
        key = "local", "codex", "private-thread"
        with self.hub.store.transaction() as db:
            def append(kind, turn, ts):
                with patch("hyperade_state_store.tasks.time", return_value=ts):
                    return events.append(db, dict(node_id=key[0], adapter_id=key[1], thread_id=key[2],
                                                  type=kind, payload={"turn_id": turn, "prompt": "private text"}), now=ts)

            append("turn.started", "old", now - 800001)
            seq = append("turn.completed", "old", now - 800000)
            for turn, kind in (("a", "turn.completed"), ("b", "turn.failed")):
                with patch("hyperade_state_store.tasks.time", return_value=now - 1):
                    tasks.start(db, key, {"turn_id": turn}, explicit=True, since=seq)
                append("turn.started", turn, now - 1)
                seq = append(kind, turn, now)
        data = self.http("GET", "/api/ext/quota-panel/summary", owner=True)
        self.assertEqual(data["today"], {"turns": 2, "success_rate": 0.5, "duration_ms": 2000})
        self.assertEqual(data["groups"][0]["week"], data["today"])
        self.assertNotIn("private", json.dumps(data))
        self.configure()
        counts = self.http("POST", INBOUND, telegram("/status"), TG)
        self.assertEqual(counts, {"tasks": 1, "running": 0, "nodes": 1, "online": 0})

    def test_both_providers_commands_filtered_rows_reason_and_audit(self):
        for config in (TELEGRAM, FEISHU):
            name = config["provider"]
            self.configure(config)

            def command(text, nonce, expected=200):
                body, headers = feishu(text, nonce) if name == "feishu" else (telegram(text), TG)
                return self.http("POST", INBOUND, body, headers, expected=expected)

            def pending(suffix, **extra):
                return self.hub.record_decision(
                    source="room", kind="approval", node_id="local", adapter_id="room",
                    thread_id="private-thread", request_id=name + suffix, title="private title",
                    handler=lambda _i, _d, _r, _a: None, **extra)["id"]

            safe, reject = pending("accept"), pending("decline")
            filtered = pending("blocked", filtered=True, summary="private content")
            always = pending("always", options=[{"optionId": "forever", "kind": "allow_always"}])
            self.assertIn("nodes", command("/status", "status"))
            listing = command("/inbox", "inbox")
            self.assertIn({"id": safe, "source": "room", "kind": "approval"}, listing["items"])
            self.assertIn({"filtered": True, "summary": "[Filtered]"}, listing["items"])
            self.assertNotIn("private", json.dumps(listing))
            self.assertNotIn(filtered, json.dumps(listing))
            self.assertEqual(command("/approve " + filtered, "filtered", 403)["error"], "filtered_decision_blocked")
            self.assertEqual(command("/approve " + always, "always", 403)["error"], "permanent_approval_forbidden")
            for i, text in enumerate(("/ask private text", "/run something", "/approve " + safe + " allow_always",
                                      "/approve " + safe + "\n/decline " + reject)):
                self.assertIn("暂不支持自由写指令", command(text, f"bad{i}", 400)["message"])
            self.assertFalse(command("/approve " + safe, "accept")["already_settled"])
            self.assertTrue(command("/approve " + safe, "repeat")["already_settled"])
            self.assertEqual(command("/decline " + reject + " private reason", "decline")["status"], "declined")
            declined = self.hub.list_inbox({"status": "declined"})["items"]
            self.assertEqual(next(r for r in declined if r["id"] == reject)["reason"], "private reason")
        audit = self.http("GET", "/api/ext/bot-bridge/audit", owner=True)["events"]
        self.assertEqual(audit[0]["command"], "decline")
        self.assertTrue(all(row.keys() == {"at", "command", "provider", "status"} for row in audit))
        for text in ("private", SECRET, "ou_user", "/ask"):
            self.assertNotIn(text, json.dumps(audit))

    def test_bot_web_and_mcp_share_one_inflight_claim(self):
        self.configure()
        aid = self.hub.approvals.create({"title": "Review", "summary": "Test only", "risk_level": "low"})["id"]
        row = self.hub.list_inbox({})["items"][0]
        self.assertEqual(row["request_id"], aid)
        item_id = row["id"]
        web_path = f"/api/inbox/{item_id}/resolve"
        mcp_path = f"/api/approvals/external/{aid}/respond"
        bot_decline = telegram("/decline " + item_id)
        entered, release = Event(), Event()
        respond = self.hub.approvals.respond

        def slow(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            return respond(*args)

        with (patch.object(self.hub.approvals, "respond", side_effect=slow) as dispatch,
              ThreadPoolExecutor(max_workers=1) as pool):
            bot = pool.submit(self.http, "POST", INBOUND, telegram("/approve " + item_id), TG)
            try:
                self.assertTrue(entered.wait(3))
                in_progress = {"ok": False, "error": "approval_in_progress", "status": "resolving",
                               "in_progress": True, "already_settled": False}
                web = self.http("POST", web_path, {"decision": "decline"}, owner=True, expected=409)
                self.assertEqual(web, in_progress)
                mcp = self.http("POST", mcp_path, {"decision": "deny"}, owner=True, expected=409)
                self.assertEqual(mcp, in_progress)
                other = self.http("POST", INBOUND, bot_decline, TG, expected=409)
                self.assertEqual(other, {"error": "approval_in_progress"})
            finally:
                release.set()
            self.assertEqual(bot.result()["status"], "accepted")
            settled = {"ok": True, "already_settled": True, "status": "accepted"}
            self.assertEqual(self.http("POST", web_path, {"decision": "decline"}, owner=True), settled)
            mcp = self.http("POST", mcp_path, {"decision": "deny"}, owner=True, expected=409)
            self.assertEqual(mcp["error"], "approval_already_resolved")
            self.assertEqual(self.http("POST", INBOUND, bot_decline, TG), settled)
            dispatch.assert_called_once_with(aid, "approve")
        self.assertEqual(self.hub.approvals.get(aid)["status"], "approved")
        self.assertEqual(self.hub.list_inbox({})["pending_count"], 0)


if __name__ == "__main__":
    unittest.main()
