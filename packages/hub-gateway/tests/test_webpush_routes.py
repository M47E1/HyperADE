"""Real Hub HTTP/SQLite/private files. No browser or external push service required."""

import base64
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, time
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import utc_now
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth.fs import private_directory, read_private
from hyperade_notify import webpush
from hyperade_notify.channels import NotifyDeliveryError
from hyperade_state_store import push
from test_hub_gateway import TOKEN, request, running

KEY = "/api/notify/webpush/key"
SUB = "/api/notify/webpush/subscribe"
DELETE = SUB + "/psub-" + "0" * 32
PUBLIC = Path(__file__).resolve().parents[2] / "web-ui" / "public"
DATA = {"endpoint": "https://8.8.8.8/device", "keys": {
    "p256dh": ("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcx"
               "aOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
    "auth": "BTBZMqHH6r4Tts7J_aSIgg",
}}


class PushRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.key_path = self.root / ".hyperade-private" / "vapid.key"
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        self.transport = Mock()
        self.start()

    def start(self):
        self.hub = Gateway(data_dir=self.root, web_dist=PUBLIC, local_node=UnavailableNode(), notify_transport=self.transport)
        self.stack.callback(self.hub.close)
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        self.port = self.server.server_port
        self.store = self.hub.notify_store

    def enable(self, *, private_files=False):
        # Lite still exercises HTTP, base64, DNS, SQLite and the real worker.
        # Only persistence tests need a filesystem key when using fixture crypto.
        if not webpush.is_available():
            self.stack.enter_context(patch.object(webpush, "_crypto"))
            self.stack.enter_context(patch.object(webpush, "generate_vapid_key", return_value=b"fixture-private-key"))
            self.stack.enter_context(patch.object(webpush, "vapid_public_key", return_value=DATA["keys"]["p256dh"]))
            if not private_files:
                self.stack.enter_context(patch.object(type(self.store), "_vapid", return_value=b"fixture-private-key"))

    def api(self, method, path, body=None, status=200, *, port=None, **kwargs):
        code, _, raw = request(port or self.port, method, path, body, **kwargs)
        self.assertEqual(code, status, raw[:256])
        return json.loads(raw)

    def subscribe(self, suffix=""):
        result = self.api("POST", SUB, dict(DATA, endpoint=DATA["endpoint"] + suffix), 201)
        self.assertEqual(set(result), {"subscription_id"})
        self.assertRegex(result["subscription_id"], r"^psub-[a-f0-9]{32}$")
        return result["subscription_id"]

    def test_unavailable(self):
        missing = patch.object(webpush, "_crypto", side_effect=webpush.CryptoUnavailableError)
        with missing if webpush.is_available() else nullcontext():
            for method, path, body in (("GET", KEY, None), ("POST", SUB, {}), ("DELETE", DELETE, None)):
                self.assertEqual(self.api(method, path, body, 501), {"error": "optional_crypto_required"})
        self.assertFalse(self.key_path.exists())
        self.assertIsNone(self.store._state[1])

    def test_lite_keeps_existing_subscription_dormant(self):
        with self.hub.store.transaction() as db:
            key = push.subscribe(db, DATA["endpoint"], DATA["keys"]["p256dh"], DATA["keys"]["auth"])
        with patch.object(webpush, "is_available", return_value=False):
            self.store.bind_store(self.hub.store)
            self.assertIsNone(self.store._state[1])
            self.api("DELETE", SUB + "/" + key, status=501)
        with self.hub.store.transaction() as db:
            self.assertEqual(push.ids(db), (key,))

    def test_access_precedes_size_and_crypto(self):
        routes = (("GET", KEY, None), ("POST", SUB, b"x" * 4097), ("DELETE", DELETE, None))
        for method, path, body in routes:
            self.api(method, path, body, 401, auth=False)
            for owner in (False, True):
                self.api(method, path, body, 403, auth=owner, headers={"Authorization": "Bearer scoped"})
        self.hub.toggle_demo(True)
        for method, path, body in routes:
            self.api(method, path, body, 409)
        self.assertFalse(self.key_path.exists())

    def test_cookie_required_for_worker_and_no_cache(self):
        self.assertEqual(request(self.port, "GET", "/sw.js", auth=False)[0], 401)
        ticket = request(self.port, "POST", "/api/browser/ticket")[2].decode()
        status, headers, _ = request(self.port, "GET", "/?ticket=" + ticket, auth=False)
        self.assertEqual(status, 302)
        cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        status, headers, body = request(self.port, "GET", "/sw.js", headers=cookie, auth=False)
        self.assertEqual((status, headers["Content-Type"], headers["Cache-Control"]),
                         (200, "application/javascript", "no-cache"))
        self.assertEqual(body, (PUBLIC / "sw.js").read_bytes())
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(request(self.port, "GET", "/sw.js", headers={"If-None-Match": headers["ETag"]})[0], 304)

    def test_authorized_tunnel_and_private_vapid_persistence(self):
        self.enable(private_files=True)
        verifier = Mock(clock=time, verify_exp=Mock(side_effect=lambda jwt: time() + 60 if jwt == "fixture" else None))
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "mobile.example.test", verifier)))
        headers = {"Host": "mobile.example.test"}
        self.api("GET", KEY, status=401, headers=headers, port=tunnel.server_port, auth=False)
        headers["Cf-Access-Jwt-Assertion"] = "fixture"
        result = self.api("GET", KEY, headers=headers, port=tunnel.server_port, auth=False)
        self.assertEqual(set(result), {"public_key"})
        public = base64.urlsafe_b64decode(result["public_key"] + "=")
        self.assertEqual((len(public), public[0]), (65, 4))
        with private_directory(self.key_path.parent):
            pem = read_private(self.key_path, max_bytes=4096)
        self.assertEqual(result["public_key"], webpush.vapid_public_key(pem))
        self.assertNotIn(pem, json.dumps(result).encode())
        self.assertEqual(self.api("GET", KEY), result)
        self.api("POST", SUB, DATA, 201, headers=headers, port=tunnel.server_port, auth=False)
        status, worker_headers, _ = request(tunnel.server_port, "GET", "/sw.js", headers=headers, auth=False)
        self.assertEqual((status, worker_headers["Cache-Control"]), (200, "private, no-store"))
        self.hub.close()
        self.start()
        self.assertEqual(self.api("GET", KEY), result)
        self.assertEqual(read_private(self.key_path, max_bytes=4096), pem)

    def test_validation_and_delete(self):
        self.enable(private_files=True)
        self.api("POST", SUB, {"x": "a" * 4096}, 413)
        for change in ({"endpoint": "http://8.8.8.8/device"}, {"endpoint": "https://127.0.0.1"},
                       {"endpoint": "https://[::1]/"}, {"endpoint": "https://10.0.0.1"},
                       {"keys": {"auth": "bad"}}, {"keys": dict(DATA["keys"], auth="bad")}, {"extra": "bad"}):
            self.api("POST", SUB, DATA | change, 400)
        self.assertFalse(self.key_path.exists())
        key = self.subscribe()
        self.assertTrue(self.key_path.is_file())
        self.assertEqual(self.subscribe(), key)
        self.assertNotIn(DATA["endpoint"], json.dumps(self.api("GET", "/api/notify/config")))
        url = SUB + "/" + key
        self.api("DELETE", url, {}, 400)
        self.assertEqual(self.api("DELETE", url), {"ok": True})
        self.api("DELETE", url, status=404)
        self.assertIsNone(self.store._state[1])

    def test_paused_channels_stay_paused_and_demo_detaches_push(self):
        self.enable()
        channel = {"type": "webhook", "url": "https://example.test/hook"}
        with patch("hyperade_hub_gateway.notify._save"), patch.object(webpush, "send", return_value=201) as send:
            self.store.update({"channels": [channel], "min_interval": 0})
            key = self.subscribe()
            self.store.dispatch_event({"type": "turn.failed"})
            self.assertTrue(self.store._state[1].flush())
            send.assert_called_once()
            self.transport.assert_not_called()
            self.store.update({"enabled": True})
            active = self.store._state[1]
            self.store.dispatch_event({"type": "turn.completed"})
            self.assertTrue(active.flush())
            self.assertEqual(send.call_count, 2)
            self.transport.assert_called_once()
            self.hub.toggle_demo(True)
            self.assertIsNone(active.outbox)
            self.hub.toggle_demo(False)
            self.api("DELETE", SUB + "/" + key)
            self.store.dispatch_event({"type": "turn.failed"})
            self.assertTrue(active.flush())
            self.assertEqual(send.call_count, 2)
            self.assertEqual(self.transport.call_count, 2)

    def test_channel_edits_preserve_push_retries_and_filter_only_removed_events(self):
        self.enable()
        channel = {"type": "webhook", "url": "https://example.test/hook"}

        def queued():
            with self.hub.store.transaction() as db:
                return [dict(row) for row in db.execute("SELECT * FROM outbox ORDER BY id")]

        with patch("hyperade_hub_gateway.notify._save"), patch.object(webpush, "send", return_value=503) as send:
            cfg = self.store.update({"enabled": True, "min_interval": 0, "add_channel": channel})
            keys = [self.subscribe(), self.subscribe("2")]
            self.transport.side_effect = TimeoutError
            self.store.dispatch_event({"type": "turn.completed"})
            self.store.dispatch_event({"type": "turn.failed"})
            self.assertTrue(self.store._state[1].flush())
            with self.hub.store.transaction() as db:
                db.execute("UPDATE outbox SET next_retry_at=?", (time() + 3600,))
            rows = queued()
            pending = [row for row in rows if row["kind"].startswith("webpush:")]
            self.assertEqual((len(rows), len(pending)), (6, 4))
            self.assertTrue(all(row["attempts"] == 1 and row["status"] == "pending" for row in pending))
            for edit in ({"enabled": False}, {"enabled": True},
                         {"remove_channel_id": cfg["channels"][0]["id"]}, {"add_channel": channel}):
                self.store.update(edit)
                self.assertEqual(queued(), pending)

            self.store.update({"events": ["turn.completed"]})
            kept = [row for row in pending if json.loads(row["payload_json"])["type"] == "turn.completed"]
            self.assertEqual(queued(), kept)
            self.store.update({"events": cfg["events"]})
            self.assertEqual(queued(), kept)
            send.reset_mock()
            send.return_value = 201
            with self.hub.store.transaction() as db:
                db.execute("UPDATE outbox SET next_retry_at=0")
            self.assertTrue(self.store._state[1].flush())
            self.assertEqual([call.args[0]["subscription_id"] for call in send.call_args_list], keys)
            self.assertEqual(queued(), [])

    def test_drop_does_not_rate_limit_next_push(self):
        self.enable()
        channel = {"type": "webhook", "url": "https://example.test/hook"}
        with patch("hyperade_hub_gateway.notify._save"), patch.object(webpush, "send", return_value=201) as send:
            self.store.update({"enabled": True, "channels": [channel], "min_interval": 2})
            self.subscribe()
            worker = self.store._state[1]
            events = ["turn.approval_required", "turn.completed"]
            with patch.object(worker, "_clock") as clock:
                for i, kind in enumerate(events):
                    clock.return_value = i * 4
                    self.store.notify_drop_share("local", f"share-{i}", "example.txt", 12)
                    self.assertTrue(worker.flush())
                    clock.return_value += 1
                    self.store.dispatch_event({"type": kind})
                    self.assertTrue(worker.flush())
            self.assertEqual(self.transport.call_count, 2)
            self.assertEqual([call.args[2].event_type for call in send.call_args_list], events)

    def test_queued_push_never_moves_to_a_new_browser(self):
        self.enable()
        original = self.subscribe()
        with patch.object(webpush, "send", side_effect=NotifyDeliveryError(status=503)) as send:
            worker = self.store._state[1]
            self.store.dispatch_event({"type": "turn.failed", "payload": {"summary": "Private update"}})
            self.assertTrue(worker.flush())
            new = self.subscribe("2")
            self.api("DELETE", SUB + "/" + original)
            with self.hub.store.transaction() as db:
                self.assertEqual(push.ids(db), (new,))
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
            self.assertTrue(worker.flush())
            send.assert_called_once()

    def test_push_only_restart_and_redaction(self):
        self.enable()
        sub = self.subscribe()
        public = self.api("GET", KEY)
        self.hub.close()
        self.start()
        self.assertEqual(self.api("GET", KEY), public)
        active = self.store._state[1]
        self.assertIsNotNone(active)
        self.assertFalse(self.store.public_config()["enabled"])
        with patch.object(webpush, "send", return_value=201) as send:
            self.hub._publish(dict(type="turn.completed", node_id="local", adapter_id="codex", thread_id="th-1",
                                   ts=utc_now(), payload=dict(title="ticket=hidden", text="private transcript",
                                                              summary="token=hidden", turn_id="private-id")), demo=False)
            self.assertTrue(active.flush())
            send.assert_called_once()
            target, pem, message = send.call_args.args
            self.assertEqual(target["subscription_id"], sub)
            self.assertEqual(webpush.vapid_public_key(pem), public["public_key"])
            self.assertEqual(webpush.notification(message), dict(title="HyperADE", body="",
                             url="#commander?node=local&adapter=codex&thread=th-1"))
            with self.hub.store.transaction() as db:
                self.assertIsNotNone(push.get(db, sub)["last_used_at"])
        self.transport.assert_not_called()

    def test_gone_is_per_subscription_and_only_410(self):
        self.enable()
        gone = self.subscribe()
        retained = self.subscribe("2")
        with patch.object(webpush, "send", side_effect=[NotifyDeliveryError(status=410),
                                                       NotifyDeliveryError(status=404), 202]) as send:
            active = self.store._state[1]
            self.store.dispatch_event({"type": "turn.approval_required", "payload": {
                "title": "Review", "summary": "Open the inbox", "request_id": "hidden", "body": "/etc/hosts"}})
            self.assertTrue(active.flush())
            self.assertEqual(send.call_count, 2)
            self.assertEqual(webpush.notification(send.call_args.args[2]),
                             {"title": "Review", "body": "Open the inbox", "url": "#inbox"})
            with self.hub.store.transaction() as db:
                self.assertEqual(push.ids(db), (retained,))
                self.assertIsNone(push.get(db, gone))
                row, = db.execute("SELECT payload_json, attempts FROM outbox")
                self.assertEqual(row["attempts"], 1)
                for secret in ("hidden", "/etc", DATA["endpoint"], DATA["keys"]["auth"]):
                    self.assertNotIn(secret, row["payload_json"])
                db.execute("UPDATE outbox SET next_retry_at=0")
            # A retry must not resurrect or resend the vanished subscription.
            with patch.object(active, "_clock", return_value=10**12):
                self.assertTrue(active.flush())
            self.assertEqual(send.call_args.args[0]["subscription_id"], retained)
            self.assertEqual(send.call_count, 3)
        self.api("DELETE", SUB + "/" + gone, status=404)

    def test_last_410_stops_push_only_worker(self):
        self.enable()
        key = self.subscribe()
        active = self.store._state[1]
        with patch.object(webpush, "send", return_value=410):
            self.store.dispatch_event({"type": "turn.failed"})
            self.assertTrue(active.flush())
        self.assertIsNone(self.store._state[1])
        with self.hub.store.transaction() as db:
            self.assertIsNone(push.get(db, key))
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    @unittest.skipUnless(webpush.is_available(), "requires hyperade[crypto]")
    def test_real_ciphertext_and_delivery_status(self):
        key = self.subscribe()
        with patch.object(webpush, "push_transport", return_value=201) as transport:
            self.store.dispatch_event({"type": "turn.completed", "payload": {"summary": "Ready"}})
            self.assertTrue(self.store._state[1].flush())
            request_data = transport.call_args.args[0]
            self.assertIn("k=" + self.api("GET", KEY)["public_key"], request_data.headers["Authorization"])
            self.assertNotIn(b"Ready", request_data.body)
            with self.hub.store.transaction() as db:
                self.assertIsNotNone(push.get(db, key)["last_used_at"])

    def test_inflight_push_not_duplicated_across_channel_update(self):
        self.enable()
        channel = {"type": "webhook", "url": "https://example.test/hook"}
        for tag, outcome in (("ok", 201), ("err", NotifyDeliveryError(status=503))):
            with self.subTest(outcome=tag):
                started, release, done = Event(), Event(), Event()
                calls = []

                def fake_send(*args):
                    calls.append(args)
                    started.set()
                    self.assertTrue(release.wait(5))
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                with patch("hyperade_hub_gateway.notify._save"), patch.object(webpush, "send", side_effect=fake_send):
                    self.store.update({"channels": [channel], "enabled": False, "min_interval": 0})
                    key = self.subscribe(tag)
                    old = self.store._state[1]
                    self.store.dispatch_event({"type": "turn.completed"})
                    self.assertTrue(started.wait(5))
                    updater = Thread(target=lambda: (self.store.update({"enabled": True}), done.set()))
                    updater.start()
                    deadline = monotonic() + 5
                    while self.store._state[1] is old and monotonic() < deadline:
                        done.wait(0.01)
                    active = self.store._state[1]
                    self.assertIsNot(active, old)
                    self.assertTrue(active.flush())
                    self.assertEqual(len(calls), 1)
                    before = time()
                    release.set()
                    updater.join(5)
                    self.assertTrue(done.is_set())
                    self.assertTrue(old.close(5))
                    self.assertTrue(active.flush())
                    self.assertEqual(len(calls), 1)
                    with self.hub.store.transaction() as db:
                        rows = db.execute("SELECT attempts, status, next_retry_at FROM outbox WHERE kind=?",
                                          ("webpush:" + key,)).fetchall()
                    if outcome == 201:
                        self.assertEqual(rows, [])
                    else:
                        self.assertEqual(len(rows), 1)
                        self.assertEqual((rows[0]["attempts"], rows[0]["status"]), (1, "pending"))
                        self.assertGreater(rows[0]["next_retry_at"], before)
                    self.api("DELETE", SUB + "/" + key)
