import hashlib
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hyperade_mesh_auth import (  # noqa: E402
    HEADER_MAC, HEADER_NODE_ID, HEADER_NONCE, HEADER_SIGNATURE, HEADER_TARGET_NODE, HEADER_TIMESTAMP,
    ClientHandshake, MeshVerifier, PairingCodeManager, SessionAcceptor, SessionMacVerifier, SessionStore,
    backend_name, format_public_key, generate_keypair, hkdf_sha256, is_allowed_ip,
    parse_public_key, public_key_from_seed, sign, sign_request, sign_session_request, verify,
)
from hyperade_mesh_auth.cng import verify_cng  # noqa: E402
from hyperade_mesh_auth.ed25519 import L, _fast  # noqa: E402
from hyperade_mesh_auth.x25519 import shared_secret, x25519  # noqa: E402

hx = bytes.fromhex
PURE = "pure-python"
# RFC 8032 section 7.1: seed, public key, message, signature.
VECTORS = (
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
     "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
     "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
     "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
)
SEED_A, PUBLIC_A, _, SIG_A = map(hx, VECTORS[0])
SEED_B, PUBLIC_B = map(hx, VECTORS[1][:2])
NODE_A, NODE_B = "node-a", "node-b"


class Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        return self.value


class PrimitiveTests(unittest.TestCase):
    def test_rfc8032_pure_python_vectors(self):
        self.assertEqual(backend_name(PURE), PURE)
        for index, row in enumerate(VECTORS, 1):
            seed, public, message, signature = map(hx, row)
            with self.subTest(vector=index):
                self.assertEqual(public_key_from_seed(seed, backend=PURE), public)
                self.assertEqual(sign(seed, message, backend=PURE), signature)
                self.assertTrue(verify(public, message, signature, backend=PURE))

    def test_default_backend_falls_back_once_without_cryptography(self):
        actual_import = __import__
        probes = []

        def without_cryptography(name, *args, **kwargs):
            if name == "cryptography" or name.startswith("cryptography."):
                probes.append(name)
                raise ModuleNotFoundError("optional backend is not installed", name=name)
            return actual_import(name, *args, **kwargs)

        _fast.cache_clear()
        self.addCleanup(_fast.cache_clear)
        with (patch("builtins.__import__", side_effect=without_cryptography),
              patch("hyperade_mesh_auth.ed25519.secrets.token_bytes", return_value=SEED_A)):
            self.assertEqual(backend_name(), PURE)
            self.assertEqual(backend_name("auto"), PURE)
            self.assertEqual(generate_keypair(), generate_keypair(backend=PURE))
            self.assertEqual(public_key_from_seed(SEED_A), public_key_from_seed(SEED_A, backend=PURE))
            self.assertEqual(sign(SEED_A, b""), sign(SEED_A, b"", backend=PURE))
            self.assertTrue(verify(PUBLIC_A, b"", SIG_A))
            self.assertFalse(verify(PUBLIC_A, b"tampered", SIG_A))
        self.assertEqual(probes, ["cryptography.hazmat.primitives.asymmetric"])

    def test_optional_fast_backend_if_present(self):
        if backend_name() != "cryptography":
            self.skipTest("optional backend is not installed")
        for seed, public, message, signature in (tuple(map(hx, row)) for row in VECTORS):
            self.assertEqual(public_key_from_seed(seed), public)
            self.assertEqual(sign(seed, message), signature)
            self.assertTrue(verify(public, message, sign(seed, message, backend=PURE)))
            self.assertTrue(verify(public, message, sign(seed, message), backend=PURE))

    def test_rejects_malleability_invalid_points_and_tampering(self):
        scalar = int.from_bytes(SIG_A[32:], "little")
        self.assertFalse(verify(PUBLIC_A, b"", SIG_A[:32] + (scalar + L).to_bytes(32, "little")))
        self.assertFalse(verify(PUBLIC_A, b"", SIG_A[:32] + L.to_bytes(32, "little")))
        self.assertFalse(verify(PUBLIC_A, b"tampered", SIG_A))
        self.assertFalse(verify(PUBLIC_B, b"", SIG_A))
        self.assertFalse(verify(PUBLIC_A, b"", bytes([SIG_A[0] ^ 1]) + SIG_A[1:]))
        identity = b"\x01" + bytes(31)
        for invalid in (b"", b"\xff" * 32, identity, identity[:-1] + b"\x80", bytes(32)):
            self.assertFalse(verify(invalid, b"", SIG_A))
        self.assertFalse(verify(PUBLIC_A, b"", b"\xff" * 32 + SIG_A[32:]))
        self.assertFalse(verify(PUBLIC_A, b"", SIG_A[:-1]))

    def test_public_key_text_and_generation(self):
        seed, public = generate_keypair()
        self.assertEqual(len(seed), 32)
        self.assertEqual(public, public_key_from_seed(seed))
        text = format_public_key(public)
        self.assertEqual(parse_public_key(text), public)
        for bad in (text + "=", text.replace(":", ":\n"), "ed25519:" + "!" * 44, text[8:]):
            with self.assertRaises(ValueError):
                parse_public_key(bad)

    def test_rfc7748_section_5_2_vectors(self):
        vectors = (
            ("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4",
             "e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c",
             "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552"),
            ("4b66e9d4d1b4673c5ad22691957d6af5c11b6421e0ea01d42ca4169e7918ba0d",
             "e5210f12786811d3f4b7959d0538ae2c31dbe7106fc03c3efc4cd549c715a493",
             "95cbde9476e8907d7aade45cb4b873f88b595a68799fa152e6f8f7647aac7957"),
        )
        for scalar, u, expected in (tuple(map(hx, vector)) for vector in vectors):
            self.assertEqual(x25519(scalar, u), expected)
            self.assertEqual(x25519(scalar, u[:-1] + bytes([u[-1] ^ 0x80])), expected)

    def test_rfc7748_section_6_1_shared_secret_and_low_order(self):
        a = hx("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
        b = hx("5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb")
        pub_a = hx("8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a")
        pub_b = hx("de9edb7d7b7dc1b4d35b61c2ece435373f8343c85b78674dadfc7e146f882b4f")
        shared = hx("4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742")
        self.assertEqual(x25519(a), pub_a)
        self.assertEqual(x25519(b), pub_b)
        self.assertEqual(shared_secret(a, pub_b), shared)
        self.assertEqual(shared_secret(b, pub_a), shared)
        for invalid in (bytes(32), b"\x01" + bytes(31), (2**255 - 19).to_bytes(32, "little")):
            with self.assertRaises(ValueError):
                shared_secret(a, invalid)

    def test_rfc5869_case_1(self):
        key = hkdf_sha256(b"\x0b" * 22, salt=bytes(range(13)), info=bytes(range(0xf0, 0xfa)), length=42)
        self.assertEqual(key, hx("3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
                                 "34007208d5b887185865"))
        with self.assertRaises(ValueError):
            hkdf_sha256(b"key", length=255 * 32 + 1)

    def test_cng_guard(self):
        self.assertFalse(verify_cng(0, b"data", b"signature"))
        if os.name != "nt":
            self.assertFalse(verify_cng(1, b"data", b"signature"))


class MeshVerifierTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.verifier = MeshVerifier({NODE_A: PUBLIC_A}.get, clock=self.clock, max_nonces=2)

    def headers(self, timestamp=None, nonce=None, **kwargs):
        return sign_request(NODE_A, SEED_A, "POST", "/api/test?x=1", b"body",
                            timestamp=self.clock() if timestamp is None else timestamp, nonce=nonce, **kwargs)

    def check(self, headers, body=b"body"):
        return self.verifier.verify(headers, "POST", "/api/test?x=1", body)

    def test_canonical_message_valid_request_and_replay(self):
        nonce = "7a" * 16
        headers = self.headers(nonce=nonce)
        digest = hashlib.sha256(b"body").hexdigest()
        reference = f"hyperade-mesh-v1\nPOST\n/api/test?x=1\n1000\n{nonce}\n{digest}".encode("utf-8")
        self.assertEqual(headers[HEADER_SIGNATURE], "ed25519:" + sign(SEED_A, reference).hex())
        self.assertFalse(self.check(headers, b"tampered").ok)
        self.assertEqual(self.check({k.lower(): v for k, v in headers.items()}).node_id, NODE_A)
        self.assertEqual(self.check(headers).error, "replay")
        self.assertEqual(self.check(self.headers(nonce=nonce.upper())).error, "replay")

    def test_timestamp_and_header_validation(self):
        for stamp in (939, 1061):
            self.assertEqual(self.check(self.headers(stamp)).error, "timestamp_out_of_window")
        self.assertTrue(self.check(self.headers(940)).ok)
        self.assertTrue(self.check(self.headers(1060)).ok)
        headers = self.headers()
        self.assertEqual(self.check({**headers, HEADER_NODE_ID.lower(): NODE_A}).error, "invalid_headers")
        self.assertEqual(self.check({**headers, HEADER_NODE_ID: "invalid/id"}).error, "invalid_headers")
        self.assertEqual(self.check({**headers, HEADER_TIMESTAMP: "1000\n"}).error, "invalid_headers")
        self.assertEqual(self.check({**headers, HEADER_NONCE: "z" * 32}).error, "invalid_headers")
        self.assertEqual(self.check({**headers, HEADER_NODE_ID: "unknown"}).error, "unknown_node")

    def test_strict_http_methods(self):
        headers = self.headers()
        for method in ("post", "PoST", "POST1", "POST-", "POST ", "G\u00c9T", ""):
            with self.subTest(method=method):
                with self.assertRaises(ValueError):
                    sign_request(NODE_A, SEED_A, method, "/")
                self.assertEqual(self.verifier.verify(headers, method, "/api/test?x=1", b"body").error,
                                 "invalid_request")
        self.assertTrue(self.check(headers).ok)

    def test_request_target_is_required_and_signed_for_configured_verifiers(self):
        def verifier(node):
            return MeshVerifier({NODE_A: PUBLIC_A}.get, clock=self.clock, expected_node_id=node)

        def check(receiver, headers):
            return receiver.verify(headers, "POST", "/api/test?x=1", b"body")

        second = "node-c"
        bound = self.headers(target_node_id=NODE_B)
        first, other = verifier(NODE_B), verifier(second)
        self.assertEqual(bound[HEADER_TARGET_NODE], NODE_B)
        self.assertEqual(check(first, self.headers()).error, "wrong_target_node")
        self.assertEqual(check(other, bound).error, "wrong_target_node")
        self.assertEqual(check(other, {**bound, HEADER_TARGET_NODE: second}).error, "invalid_signature")
        self.assertEqual(check(first, {**bound, HEADER_TARGET_NODE.lower(): NODE_B}).error, "invalid_headers")
        self.assertEqual(self.check({k: v for k, v in bound.items() if k != HEADER_TARGET_NODE}).error,
                         "invalid_signature")
        self.assertTrue(self.check(bound).ok)
        self.assertTrue(check(first, bound).ok)
        self.assertEqual(check(first, bound).error, "replay")

    def test_bounded_cache_evicts_only_expired_nonces(self):
        first, second, third = (self.headers() for _ in range(3))
        self.assertTrue(self.check(first).ok)
        self.assertTrue(self.check(second).ok)
        self.assertEqual(self.check(third).error, "replay_cache_full")
        self.assertEqual(self.check(first).error, "replay")
        self.clock.value += 60
        self.assertEqual(self.check(first).error, "replay")
        self.clock.value += 1
        self.assertTrue(self.check(self.headers()).ok)
        self.assertTrue(self.check(self.headers()).ok)
        self.assertEqual(self.check(self.headers()).error, "replay_cache_full")

    def test_cidrs(self):
        for address in ("127.4.5.6", "100.64.0.0", "100.127.255.255"):
            self.assertTrue(is_allowed_ip(address))
        for address in ("100.63.255.255", "100.128.0.0", "192.168.1.2", "::1", "bad"):
            self.assertFalse(is_allowed_ip(address))
        self.assertTrue(is_allowed_ip("::1", ("::1/128",)))


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.manager = PairingCodeManager(NODE_A, "Workstation", format_public_key(PUBLIC_A), clock=self.clock)
        self.peer = {"id": NODE_B, "name": "Laptop", "public_key": format_public_key(PUBLIC_B),
                     "tailscale_ip": "100.64.0.8", "port": 18089}

    def test_redeem_once_and_leading_zero(self):
        with patch("hyperade_mesh_auth.pairing.secrets.randbelow", return_value=0):
            challenge = self.manager.issue()
        self.assertEqual(challenge.code, "000000")
        self.assertEqual(challenge.expires_in, 60)
        result = self.manager.redeem(challenge.code, self.peer)
        self.assertTrue(result["paired"])
        self.assertEqual(result["local"]["id"], NODE_A)
        self.assertEqual(result["peer"], self.peer)
        self.assertFalse(self.manager.redeem(challenge.code, self.peer)["paired"])

    def test_expiry_reissue_and_peer_validation(self):
        code = self.manager.issue().code
        self.clock.value += 60
        self.assertFalse(self.manager.redeem(code, self.peer)["paired"])
        new = self.manager.issue().code
        self.assertNotEqual(code, new)
        self.assertFalse(self.manager.redeem(code, self.peer)["paired"])
        self.assertFalse(self.manager.redeem(new, {**self.peer, "port": True})["paired"])
        self.assertFalse(self.manager.redeem(new, {**self.peer, "tailscale_ip": "8.8.8.8"})["paired"])
        self.assertFalse(self.manager.redeem(new, {**self.peer, "public_key": "bad"})["paired"])
        self.assertTrue(self.manager.redeem(new, self.peer)["paired"])

    def test_five_bad_attempts_revoke(self):
        code = self.manager.issue().code
        wrong = "000000" if code != "000000" else "999999"
        for _ in range(5):
            self.assertFalse(self.manager.redeem(wrong, self.peer)["paired"])
        self.assertFalse(self.manager.redeem(code, self.peer)["paired"])
        self.assertTrue(self.manager.redeem(self.manager.issue().code, self.peer)["paired"])

    def test_default_remains_tailnet_only_including_ipv6(self):
        code = self.manager.issue().code
        for ip in ("127.0.0.1", "192.168.1.8", "fd00::8"):
            self.assertEqual(self.manager.redeem(code, dict(self.peer, tailscale_ip=ip)),
                             {"paired": False, "error": "invalid_peer"})
        self.assertTrue(self.manager.redeem(code, dict(self.peer, tailscale_ip="fd7a:115c:a1e0::8"))["paired"])

    def test_pairing_with_explicit_private_lan_and_loopback(self):
        manager = PairingCodeManager(NODE_A, "Workstation", format_public_key(PUBLIC_A),
                                     allowed_cidrs=["192.168.1.0/24", "fd12::/64", "127.0.0.0/8", "::1/128"])
        code = manager.issue().code
        self.assertFalse(manager.redeem(code, self.peer)["paired"])
        self.assertFalse(manager.redeem(code, dict(self.peer, tailscale_ip="192.168.2.8"))["paired"])
        self.assertTrue(manager.redeem(code, dict(self.peer, tailscale_ip="192.168.1.8"))["paired"])
        for ip in ("fd12::8", "127.0.0.1", "::1"):
            self.assertTrue(manager.redeem(manager.issue().code, dict(self.peer, tailscale_ip=ip))["paired"])

    def test_extra_lan_keeps_both_default_tailnet_prefixes_and_current_override(self):
        manager = PairingCodeManager(NODE_A, "Workstation", format_public_key(PUBLIC_A),
                                     extra_lan_cidrs=("192.168.1.0/24",))
        for ip in ("100.64.0.8", "fd7a:115c:a1e0::8", "192.168.1.8"):
            self.assertTrue(manager.redeem(manager.issue().code, dict(self.peer, tailscale_ip=ip))["paired"])
        with patch("hyperade_mesh_auth.pairing._TAILNET", ("127.0.0.0/8",)):
            for ip in ("127.0.0.1", "192.168.1.8"):
                self.assertTrue(manager.redeem(manager.issue().code, dict(self.peer, tailscale_ip=ip))["paired"])
            self.assertFalse(manager.redeem(manager.issue().code, self.peer)["paired"])
        self.assertFalse(manager.redeem(manager.issue().code, dict(self.peer, tailscale_ip="127.0.0.1"))["paired"])

    def test_extra_lan_rejects_loopback_and_unsafe_networks(self):
        for cidr in ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "0.0.0.0/0", "::/0", "8.8.8.0/24"):
            with self.subTest(cidr=cidr), self.assertRaises(ValueError):
                PairingCodeManager(NODE_A, "Workstation", format_public_key(PUBLIC_A), extra_lan_cidrs=(cidr,))

    def test_unsafe_pairing_prefix_rejected_as_a_whole(self):
        for unsafe in ("0.0.0.0/0", "::/0", "8.8.8.0/24", "2001:4860::/32",
                       "192.168.0.0/15", "100.0.0.0/8", "fc00::/6", "224.0.0.0/4",
                       "ff00::/8", "0.0.0.0/32", "::/128", "169.254.0.0/16", "2001:db8::/32"):
            with self.subTest(cidr=unsafe), self.assertRaises(ValueError):
                PairingCodeManager(NODE_A, "Workstation", format_public_key(PUBLIC_A),
                                   allowed_cidrs=("10.0.0.0/8", unsafe))


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.wall, self.monotonic = Clock(), Clock(0)
        self.a_store = SessionStore(clock=self.monotonic)
        self.b_store = SessionStore(clock=self.monotonic, max_sessions=2)
        self.server = SessionAcceptor(NODE_B, SEED_B, {NODE_A: PUBLIC_A}.get, self.b_store, clock=self.wall)
        self.mac = SessionMacVerifier(self.b_store, clock=self.wall, max_nonces=2)

    def client(self, public=PUBLIC_B):
        return ClientHandshake(NODE_A, NODE_B, SEED_A, public, self.a_store, clock=self.wall)

    def connect(self):
        client = self.client()
        reply, server_session = self.server.accept(client.hello)
        return client.finish(reply), server_session

    def test_round_trip_expiry_replay_and_reflection(self):
        a, b = self.connect()
        self.assertEqual(a.session_id, b.session_id)
        self.assertEqual(a.session_key, b.session_key)
        self.assertEqual(len(a.session_key), 32)
        self.assertEqual(a.ttl_seconds, 1800)
        headers = sign_session_request(a, "POST", "/api/test", b"body", timestamp=self.wall())
        opposite = SessionMacVerifier(self.a_store, clock=self.wall)
        self.assertEqual(opposite.verify(headers, "POST", "/api/test", b"body").error, "invalid_mac")
        reply_headers = sign_session_request(b, "POST", "/api/test", b"reply", timestamp=self.wall())
        self.assertEqual(opposite.verify(reply_headers, "POST", "/api/test", b"reply").node_id, NODE_B)
        self.assertEqual(self.mac.verify(headers, "POST", "/api/test", b"wrong").error, "invalid_mac")
        self.assertEqual(self.mac.verify(headers, "POST", "/api/test", b"body").node_id, NODE_A)
        self.assertEqual(self.mac.verify(headers, "POST", "/api/test", b"body").error, "replay")
        self.monotonic.value = 1800
        self.assertEqual(self.mac.verify(headers, "POST", "/api/test", b"body").error, "unknown_or_expired_session")

    def test_revoke_peer_removes_only_its_sessions(self):
        sender, victim = self.connect()
        _, separate = self.connect()
        self.b_store.revoke(separate.session_id)
        separate = replace(separate, peer_id="other")
        self.b_store._put(separate, self.monotonic())
        self.assertEqual(self.b_store.revoke_peer(NODE_A), 1)
        self.assertEqual(self.b_store.revoke_peer(NODE_A), 0)
        self.assertIsNone(self.b_store.get(victim.session_id))
        self.assertIs(self.b_store.get(separate.session_id), separate)
        headers = sign_session_request(sender, "GET", "/", timestamp=self.wall())
        self.assertEqual(self.mac.verify(headers, "GET", "/").error, "unknown_or_expired_session")

    def test_session_mac_requires_strict_http_method(self):
        session, _ = self.connect()
        headers = sign_session_request(session, "POST", "/", timestamp=self.wall())
        for method in ("post", "PoST", "POST1", "POST-"):
            with self.assertRaises(ValueError):
                sign_session_request(session, method, "/", timestamp=self.wall())
            self.assertEqual(self.mac.verify(headers, method, "/").error, "invalid_request")
        self.assertTrue(self.mac.verify(headers, "POST", "/").ok)

    def test_expired_non_head_session_is_reused_before_fifo_eviction(self):
        _, first = self.connect()
        _, second = self.connect()
        self.assertTrue(self.b_store.revoke(second.session_id))
        self.b_store._put(replace(second, ttl_seconds=1), self.monotonic())
        self.monotonic.value = 2
        _, third = self.connect()
        self.assertIs(self.b_store.get(first.session_id), first)
        self.assertIsNone(self.b_store.get(second.session_id))
        self.assertIs(self.b_store.get(third.session_id), third)

    def test_handshake_signatures_freshness_low_order_and_single_use(self):
        client = self.client()
        for bad in (replace(client.hello, responder=NODE_A), replace(client.hello, ephemeral="00" * 32)):
            with self.assertRaises(ValueError):
                self.server.accept(bad)
        reply, _ = self.server.accept(client.hello)
        with self.assertRaisesRegex(ValueError, "replay"):
            self.server.accept(client.hello)
        with self.assertRaises(ValueError):
            client.finish(replace(reply, ttl_seconds=reply.ttl_seconds - 1))
        with self.assertRaises(ValueError):
            client.finish(reply)
        malformed = self.client()
        low = replace(malformed.hello, ephemeral="00" * 32)
        low = replace(low, signature=sign(SEED_A, low._message()).hex())
        with self.assertRaisesRegex(ValueError, "X25519"):
            self.server.accept(low)
        wrong_peer_key = self.client(public=PUBLIC_A)
        reply, _ = self.server.accept(wrong_peer_key.hello)
        with self.assertRaisesRegex(ValueError, "server handshake authentication failed"):
            wrong_peer_key.finish(reply)
        delayed = self.client()
        self.wall.value += 61
        with self.assertRaisesRegex(ValueError, "stale"):
            self.server.accept(delayed.hello)
        timeout = self.client()
        reply, _ = self.server.accept(timeout.hello)
        self.monotonic.value += 60
        with self.assertRaisesRegex(ValueError, "expired"):
            timeout.finish(reply)

    def test_stream_modes_tamper_concurrent_replay_and_window(self):
        session, _ = self.connect()
        digest = hashlib.sha256(b"chunk").hexdigest()
        headers = sign_session_request(session, "PUT", "/drop-v2/part/1", timestamp=self.wall(), content_sha256=digest)
        args = (headers, "PUT", "/drop-v2/part/1")
        self.assertEqual(self.mac.verify(*args, b"chunk").error, "invalid_mac")
        self.assertEqual(self.mac.verify(*args, metadata_sha256=digest).error, "invalid_mac")
        self.assertEqual(self.mac.verify(*args, content_sha256="00" * 32).error, "invalid_mac")

        def submit(_index):
            return self.mac.verify(*args, content_sha256=digest).ok

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(submit, range(16))), 1)
        meta = sign_session_request(session, "PUT", "/drop-v2/part/2", timestamp=self.wall(), metadata_sha256=digest)
        self.assertTrue(self.mac.verify(meta, "PUT", "/drop-v2/part/2", metadata_sha256=digest).ok)
        fresh = sign_session_request(session, "PUT", "/drop-v2/part/3", timestamp=self.wall())
        self.assertEqual(self.mac.verify(fresh, "PUT", "/drop-v2/part/3").error, "replay_cache_full")
        self.assertEqual(self.mac.verify({**fresh, HEADER_MAC.lower(): fresh[HEADER_MAC]}, "PUT", "/").error,
                         "invalid_headers")
        self.wall.value += 61
        self.assertEqual(self.mac.verify(*args, content_sha256=digest).error, "timestamp_out_of_window")
        future = sign_session_request(session, "PUT", "/", timestamp=self.wall() + 61)
        self.assertEqual(self.mac.verify(future, "PUT", "/").error, "timestamp_out_of_window")

    def test_distinct_ephemerals_revoke_and_fifo_eviction(self):
        first, _ = self.connect()
        second, _ = self.connect()
        third, _ = self.connect()
        self.assertEqual(len({first.session_key, second.session_key, third.session_key}), 3)
        self.assertIsNone(self.b_store.get(first.session_id))
        self.assertTrue(self.b_store.revoke(second.session_id))
        self.assertFalse(self.b_store.revoke(second.session_id))
        for session in (first, second):
            headers = sign_session_request(session, "GET", "/", timestamp=self.wall())
            self.assertEqual(self.mac.verify(headers, "GET", "/").error, "unknown_or_expired_session")
        headers = sign_session_request(third, "GET", "/", timestamp=self.wall())
        self.assertTrue(self.mac.verify(headers, "GET", "/").ok)


if __name__ == "__main__":
    unittest.main()
