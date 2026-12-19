"""Interop fixtures from RFC 8291 section 5 and Appendix A. No external network."""

import base64
from io import BytesIO
import json
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_notify import NotifyDispatcher, NotifyMessage, channels, webpush


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


UA = ("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcx"
      "aOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
UA_PRIVATE = decode("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94")
AS_PRIVATE = decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw")
SALT = decode("DGv6ra1nlYgDCS1FRnbzlw")
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
ENDPOINT = "https://push.example.org:8443/mailbox/opaque?x=1"
PUBLIC = "8.8.8.8"
SUBSCRIPTION = dict(endpoint=ENDPOINT, p256dh=UA, auth=AUTH)


def address(ip):
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 8443))


class PushDispatcherTests(unittest.TestCase):
    def test_drop_is_not_a_memory_push_target(self):
        sender = Mock()
        with NotifyDispatcher([], push_sender=sender) as worker:
            worker.bind_outbox(Mock(push_ids=("psub-1",), next=Mock(return_value=None)))
            worker.enqueue(NotifyMessage("drop.shared", "HyperADE Drop"))
            self.assertTrue(worker.flush())
            sender.assert_not_called()

    def test_only_successful_push_starts_min_interval(self):
        sender = Mock(side_effect=[False, True])
        clock = Mock()
        with NotifyDispatcher([], push_sender=sender, clock=clock, min_interval=2) as worker:
            worker.bind_outbox(Mock(push_ids=("psub-1",), next=Mock(return_value=None)))
            for tick, kind in enumerate(("turn.failed", "turn.approval_required", "turn.completed")):
                clock.return_value = tick
                worker.enqueue({"type": kind})
                self.assertTrue(worker.flush())
            self.assertEqual([call.args[1].event_type for call in sender.call_args_list],
                             ["turn.failed", "turn.approval_required"])
            stats = worker.stats()
            self.assertEqual((stats["ignored"], stats["sent"], stats["rate_limited"]), (1, 1, 1))


