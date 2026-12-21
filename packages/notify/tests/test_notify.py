import base64
import hashlib
import hmac
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from hyperade_notify import NotifyDispatcher, NotifyMessage, normalize_agent_event, redacted_config
from hyperade_notify import channels
from hyperade_notify.channels import NotifyDeliveryError, default_transport, format_request

_STAMP = 1700000000
_URL = "https://example.invalid/hook/demo-value?access_token=demo-query"
_MESSAGE = NotifyMessage("turn.completed", "已完成", "正文")


def event(kind="turn.completed", seq=1, **payload):
    return dict(type=kind, seq=seq, ts="2026-12-15T09:00:00Z", node_id="n1",
                adapter_id="codex", thread_id="t1", payload=payload)


class EventTests(unittest.TestCase):
    def test_ephemeral_expiry_is_an_opt_in_warning(self):
        raw = event("ephemeral.expiring")
        notice = normalize_agent_event(raw, allowed_types={"ephemeral.expiring"})
        self.assertEqual((notice.title, notice.severity), ("Ephemeral node expiring", "warning"))
        self.assertIsNone(normalize_agent_event(raw, allowed_types={"node.offline"}))

    def test_protocol_event_and_alias(self):
        raw = event("turn.approval_required", request_id="r1", text="Approve?", secret="not forwarded")
        replay = dict(raw, type="approval.requested", seq=12)
        a, b = map(normalize_agent_event, (raw, replay))
        self.assertEqual(a.event_type, "turn.approval_required")
        self.assertEqual(a.dedup_key, b.dedup_key)
        self.assertEqual(a.extra, {"seq": 1, "request_id": "r1"})
        self.assertEqual((a.node_id, a.adapter_id, a.thread_id, a.timestamp),
                         ("n1", "codex", "t1", raw["ts"]))
        self.assertEqual(a.severity, "warning")
        self.assertEqual(a.body, "Approve?")
        self.assertEqual(normalize_agent_event(replay, allowed_types={"turn.approval_required"}), b)
        self.assertIsNone(normalize_agent_event(replay, allowed_types=set()))

    def test_noise_text_limits_and_seq_fallback(self):
        for raw in (None, [], {"type": []}, event("heartbeat"), event("turn.delta"), event("unknown")):
            self.assertIsNone(normalize_agent_event(raw))
        for kind in ("turn.failed", "turn.completed", "node.online", "node.offline"):
            with self.subTest(kind=kind):
                raw = event(kind, text="包" * 2000, title="A\tB\nC\x00")
                result = normalize_agent_event(raw)
                self.assertEqual(result.title, "A B C")
                self.assertEqual(result.body, "包" * 1499 + "…")
                self.assertEqual(result.dedup_key, normalize_agent_event(dict(raw)).dedup_key)
                self.assertNotEqual(result.dedup_key, normalize_agent_event(dict(raw, seq=2)).dedup_key)


