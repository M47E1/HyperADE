"""Wire-level vectors and state invariants for mesh v2. No other workspace package required."""

import hashlib
import hmac
import io
import struct
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from http.client import HTTPMessage
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hyperade_mesh_auth as mesh
from hyperade_mesh_auth import aead
from hyperade_mesh_auth.x25519 import shared_secret, x25519

HAS_CRYPTO = aead.is_available()
KEY = bytes(range(32))
SID = bytes(range(16))
TARGET = "/node/v1/test%2Fpart?x=1&y=2"
STREAM = 0x0102030405060708


def frames(**changes):
    args = {"key": KEY, "session_id": SID, "direction": 1, "method": "POST", "raw_target": TARGET,
            "status": 206, "stream_id": STREAM}
    return aead.FrameCipher(**(args | changes))


class BackendTests(unittest.TestCase):
    def test_optional_import(self):
        if sys.flags.no_site:
            self.assertFalse(HAS_CRYPTO)
        with patch.dict(sys.modules, {"cryptography.hazmat.primitives.ciphers.aead": None}):
            self.assertFalse(aead.is_available())
            with self.assertRaises(aead.CryptoUnavailableError):
                frames()

    def test_inner_headers_do_not_collapse_duplicates_or_trust_ambiguous_framing(self):
        wire = HTTPMessage()
        for key, value in aead.outer_headers({"content-type": "application/json", "Content-Length": "1"}, 1).items():
            wire[key] = value
        wire["X-Test"] = "first"
        wire["x-test"] = "second"
        inner = aead.inner_headers(wire)
        self.assertEqual((wire["Content-Length"], inner["Content-Length"], inner["Content-Type"]),
                         ("22", "1", "application/json"))
        self.assertEqual(inner.get_all("x-test"), ["first", "second"])
        for name in ("Content-Type", aead.INNER_LENGTH, aead.INNER_TYPE, "Content-Encoding"):
            wire[name] = "duplicate"
            with self.subTest(name=name), self.assertRaises(ValueError):
                aead.inner_headers(wire)
            del wire[name]
            if name != "Content-Encoding":
                wire[name] = aead.outer_headers({}, 1)[name]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.seed_a, self.seed_b = bytes(range(32)), bytes(range(32, 64))
        self.pub_a, self.pub_b = map(mesh.public_key_from_seed, (self.seed_a, self.seed_b))
        self.local, self.remote = mesh.SessionStore(), mesh.SessionStore()
        self.server = mesh.SessionAcceptor("b", self.seed_b, {"a": self.pub_a}.get, self.remote,
                                           clock=lambda: 123456)
        self.verifier = mesh.SessionMacVerifier(self.remote)

    def client(self, stamp=123456):
        return mesh.ClientHandshake("a", "b", self.seed_a, self.pub_b, self.local, clock=lambda: stamp, version=2)

    def connect(self):
        client = self.client()
        reply, server = self.server.accept(client.hello)
        return client.finish(reply), server

    def test_signed_transcript_hkdf_and_directional_keys(self):
        private_a, private_b = b"A" * 32, b"B" * 32
        with (patch("secrets.token_bytes", side_effect=[private_a, private_b]),
              patch("secrets.token_hex", return_value="cd" * 16)):
            client = self.client()
            reply, server = self.server.accept(client.hello)
        local = client.finish(reply)
        offer = ("hyperade-mesh-v2\ninitiator\na\nb\n123456\n" + "cd" * 16 + "\n" +
                 x25519(private_a).hex() + "\nchacha20-poly1305").encode("ascii")
        first = offer + mesh.sign(self.seed_a, offer)
        answer = ("hyperade-mesh-v2\nresponder\n" + hashlib.sha256(first).hexdigest() + "\n" +
                  x25519(private_b).hex() + "\n1800\nchacha20-poly1305").encode("ascii")
        self.assertEqual(bytes.fromhex(client.hello.signature), first[-64:])
        self.assertEqual(bytes.fromhex(reply.signature), mesh.sign(self.seed_b, answer))
        salt = hashlib.sha256(first + answer + bytes.fromhex(reply.signature)).digest()
        shared = shared_secret(private_a, x25519(private_b))
        prk = hmac.digest(salt, shared, "sha256")
        master = hmac.digest(prk, b"hyperade-mesh-v2 session\x01", "sha256")
        sid = hmac.digest(prk, master + b"hyperade-mesh-v2 session\x02", "sha256")[:16].hex()
        for session in (local, server):
            self.assertEqual((session.version, session.session_id, session.session_key), (2, sid, master))
        expected = tuple(hmac.digest(master, b"hyperade-mesh-v2 " + label, "sha256")
                         for label in (b"mac_i2r", b"mac_r2i", b"aead_i2r", b"aead_r2i"))
        self.assertEqual((local._send, local._receive, local.aead_i2r, local.aead_r2i), expected)
        self.assertEqual((server._receive, server._send, server.aead_i2r, server.aead_r2i), expected)
        self.assertEqual(len(set(expected)), 4)

    def test_negotiation_is_strict_and_single_use(self):
        offer = self.client().hello
        for changes in ({"version": 1}, {"version": 2.0}, {"ciphers": []}, {"ciphers": [aead.CIPHER, "other"]},
                        {"ciphers": ["other"]}, {"timestamp": 123456}, {"signature": "00" * 64}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.server.accept(replace(offer, **changes))
        with self.assertRaisesRegex(ValueError, "stale"):
            self.server.accept(self.client(123395).hello)
        self.server.accept(offer)
        with self.assertRaisesRegex(ValueError, "replay"):
            self.server.accept(offer)
        for changes in ({"cipher": "other"}, {"version": 1}, {"ttl_seconds": 60}, {"signature": "00" * 64}):
            client = self.client()
            reply, _ = self.server.accept(client.hello)
            with self.assertRaises(ValueError):
                client.finish(replace(reply, **changes))
            with self.assertRaises(ValueError):
                client.finish(reply)
        client = self.client()
        reply, _ = self.server.accept(client.hello)
        with self.assertRaises(ValueError):
            client.finish(mesh.ServerHello(reply.ephemeral, reply.ttl_seconds, reply.signature))
        with self.assertRaises(TypeError):
            mesh.ClientHello(**asdict(offer))

    def test_stream_id_bound_to_mac_no_replay_or_skips_from_bad_mac(self):
        session, _ = self.connect()
        path = "POST", TARGET, b"body"
        headers = mesh.sign_session_request(session, *path)
        name = aead.HEADER_STREAM_ID
        self.assertEqual(headers[name], "1")
        for value in ("", "0", "-1", "01", " 1", "+1", "1\n", "9" * 100, str(1 << 60), "1000000"):
            with self.subTest(value=value):
                self.assertFalse(self.verifier.verify(headers | {name: value}, *path).ok)
        self.assertFalse(self.verifier.verify({k: v for k, v in headers.items() if k != name}, *path).ok)
        self.assertFalse(self.verifier.verify(headers | {name.lower(): "1"}, *path).ok)
        self.assertFalse(self.verifier.verify(headers, "POST", TARGET, b"modified").ok)
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(lambda _: self.verifier.verify(headers, *path).ok, range(20))), 1)
        # A different valid MAC with a fresh nonce cannot make the same stream ID acceptable again.
        other = replace(session, _streams=type(session._streams)())
        self.assertEqual(self.verifier.verify(mesh.sign_session_request(other, *path), *path).error, "replay")

    def test_4096_bit_window_handles_reordering_and_large_jumps(self):
        session, _ = self.connect()
        streams = session._streams
        for invalid in (0, -1, True, 1 << 60):
            self.assertFalse(streams.admit(invalid))
        for value, valid in ((5, True), (3, True), (5, False), (4100, True), (5, False), (4, False),
                             (4101, True), (6, True), (6, False), (1 << 59, True), (4101, False),
                             ((1 << 59) - 4095, True), ((1 << 59) - 4096, False)):
            self.assertEqual(streams.admit(value), valid, value)
            self.assertLessEqual(streams.bits.bit_length(), 4096)

    def test_concurrent_allocation_and_exhaustion(self):
        session, _ = self.connect()

        def allocate(_):
            return int(mesh.sign_session_request(session, "GET", TARGET)[aead.HEADER_STREAM_ID])

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sorted(pool.map(allocate, range(256))), list(range(1, 257)))
        session._streams.next_stream_id = (1 << 60) - 1
        self.assertEqual(allocate(0), (1 << 60) - 1)
        with self.assertRaises(mesh.StreamExhausted):
            allocate(0)
        self.assertIsNone(self.local.get(session.session_id))