class LiteTests(unittest.TestCase):
    @unittest.skipIf(webpush.is_available(), "optional crypto available")
    def test_optional_only(self):
        self.assertFalse(webpush.is_available())
        for entry in (webpush.generate_vapid_key, lambda: webpush.vapid_public_key(b""),
                      lambda: webpush.validate_subscription({}), lambda: webpush.vapid_authorization(ENDPOINT, b""),
                      lambda: webpush.encrypt(b"", UA, AUTH), lambda: webpush.send({}, b"", None),
                      lambda: webpush._encrypt(b"", b"", b"", salt=SALT, as_private_key=None),
                      lambda: webpush._derive(b"", b"", b"", b"", b"")):
            with self.assertRaises(webpush.CryptoUnavailableError):
                entry()

    def test_projection_denies_paths_credentials_and_invalid_routes(self):
        for value in ("ticket=abc", "Bearer jwt", "token=abc", "api_key=abc", "C:\\tmp\\private", "/etc/hosts",
                      "a" * 64, "sk-abcdef", "https://example.org", "%2Fetc", "auth=abc", "pwd=test", "x&next=evil", "a\nb"):
            item = webpush.notification(NotifyMessage("turn.failed", value, value, "local", "codex", value))
            self.assertEqual(item["url"], "#inbox")
            if value not in ("x&next=evil", "a\nb"):
                self.assertEqual(item, dict(title="HyperADE", body="", url="#inbox"))
        item = webpush.notification(NotifyMessage("turn.completed", "Ready", "Done", "local", "codex", "t-42"))
        self.assertEqual(item, dict(title="Ready", body="Done", url="#commander?node=local&adapter=codex&thread=t-42"))

    def test_endpoint_policy(self):
        for url in ("http://push.example.org", "https://user@push.example.org", "https://localhost/",
                    "https://10.1.2.3", "https://127.0.0.1", "https://[::1]", "https://[::ffff:127.0.0.1]",
                    "https://169.254.169.254", "https://224.0.0.1", "https://100.64.0.1",
                    "https://[2002:7f00:1::]", "https://0x7f000001", "https://192.0.2.1", "https://[fc00::1]"):
            with self.subTest(url=url), self.assertRaises(ValueError), patch.object(socket, "getaddrinfo") as dns:
                channels.resolve_push_endpoint(url)
            dns.assert_not_called()
        with patch.object(socket, "getaddrinfo", return_value=[address(PUBLIC), address("192.168.1.1")]):
            with self.assertRaises(ValueError):
                channels.resolve_push_endpoint(ENDPOINT)

    def test_rebinding_before_and_after_connect(self):
        request = channels.ChannelRequest(ENDPOINT, b"opaque", {})
        with patch.object(socket, "getaddrinfo", side_effect=[[address(PUBLIC)], [address("127.0.0.1")]]), \
                patch.object(socket, "socket") as factory:
            channels.resolve_push_endpoint(ENDPOINT)
            with self.assertRaises(channels.NotifyDeliveryError):
                channels.push_transport(request)
            factory.assert_not_called()
        for peer in ("127.0.0.1", "8.8.4.4"):
            with patch.object(socket, "getaddrinfo", return_value=[address(PUBLIC)]), \
                    patch.object(socket, "socket") as factory, patch.object(channels.ssl, "create_default_context") as tls:
                raw = factory.return_value.__enter__.return_value
                raw.getpeername.return_value = (peer, 8443)
                with self.assertRaises(channels.NotifyDeliveryError):
                    channels.push_transport(request)
                tls.return_value.wrap_socket.assert_not_called()

    def test_pinned_direct_post_no_redirect_and_exact_status(self):
        request = channels.ChannelRequest(ENDPOINT, b"opaque", {})
        for status in (201, 301, 302, 307, 308, 404, 410, 503):
            with self.subTest(status=status), patch.object(socket, "getaddrinfo", return_value=[address(PUBLIC)]) as dns, \
                    patch.object(socket, "socket") as factory, patch.object(channels.ssl, "create_default_context") as tls:
                raw = factory.return_value.__enter__.return_value
                raw.getpeername.return_value = (PUBLIC, 8443)
                sock = tls.return_value.wrap_socket.return_value
                sock.makefile.return_value = BytesIO(
                    f"HTTP/1.1 {status} Test\r\nContent-Length: 0\r\nLocation: http://127.0.0.1\r\n\r\n".encode())
                if status == 201:
                    self.assertEqual(channels.push_transport(request), 201)
                else:
                    with self.assertRaises(channels.NotifyDeliveryError) as denied:
                        channels.push_transport(request)
                    self.assertEqual(denied.exception.status, status)
                    self.assertNotIn("mailbox", str(denied.exception))
                dns.assert_called_once()
                raw.connect.assert_called_once_with((PUBLIC, 8443))
                raw.settimeout.assert_called_once_with(10.0)
                tls.return_value.wrap_socket.assert_called_once_with(raw, server_hostname="push.example.org")
                self.assertIn(b"POST /mailbox/opaque?x=1 HTTP/1.1", sock.sendall.call_args_list[0].args[0])