class ChannelTests(unittest.TestCase):
    def test_feishu_and_dingtalk_signatures(self):
        secret = "demo-secret"
        feishu = format_request(dict(type="feishu", webhook_url=_URL, secret=secret), _MESSAGE, now=_STAMP)
        f = json.loads(feishu.body)
        expected = base64.b64encode(hmac.new(
            b"1700000000\ndemo-secret", b"", hashlib.sha256).digest()).decode()
        self.assertEqual(f, dict(msg_type="text", content={"text": "已完成\n正文"},
                                 timestamp="1700000000", sign=expected))
        dingtalk = format_request(dict(type="dingtalk", webhook_url=_URL + "&sign=old", secret=secret),
                                  _MESSAGE, now=_STAMP)
        d = json.loads(dingtalk.body)
        expected = base64.b64encode(hmac.new(
            b"demo-secret", b"1700000000000\ndemo-secret", hashlib.sha256).digest()).decode()
        self.assertEqual(parse_qs(urlsplit(dingtalk.url).query),
                         dict(access_token=["demo-query"], timestamp=["1700000000000"], sign=[expected]))
        self.assertIn("%3D", dingtalk.url)
        self.assertEqual(d, {"msgtype": "text", "text": {"content": "已完成\n正文"}})
        for kind in ("dingtalk", "feishu"):
            unsigned = format_request(dict(type=kind, webhook_url=_URL), _MESSAGE)
            self.assertNotIn("sign", json.loads(unsigned.body))
            self.assertNotIn("sign", parse_qs(urlsplit(unsigned.url).query))

    def test_wecom_telegram_and_bark(self):
        for style in ("text", "markdown"):
            r = format_request(dict(type="wecom", webhook_url=_URL, format=style), _MESSAGE)
            self.assertEqual(json.loads(r.body), {"msgtype": style, style: {"content": "已完成\n正文"}})
        r = format_request(dict(type="telegram", bot_token="1234:test-token", chat_id=-123), _MESSAGE)
        self.assertEqual(r.url, "https://api.telegram.org/bot1234:test-token/sendMessage")
        self.assertEqual(json.loads(r.body), dict(chat_id=-123, text="已完成\n正文"))
        r = format_request(dict(type="bark", server_url="https://example.invalid/start/", device_key="dk",
                                group="tasks", level="active", url="https://example.invalid/open"), _MESSAGE)
        self.assertEqual(r.url, "https://example.invalid/start/push")
        self.assertEqual(json.loads(r.body), dict(title="已完成", body="正文", device_key="dk",
                                                  group="tasks", level="active", url="https://example.invalid/open"))

    def test_ntfy_and_raw_webhook(self):
        r = format_request(dict(type="ntfy", server_url="https://example.invalid", topic="task-1",
                                token="tok", priority=3, tags=["a", "b"]), _MESSAGE)
        self.assertEqual(r.url, "https://example.invalid/task-1")
        self.assertEqual(r.body, "正文".encode())
        self.assertEqual(r.headers["Authorization"], "Bearer tok")
        self.assertEqual(r.headers["Priority"], "3")
        self.assertEqual(r.headers["Tags"], "a,b")
        self.assertEqual(base64.b64decode(r.headers["Title"].split("?")[3]).decode(), _MESSAGE.title)
        r = format_request(dict(type="webhook", url=_URL, secret="raw-key",
                                headers={"X-Test": "yes"}), _MESSAGE)
        expected = hmac.new(b"raw-key", r.body, hashlib.sha256).hexdigest()
        self.assertEqual(r.headers["X-HyperADE-Signature"], "sha256=" + expected)
        self.assertEqual(r.headers["X-Test"], "yes")
        self.assertEqual(json.loads(r.body)["body"], "正文")

    def test_wecom_limits_complete_content_in_utf8_bytes(self):
        message = NotifyMessage("turn.completed", "AB", "\u6c49" * 1500)
        complete = f"{message.title}\n{message.body}".encode("utf-8")
        for style, limit in (("text", 2048), ("markdown", 4096)):
            with self.subTest(style=style):
                req = format_request(dict(type="wecom", webhook_url=_URL, format=style), message)
                content = json.loads(req.body.decode("utf-8"))[style]["content"]
                self.assertLessEqual(len(content.encode("utf-8")), limit)
                self.assertEqual(content, complete[:limit].decode("utf-8", "ignore"))
                self.assertNotIn("\ufffd", content)

    def test_destination_and_header_policy(self):
        for url in ("ftp://127.0.0.1/x", "file:///tmp/test", "https://user:password@example.invalid",
                    "http://example.invalid", "http://127.1/x", "http://2130706433/x", "http://0x7f000001/x",
                    "http://192.0.2.1", "http://172.32.0.1", "http://100.128.0.1", "http://[fd00::1]",
                    "https://169.254.169.254", "https://0.0.0.0", "https://[ff02::1]", "https://[::ffff:127.0.0.1]",
                    "http://localhost./x", "https://example.invalid\\bad", "https://example.invalid:65536",
                    "https://example.invalid\r\n/x", "https://example.invalid#fragment", "http://[::1]x"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "^Invalid notification"):
                format_request(dict(type="webhook", url=url, allow_http=True), _MESSAGE)
        for host in ("localhost", "127.9.1.1", "[::1]", "10.0.0.2", "172.31.1.2", "192.168.1.2",
                     "100.127.255.254", "[fd7a:115c:a1e0::2]"):
            with self.subTest(host=host):
                url = f"http://{host}:1234/x"
                result = format_request(dict(type="webhook", url=url, allow_http=True), _MESSAGE)
                self.assertEqual(urlsplit(result.url).hostname, "127.0.0.1" if host == "localhost" else host.strip("[]"))
                for flag in (False, 1, "true"):
                    with self.assertRaises(ValueError):
                        format_request(dict(type="webhook", url=url, allow_http=flag), _MESSAGE)
        for headers in ({"X-Test": "a\r\nb"}, {"X-T\nest": "bad"}, {"X-Test": "a\tb"},
                        {"X-Test": "a\x7f"}, {"Host": "test"}, {"x-hyperade-signature": "spoof"},
                        {"X-Test": "a", "x-test": "b"}):
            with self.subTest(headers=headers), self.assertRaises(ValueError):
                format_request(dict(type="webhook", url=_URL, headers=headers), _MESSAGE)

    def test_config_and_exceptions_do_not_leak(self):
        configs = [
            dict(type="webhook", url=_URL, secret="web-secret", headers={"Authorization": "web-header"}),
            dict(type="telegram", bot_token="telegram-token", chat_id="-123"),
            dict(type="bark", device_key="bark-device"), dict(type="ntfy", token="ntfy-token"),
        ]
        rendered = repr(redacted_config(configs))
        for private in ("demo-value", "demo-query", "web-secret", "web-header", "telegram-token",
                        "-123", "bark-device", "ntfy-token"):
            self.assertNotIn(private, rendered)
        req = format_request(configs[0], _MESSAGE)
        self.assertNotIn("demo-value", repr(req))
        self.assertNotIn("web-header", repr(req))
        with self.assertRaises(ValueError) as raised:
            format_request(dict(type="webhook", url="file:///demo-private-token"), _MESSAGE)
        self.assertNotIn("demo-private-token", str(raised.exception))

    def test_real_loopback_and_no_redirect(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                if self.path == "/redirect":
                    self.send_response(307)
                    self.send_header("Location", "/sink")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    try:
                        self.wfile.write(b"z" * 17000)
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # The client deliberately stops at its response cap.

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            runner.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                cfg = dict(type="webhook", url=base + "/deliver", allow_http=True)
                with NotifyDispatcher([cfg], timeout=2) as worker:
                    self.assertTrue(worker.enqueue(_MESSAGE))
                    self.assertTrue(worker.flush())
                    self.assertEqual(worker.stats()["sent"], 1)
                self.assertEqual(json.loads(received[0][1])["title"], "已完成")
                self.assertEqual(len(default_transport(format_request(cfg, _MESSAGE), timeout=2)), 16384)
                with self.assertRaisesRegex(NotifyDeliveryError, "^Notification delivery failed$"):
                    default_transport(format_request(dict(cfg, url=base + "/redirect"), _MESSAGE), timeout=2)
                self.assertEqual([p for p, _ in received], ["/deliver", "/deliver", "/redirect"])
            finally:
                server.shutdown()
                runner.join(2)

    def test_default_transport_delegates_to_open_outbound_with_no_redirect(self):
        req = format_request(dict(type="webhook", url=_URL), _MESSAGE)
        fake_resp = Mock()
        fake_resp.__enter__ = Mock(return_value=fake_resp)
        fake_resp.__exit__ = Mock(return_value=False)
        fake_resp.read.return_value = b"ok"
        with patch.object(channels, "open_outbound", return_value=fake_resp) as opened:
            self.assertEqual(default_transport(req, timeout=7.5), b"ok")
        self.assertEqual(opened.call_count, 1)
        args, kwargs = opened.call_args
        self.assertEqual(args[0].full_url, req.url)
        self.assertEqual(kwargs["timeout"], 7.5)
        self.assertEqual(len(kwargs["opener_handlers"]), 1)
        self.assertIsInstance(kwargs["opener_handlers"][0], channels._NoRedirect)


class DispatcherTests(unittest.TestCase):
    def test_slow_outbox_read_does_not_hold_the_dispatcher_lock(self):
        entered, release = threading.Event(), threading.Event()

        class SlowOutbox:
            def next(self):
                entered.set()
                release.wait(3)

        with NotifyDispatcher([]) as worker:
            worker.bind_outbox(SlowOutbox())
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(worker._cv.acquire(timeout=0.5))
                worker._cv.release()
                self.assertFalse(worker.close(timeout=0, drop_pending=True))
            finally:
                release.set()
            self.assertTrue(worker.close())

    def test_close_can_cancel_pending_messages_and_remaining_channels(self):
        entered, release = threading.Event(), threading.Event()
        sent = []
        configs = [dict(type="webhook", url=f"https://example.invalid/{path}") for path in ("first", "second")]

        def send(request, *, timeout):
            sent.append(request.url)
            entered.set()
            release.wait(5)

        with NotifyDispatcher(configs, transport=send) as worker:
            try:
                self.assertTrue(worker.enqueue(event(seq=1)))
                self.assertTrue(entered.wait(2))
                for seq in (2, 3):
                    self.assertTrue(worker.enqueue(event(seq=seq)))
                self.assertFalse(worker.close(timeout=0, drop_pending=True))
                stats = worker.stats()
                self.assertEqual((stats["queued"], stats["dropped"], stats["active"]), (0, 2, True))
            finally:
                release.set()
            self.assertTrue(worker.close())
            self.assertEqual(sent, [configs[0]["url"]])

    def test_replay_ttl_and_per_channel_failure_and_interval(self):
        time_value = [1.0]
        calls = []

        def send(request, *, timeout):
            calls.append((request.url, timeout))
            if request.url.endswith("/fail"):
                raise RuntimeError("untrusted endpoint detail")

        configs = [dict(type="webhook", url=f"https://example.invalid/{path}") for path in ("fail", "ok")]
        raw = event("turn.approval_required", request_id="r1")
        with NotifyDispatcher(configs, transport=send, clock=lambda: time_value[0],
                              dedup_ttl=5, min_interval=2, timeout=1) as worker:
            worker.enqueue(raw)
            self.assertTrue(worker.flush())
            time_value[0] = 2
            worker.enqueue(dict(raw, type="approval.requested", seq=3))
            worker.enqueue(event(seq=4))
            self.assertTrue(worker.flush())
            time_value[0] = 6
            worker.enqueue(raw)
            self.assertTrue(worker.flush())
            stats = worker.stats()
            self.assertEqual([stats[k] for k in ("sent", "failed", "deduplicated", "rate_limited")],
                             [2, 2, 1, 2])
            self.assertEqual(calls, [(c["url"], 1) for c in configs] * 2)

    def test_dedup_cache_is_bounded(self):
        with NotifyDispatcher([], max_queue=1, clock=lambda: 0) as worker:
            for i in range(135):
                self.assertTrue(worker.enqueue(event(seq=i)))
                self.assertTrue(worker.flush())
            self.assertEqual(len(worker._seen), worker._dedup_limit)
            self.assertTrue(worker.enqueue(event(seq=0)))
            self.assertTrue(worker.flush())
            self.assertEqual(worker.stats()["deduplicated"], 0)

    def test_full_queue_never_waits_for_transport(self):
        entered, release = threading.Event(), threading.Event()

        def send(request, *, timeout):
            entered.set()
            release.wait(5)

        cfg = dict(type="webhook", url=_URL)
        with NotifyDispatcher([cfg], max_queue=1, transport=send) as worker:
            try:
                self.assertTrue(worker.enqueue(event(seq=1)))
                self.assertTrue(entered.wait(2))
                self.assertTrue(worker.enqueue(event(seq=2)))
                # A separate producer proves enqueue returns even while the sender is blocked.
                result = []
                producer = threading.Thread(target=lambda: result.append(worker.enqueue(event(seq=3))), daemon=True)
                producer.start()
                producer.join(1)
                self.assertEqual(result, [False])
                self.assertEqual(worker.stats()["dropped"], 1)
                self.assertFalse(worker.flush(timeout=0))
                self.assertFalse(worker.close(timeout=0))
                self.assertFalse(worker.enqueue(event(seq=4)))
            finally:
                release.set()
            self.assertTrue(worker.close())
            self.assertEqual(worker.stats()["sent"], 2)
