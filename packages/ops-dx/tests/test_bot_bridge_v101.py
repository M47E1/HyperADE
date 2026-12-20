"""Bot Bridge callbacks, private replies and DOM. No live provider or Hub required."""

from contextlib import ExitStack
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[3] / "modules" / "bot-bridge"
SPEC = spec_from_file_location("_bot_bridge_v101", MODULE / "backend.py")
bridge = module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)

NOW = 1800000000
SECRET, BOT, TENANT = "fixture-hook", "42:fixture_bot", "fixture-tenant"
TG = {"enabled": True, "provider": "telegram", "secret": SECRET, "allowed_sender_ids": ["42"]}
FS = dict(TG, provider="feishu", allowed_sender_ids=["ou_fixture"])
COUNTS = {"tasks": 1, "running": 0, "nodes": 1, "online": 0}


def signed(data, nonce, offset=0):
    body = json.dumps(data, ensure_ascii=False, indent=1).encode()
    ts = str(NOW + offset)
    signature = hashlib.sha256((ts + nonce + SECRET).encode() + body).hexdigest()
    return body, {"x-lark-request-timestamp": ts, "x-lark-request-nonce": nonce, "x-lark-signature": signature}


def answer(ip):
    return (2, 1, 6, "", (ip, 443))


class BridgeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        self.root = Path(enter(TemporaryDirectory()))
        enter(patch.object(bridge.time, "time", return_value=NOW))
        # Block real resolution, TCP and TLS even if a test takes the wrong branch.
        self.net = enter(patch.object(bridge, "socket"))
        self.net.getaddrinfo.return_value = [answer("1.1.1.1"), answer("8.8.8.8")]
        self.tcp = self.net.socket.return_value.__enter__.return_value
        self.ssl = enter(patch.object(bridge, "ssl"))
        self.context = self.ssl.SSLContext.return_value
        self.https = enter(patch.object(bridge, "HTTPSConnection"))
        self.conn = self.https.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"ok":true}'
        self.routes = {}
        self.ctx = SimpleNamespace(data_dir=self.root, on_close=self.addCleanup,
                                   route=lambda method, name, fn: self.routes.update({(method, name): fn}),
                                   status_counts=Mock(return_value=COUNTS), resolve_decision=Mock(),
                                   list_inbox=Mock())
        bridge.register_hub(self.ctx)

    def call(self, name, data=None, headers=None):
        method = "GET" if data is None else "POST"
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        req = SimpleNamespace(body=body, method=method, headers=headers or {})
        result = self.routes[method, name](req)
        return (200, result) if isinstance(result, dict) else result

    def configure(self, **patch):
        status, data = self.call("config", patch)
        self.assertEqual(status, 200)
        self.assertMasked(data)
        return data

    def assertMasked(self, data):
        for private in (SECRET, BOT, TENANT):
            self.assertNotIn(private, json.dumps(data))

    def telegram(self, text="/status", sender=42, secret=SECRET):
        msg = {"from": {"id": sender}, "chat": {"id": -123}, "text": text}
        return self.call("inbound", {"message": msg}, {"x-telegram-bot-api-secret-token": secret})

    def feishu(self, nonce, sender="ou_fixture", text="/status"):
        event = {"sender": {"sender_id": {"open_id": sender}},
                 "message": {"chat_id": "oc_group", "content": json.dumps({"text": text})}}
        return self.call("inbound", *signed({"event": event}, nonce))

    def audit(self):
        events = self.call("audit")[1]["events"]
        self.assertMasked(events)
        return events

    def test_config_legacy_shape_opt_in_keep_clear_and_reload(self):
        self.assertEqual(self.call("config")[1], {"enabled": False, "provider": "telegram",
                                                  "has_secret": False, "allowed_sender_ids": []})
        self.configure(**TG)
        self.assertNotIn("outbound_enabled", self.call("config")[1])
        saved = self.configure(telegram_bot_token=BOT, feishu_tenant_access_token=TENANT)
        self.assertFalse(saved["outbound_enabled"])
        self.assertTrue(saved["has_telegram_bot_token"] and saved["has_feishu_tenant_access_token"])
        self.assertEqual(saved, self.configure(secret="", telegram_bot_token="", feishu_tenant_access_token=""))
        bridge.register_hub(self.ctx)
        self.assertEqual(self.call("config")[1], saved)
        self.configure(outbound_enabled=True)
        self.assertFalse(self.configure(provider="feishu")["outbound_enabled"])
        cleared = self.configure(secret=None, telegram_bot_token=None, feishu_tenant_access_token=None)
        self.assertFalse(any(value for key, value in cleared.items() if key.startswith("has_")))
        self.assertMasked((self.root / "bridge.json").read_text(encoding="utf-8"))

    def test_config_rejects_unsafe_destinations_and_credentials_atomically(self):
        saved = self.configure(**FS, feishu_tenant_access_token=TENANT)
        for patch_data in ({"outbound_enabled": 1}, {"outbound_enabled": "true"}, {"url": "https://example.org"},
                           {"feishu_host": "open.feishu.cn.example.org"}, {"feishu_host": "127.0.0.1"},
                           {"feishu_host": "open.larksuite.com"}, {"allowed_sender_ids": [TENANT]},
                           {"telegram_bot_token": BOT + "/extra"}, {"telegram_bot_token": 1},
                           {"feishu_tenant_access_token": TENANT + "\r\nInjected: 1"}):
            status, result = self.call("config", patch_data)
            self.assertEqual(status, 400)
            self.assertMasked(result)
        self.assertEqual(self.call("config")[1], saved)
        self.net.getaddrinfo.assert_not_called()

    def test_signed_challenge_preserves_text_never_runs_a_command_or_replies(self):
        self.configure(**FS, outbound_enabled=True, feishu_tenant_access_token=TENANT)
        for i, value in enumerate((" /approve item ", "飞书 <&> + 日本語", "a" * 256)):
            packet = signed({"type": "url_verification", "challenge": value, "token": "ignore"}, f"c{i}")
            self.assertEqual(self.call("inbound", *packet), (200, {"challenge": value}))
            self.assertEqual(self.feishu(f"c{i}")[0], 403)
        bridge.register_hub(self.ctx)
        self.assertEqual(self.call("inbound", *packet)[0], 403)
        self.ctx.resolve_decision.assert_not_called()
        self.ctx.status_counts.assert_not_called()
        self.net.getaddrinfo.assert_not_called()

    def test_verification_needs_exact_fresh_signature_and_shared_replay_budget(self):
        data = {"type": "url_verification", "challenge": "abc"}
        raw, headers = signed(data, "same")
        self.assertEqual(self.call("inbound", raw, headers)[0], 403)
        self.configure(**FS)
        for packet in ((raw, {}), (raw + b" ", headers), (raw, {**headers, "x-lark-signature": "a" * 64}),
                       signed(data, "same", -301), signed(data, "same", 301), signed(dict(data, encrypt="x"), "e")):
            self.assertEqual(self.call("inbound", *packet)[0], 403)
        too_large = signed(dict(data, padding="x" * 32768), "same")
        self.assertEqual(self.call("inbound", *too_large)[0], 413)
        self.assertEqual(self.call("inbound", raw, headers), (200, {"challenge": "abc"}))
        self.assertEqual(self.call("inbound", raw, headers)[0], 403)
        self.assertEqual(self.feishu("command"), (200, COUNTS))
        self.assertEqual(self.call("inbound", *signed(data, "command"))[0], 403)
        full = {f"{i:064x}": NOW + 1 for i in range(1024)}
        (self.root / "replay.json").write_text(json.dumps(full), encoding="utf-8")
        self.assertEqual(self.call("inbound", *signed(data, "full"))[0], 403)

    def test_challenge_bounds_and_no_credential_reflection(self):
        self.configure(**FS, feishu_tenant_access_token=TENANT)
        for i, value in enumerate((None, False, 5, [], "", "   ", "a" * 257, "x\n", "\x00", "\x7f", SECRET, TENANT)):
            packet = signed({"type": "url_verification", "challenge": value}, str(i))
            self.assertEqual(self.call("inbound", *packet), (403, {"error": "forbidden"}))
        self.audit()
        self.net.getaddrinfo.assert_not_called()

    def test_signed_verification_without_senders_cannot_run_commands(self):
        self.configure(**dict(FS, allowed_sender_ids=[]), outbound_enabled=True, feishu_tenant_access_token=TENANT)
        packet = signed({"type": "url_verification", "challenge": "/status"}, "init", 300)
        self.assertEqual(self.call("inbound", *packet), (200, {"challenge": "/status"}))
        self.assertEqual(self.feishu("no-sender")[0], 403)
        self.ctx.status_counts.assert_not_called()
        self.net.getaddrinfo.assert_not_called()

    def test_no_network_by_default_even_with_tokens_or_when_not_authorized(self):
        self.configure(**TG)
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.configure(telegram_bot_token=BOT, feishu_tenant_access_token=TENANT)
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.configure(**FS)
        self.assertEqual(self.feishu("off"), (200, COUNTS))
        self.assertTrue(all(set(entry) == {"at", "provider", "command", "status"} for entry in self.audit()))
        self.configure(outbound_enabled=True)
        self.assertEqual(self.feishu("off")[0], 403)
        self.assertEqual(self.feishu("other", "ou_other")[0], 403)
        self.assertEqual(self.feishu("bad", text="/run free")[0], 400)
        self.configure(**TG, outbound_enabled=True)
        self.assertEqual(self.telegram(sender=43)[0], 403)
        self.assertEqual(self.telegram(secret="bad")[0], 403)
        self.assertEqual(self.telegram("/ask text")[0], 400)
        self.configure(telegram_bot_token=None)
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.assertEqual(self.audit()[0]["outbound"], "not_configured")
        self.net.getaddrinfo.assert_not_called()
        self.https.assert_not_called()

    def test_pinned_telegram_direct_reply_no_proxy_or_private_metadata(self):
        self.configure(**TG, outbound_enabled=True, telegram_bot_token=BOT)
        row = {"id": "private-id", "source": "room", "kind": "approval"}
        self.ctx.list_inbox.return_value = {"pending_count": 1, "items": [row]}
        with patch.dict(os.environ, HTTPS_PROXY="http://127.0.0.1:1"):
            self.assertEqual(self.telegram("/inbox"), (200, self.ctx.list_inbox.return_value))
        self.net.getaddrinfo.assert_called_once_with("api.telegram.org", 443, self.net.AF_INET, self.net.SOCK_STREAM)
        self.tcp.connect.assert_called_once_with(("1.1.1.1", 443))
        self.ssl.SSLContext.assert_called_once_with(self.ssl.PROTOCOL_TLS_CLIENT)
        self.context.load_default_certs.assert_called_once_with()
        self.context.wrap_socket.assert_called_once_with(self.tcp, server_hostname="api.telegram.org")
        self.assertEqual(self.https.call_args.args, ("api.telegram.org",))
        self.assertTrue(0 < self.https.call_args.kwargs["timeout"] <= 3)
        self.assertFalse(self.conn.auto_open)
        self.conn.request.assert_called_once()
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", f"/bot{BOT}/sendMessage"))
        self.assertNotIn("Authorization", headers)
        self.assertEqual(json.loads(body), {"chat_id": 42, "text": "pending_count: 1"})
        self.assertEqual(self.audit()[0]["outbound"], "sent")

    def test_feishu_and_lark_single_post_to_bound_open_id(self):
        self.response.read.return_value = b'{"code":0}'
        for host in ("open.feishu.cn", "open.larksuite.com"):
            self.configure(**FS, outbound_enabled=True, feishu_host=host, feishu_tenant_access_token=TENANT)
            self.conn.request.reset_mock()
            self.assertEqual(self.feishu(host), (200, COUNTS))
            self.assertEqual(self.https.call_args.args, (host,))
            self.conn.request.assert_called_once()
            method, path, body, headers = self.conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/open-apis/im/v1/messages?receive_id_type=open_id"))
            self.assertEqual(headers["Authorization"], "Bearer " + TENANT)
            msg = json.loads(body)
            self.assertEqual((msg["msg_type"], msg["receive_id"]), ("text", "ou_fixture"))
            self.assertEqual(json.loads(msg["content"])["text"], "tasks: 1 · running: 0 · nodes: 1 · online: 0")
            self.assertEqual(self.audit()[0]["outbound"], "sent")

    def test_decision_reply_does_not_forward_command_id_reason_or_result(self):
        self.configure(**TG, outbound_enabled=True, telegram_bot_token=BOT)
        result = {"status": "declined", "summary": "private", "already_settled": False}
        self.ctx.resolve_decision.return_value = (200, result)
        self.assertEqual(self.telegram("/decline item_1 private reason"), (200, result))
        self.ctx.resolve_decision.assert_called_once_with("item_1", "decline", reason="private reason")
        self.assertEqual(json.loads(self.conn.request.call_args.args[2])["text"], "Decline submitted.")
        self.assertNotIn("private", json.dumps(self.audit()))
        summary = bridge._reply_text("status", {"tasks": "private", "running": 10**500, "nodes": -5})
        self.assertLessEqual(len(summary), 160)
        self.assertNotIn("private", summary)

    def test_mixed_or_nonpublic_dns_answers_never_connect(self):
        self.configure(**TG, telegram_bot_token=BOT, outbound_enabled=True)
        for ip in ("127.0.0.1", "10.1.2.3", "100.64.1.2", "169.254.169.254", "192.168.1.1",
                   "224.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.net.getaddrinfo.return_value = [answer("1.1.1.1"), answer(ip)]
            self.assertEqual(self.telegram(), (200, COUNTS))
            self.assertEqual(self.audit()[0]["outbound"], "failed")
        self.net.socket.assert_not_called()
        self.https.assert_not_called()

    def test_disabling_replies_during_resolution_cancels_the_pending_send(self):
        self.configure(**TG, telegram_bot_token=BOT, outbound_enabled=True)

        def resolve(*args):
            self.call("config", {"outbound_enabled": False})
            return [answer("1.1.1.1")]

        self.net.getaddrinfo.side_effect = resolve
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.assertFalse(self.call("config")[1]["outbound_enabled"])
        self.net.socket.assert_not_called()
        self.https.assert_not_called()

    def test_redirect_oversize_provider_error_and_timeout_do_not_change_inbound(self):
        self.configure(**TG, outbound_enabled=True, telegram_bot_token=BOT)
        self.response.status = 307
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.conn.request.assert_called_once()
        self.response.read.assert_not_called()
        self.assertEqual(self.audit()[0]["outbound"], "failed")
        self.response.status = 200
        for raw in (b'{"ok":true}' + b" " * 16384, b'{"ok":false}', BOT.encode()):
            self.response.read.return_value = raw
            self.assertEqual(self.telegram(), (200, COUNTS))
            self.response.read.assert_called_with(16385)
            self.assertEqual(self.audit()[0]["outbound"], "failed")
        self.conn.request.side_effect = TimeoutError(BOT)
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.assertEqual(self.audit()[0]["outbound"], "timeout")
        self.configure(**FS, outbound_enabled=True, feishu_tenant_access_token=TENANT)
        self.conn.request.side_effect = OSError(TENANT)
        self.assertEqual(self.feishu("err"), (200, COUNTS))
        self.assertEqual(self.audit()[0]["outbound"], "failed")

    def test_status_requests_bounded_projection_and_does_not_retry_internal_errors(self):
        self.configure(**TG)
        self.assertEqual(self.telegram(), (200, COUNTS))
        self.ctx.status_counts.assert_called_once_with(limit=200)
        self.ctx.status_counts.side_effect = TypeError("projection failed")
        self.assertEqual(self.telegram(), (503, {"error": "hub_unavailable"}))
        self.assertEqual(self.ctx.status_counts.call_count, 2)

    def test_zero_argument_hub_coalesces_bursts_and_keeps_count_shape(self):
        calls = []
        self.ctx.status_counts = lambda: calls.append(True) or COUNTS
        self.configure(**TG)
        with patch.object(bridge.time, "monotonic", return_value=100) as clock:
            for _ in range(10):
                self.assertEqual(self.telegram(), (200, COUNTS))
            self.assertEqual(len(calls), 1)
            clock.return_value = 102
            self.assertEqual(self.telegram(), (200, COUNTS))
            self.assertEqual(len(calls), 2)


@unittest.skipUnless(shutil.which("node"), "Node required for the DOM fixture")
class BridgeUITests(unittest.TestCase):
    def test_syntax_and_masked_form(self):
        path = str(MODULE / "ui" / "index.js")
        subprocess.run([shutil.which("node"), "--check", path], check=True, timeout=15)
        script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
const { mount } = await import(pathToFileURL(process.argv[1]).href);
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.events = {}; this.dataset = {}; }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, fn) { this.events[key] = fn; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  all(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.all(tag)]); }
}
globalThis.document = { createElement: tag => new Element(tag) };
const root = new Element("div");
const config = {enabled:true, provider:"telegram", has_secret:true, allowed_sender_ids:["42"],
  outbound_enabled:false, has_telegram_bot_token:true, has_feishu_tenant_access_token:false};