@unittest.skipUnless(HAS_CRYPTO, "optional cryptography backend required")
class FrameTests(unittest.TestCase):
    def test_rfc8439_section_2_8_2(self):
        cipher, _ = aead._backend(bytes(range(0x80, 0xa0)))
        nonce = bytes.fromhex("070000004041424344454647")
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        plaintext = bytes.fromhex(
            "4c616469657320616e642047656e746c656d656e206f662074686520636c617373206f66202739393a2049662049"
            "20636f756c64206f6666657220796f75206f6e6c79206f6e652074697020666f722074686520667574757265"
            "2c2073756e73637265656e20776f756c642062652069742e")
        sealed = bytes.fromhex(
            "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6"
            "3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36"
            "92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc"
            "3ff4def08e4b7a9de576d26586cec64b61161ae10b594f09e26a7e902ecbd0600691")
        self.assertEqual(cipher.encrypt(nonce, plaintext, aad), sealed)
        self.assertEqual(cipher.decrypt(nonce, sealed, aad), plaintext)

    def test_nonce_aad_and_every_wire_byte(self):
        block = b"test"
        sealed = frames().seal(block, final=True)
        fields = (b"hyperade-aead-v2", SID, b"\x01", b"POST", TARGET.encode(), b"\x00\xce",
                  STREAM.to_bytes(8, "big"), bytes(4), b"\x01", b"\0\0\0\x04")
        aad = b"".join(len(item).to_bytes(4, "big") + item for item in fields)
        cipher, _ = aead._backend(KEY)
        nonce = STREAM.to_bytes(8, "big") + bytes(4)
        self.assertEqual(sealed, b"\x01\0\0\0\x04" + cipher.encrypt(nonce, block, aad))
        for i in range(len(sealed)):
            tampered = bytearray(sealed)
            tampered[i] ^= 1
            with self.subTest(index=i), self.assertRaises(ValueError):
                frames().reader(io.BytesIO(tampered)).read()
        for changes in ({"session_id": SID[::-1]}, {"direction": 0}, {"method": "GET"},
                        {"raw_target": TARGET[:-1]}, {"status": 200}, {"stream_id": STREAM + 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                frames(**changes).reader(io.BytesIO(sealed)).read()
        for i in range(len(aad)):
            bad = aad[:i] + bytes([aad[i] ^ 1]) + aad[i+1:]
            packet = sealed[:5] + cipher.encrypt(nonce, block, bad)
            with self.subTest(aad_index=i), self.assertRaises(ValueError):
                frames().reader(io.BytesIO(packet)).read()

    def test_empty_maximum_and_multiframe_bodies(self):
        for size in (0, 1, 262144, 262145, 3 * 262144):
            data = b"x" * size
            parts = list(frames().encode(data, size))
            self.assertTrue(all(len(p) <= 262165 for p in parts))
            self.assertEqual([p[0] for p in parts], [0] * (len(parts) - 1) + [1])
            wire = b"".join(parts)
            self.assertEqual(len(wire), int(aead.outer_headers({}, size)["Content-Length"]))
            stream = io.BytesIO(wire + b"next request")
            self.assertEqual(frames().reader(stream, wire_length=len(wire), length=size).read(), data)
            self.assertEqual(stream.read(), b"next request")
        with self.assertRaises(ValueError):
            frames().seal(bytes(262145))

    def test_final_truncation_trailing_bytes_and_sequence(self):
        sender = frames()
        first, second, last = sender.seal(b"abc"), sender.seal(b"def"), sender.seal(b"", final=True)
        wire = first + second + last
        self.assertEqual(frames().reader(io.BytesIO(wire), length=6).read(6), b"abcdef")
        with self.assertRaises(ValueError):
            sender.seal(b"more")
        for data in (b"", first, first + second, wire[:-1], wire + b"x", wire + last, second + first + last,
                     first + first + last, first + last):
            for length in (None, len(data)):
                with self.subTest(size=len(data), length=length), self.assertRaises(ValueError):
                    frames().reader(io.BytesIO(data), wire_length=length, length=6).read(6)
        for length in (5, 7):
            with self.assertRaises(ValueError):
                frames().reader(io.BytesIO(wire), length=length).read()
        sender = frames()
        sender._seq = (1 << 31) - 1
        sender.seal(b"last")
        with self.assertRaises(ValueError):
            sender.seal(b"", final=True)
        receiver = frames()
        receiver._seq = 1 << 31
        with self.assertRaises(ValueError):
            receiver.reader(io.BytesIO(wire)).read()

    def test_bad_header_rejected_before_payload_read(self):
        class HeaderOnly(io.BytesIO):
            def read(self, count):
                if self.tell() or count != 5:
                    raise AssertionError("Read past the frame header")
                return super().read(count)

        for flags, size in ((2, 1), (0xff, 0), (0, 262145), (1, 0xffffffff)):
            with self.subTest(flags=flags, size=size), self.assertRaises(ValueError):
                frames().reader(HeaderOnly(struct.pack(">BI", flags, size))).read()