@unittest.skipUnless(webpush.is_available(), "requires hyperade[crypto]")
class InteropTests(unittest.TestCase):
    def setUp(self):
        self.crypto = webpush._crypto()
        self.ec = self.crypto.ec

    def private(self, data):
        return self.ec.derive_private_key(int.from_bytes(data, "big"), self.ec.SECP256R1())

    def test_rfc8291_appendix_a(self):
        sender = self.private(AS_PRIVATE)
        receiver = self.private(UA_PRIVATE)
        self.assertEqual(webpush._public_bytes(receiver), decode(UA))
        shared = receiver.exchange(self.ec.ECDH(), sender.public_key())
        self.assertEqual(shared, decode("kyrL1jIIOHEzg3sM2ZWRHDRB62YACZhhSlknJ672kSs"))
        ikm, cek, nonce = webpush._derive(shared, decode(AUTH), SALT, decode(UA), webpush._public_bytes(sender))
        self.assertEqual(ikm, decode("S4lYMb_L0FxCeq0WhDx813KgSYqU26kOyzWUdsXYyrg"))
        self.assertEqual(cek, decode("oIhVW04MRdy2XN9CiKLxTg"))
        self.assertEqual(nonce, decode("4h_95klXJ5E_qnoN"))
        actual = webpush._encrypt(b"When I grow up, I want to be a watermelon", decode(UA), decode(AUTH),
                                  salt=SALT, as_private_key=sender)
        expected = decode("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
                          "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
                          "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")
        self.assertEqual(actual, expected)

    def test_round_trip_and_headers(self):
        pem = webpush.generate_vapid_key()
        message = NotifyMessage("turn.approval_required", "Review", "Changes", extra={"ticket": "sensitive"})
        with patch.object(webpush, "push_transport", return_value=201) as transport:
            self.assertEqual(webpush.send(SUBSCRIPTION, pem, message), 201)
            request = transport.call_args.args[0]
        self.assertEqual(request.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(request.headers["Content-Encoding"], "aes128gcm")
        self.assertGreater(int(request.headers["TTL"]), 0)
        data = request.body
        self.assertEqual(data[16:21], b"\x00\x00\x10\x00\x41")
        self.assertNotEqual(data[21:86], decode(webpush.vapid_public_key(pem)))
        other = webpush.encrypt(b"another", UA, AUTH)
        self.assertNotEqual(data[:16], other[:16])
        self.assertNotEqual(data[21:86], other[21:86])
        sender = self.ec.EllipticCurvePublicKey.from_encoded_point(self.ec.SECP256R1(), data[21:86])
        shared = self.private(UA_PRIVATE).exchange(self.ec.ECDH(), sender)
        _, cek, nonce = webpush._derive(shared, decode(AUTH), data[:16], decode(UA), data[21:86])
        clear = self.crypto.AESGCM(cek).decrypt(nonce, data[86:], None)
        self.assertEqual(clear[-1:], b"\x02")
        self.assertEqual(json.loads(clear[:-1]), dict(title="Review", body="Changes", url="#inbox"))

    def test_vapid_signed_origin(self):
        pem = webpush.generate_vapid_key()
        for url, aud in ((ENDPOINT, "https://push.example.org:8443"),
                         ("https://PUSH.example.org:443/a", "https://push.example.org")):
            value = webpush.vapid_authorization(url, pem, now=12345)
            self.assertRegex(value, r"^vapid t=[\w-]+\.[\w-]+\.[\w-]+, k=[\w-]+$")
            jwt, public = value.removeprefix("vapid t=").split(", k=")
            self.assertEqual(public, webpush.vapid_public_key(pem))
            key = self.ec.EllipticCurvePublicKey.from_encoded_point(self.ec.SECP256R1(), decode(public))
            header, claims, sig = jwt.split(".")
            self.assertEqual(json.loads(decode(header)), {"typ": "JWT", "alg": "ES256"})
            self.assertEqual(json.loads(decode(claims)), dict(aud=aud, exp=12345 + 43200, sub="mailto:noreply@localhost.invalid"))
            raw = decode(sig)
            self.assertEqual(len(raw), 64)
            der = self.crypto.utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
            key.verify(der, (header + "." + claims).encode("ascii"), self.ec.ECDSA(self.crypto.hashes.SHA256()))

    def test_key_validation(self):
        keys = dict(p256dh=UA, auth=AUTH)
        with patch.object(socket, "getaddrinfo", return_value=[address(PUBLIC)]):
            self.assertEqual(webpush.validate_subscription(dict(endpoint=ENDPOINT, keys=keys)), (ENDPOINT, UA, AUTH))
            for change in (dict(p256dh=webpush._b64(b"\x04" + bytes(64))), dict(p256dh=UA[:-1]),
                           dict(p256dh=webpush._b64(b"\x03" + bytes(64))), dict(auth=AUTH[:-1] + "h"),
                           dict(auth=AUTH + "="), dict(auth=AUTH[:-1]), dict(auth=UA), dict(auth=42)):
                with self.subTest(fields=change), self.assertRaises(ValueError):
                    webpush.validate_subscription(dict(endpoint=ENDPOINT, keys=keys | change))