let saved;
const close = mount("nav_tab", root, {fetchExt:async (path, init) => {
  if (path === "audit") return {events:[{at:new Date(), status:200, command:"status", provider:"telegram", outbound:"failed"}]};
  if (init) {
    saved = JSON.parse(init.body);
    config.outbound_enabled = saved.outbound_enabled;
    if (saved.telegram_bot_token === null) config.has_telegram_bot_token = false;
    if (saved.feishu_tenant_access_token) throw Error("provider details");
  }
  return {...config};
}});
await new Promise(resolve => setImmediate(resolve));
const submit = () => root.all("form")[0].events.submit({preventDefault() {}});
const inputs = () => root.all("input");
const [enabled, secret, clearSecret, replies, bot, clearBot] = inputs();
assert.equal(enabled.checked, true);
assert.equal(replies.checked, false);
assert.equal(bot.type, "password");
assert.equal(bot.value, "");
assert.match(bot.placeholder, /Stored/);
assert.match(root.all("li")[0].children[1].textContent, /reply: failed/);
replies.checked = true;
bot.value = "42:fixture_bot";
await submit();
assert.deepEqual(saved, {enabled:true, provider:"telegram", secret:"", allowed_sender_ids:["42"],
  outbound_enabled:true, telegram_bot_token:"42:fixture_bot"});
assert.equal(bot.value, "");
replies.checked = false;
clearBot.checked = true;
clearBot.events.change();
await submit();
assert.equal(saved.telegram_bot_token, null);
assert.equal(saved.outbound_enabled, false);
const provider = root.all("select")[0];
provider.value = "feishu";
provider.events.change();
const tenant = inputs()[4];
assert.equal(tenant.type, "password");
assert.equal(tenant.placeholder, "Not configured");
root.all("select")[1].value = "open.larksuite.com";
tenant.value = "fixture-tenant";
replies.checked = true;
await submit();
assert.equal(saved.feishu_host, "open.larksuite.com");
assert.equal(saved.feishu_tenant_access_token, "fixture-tenant");
assert.ok(!("telegram_bot_token" in saved));
assert.equal(tenant.value, "");
assert.ok(root.all("p").every(p => !p.textContent.includes("provider details")));
secret.value = tenant.value = "not saved";
close();
assert.equal(secret.value + tenant.value, "");
assert.equal(root.children.length, 0);
"""
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e", script, path],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
