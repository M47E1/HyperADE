# HyperADE Mesh Auth

Copy this directory as-is and put it on `PYTHONPATH` (or copy the
`hyperade_mesh_auth/` import directory alongside your app). Python 3.10+;
no packages to install. Ed25519 defaults to `backend="auto"`: it uses
`cryptography` when importable and otherwise caches the fallback to the
standard-library implementation without probing again. `backend_name()` reports
the default selection. Use `backend="pure-python"` to bypass detection.

## Pair and establish a session

Generate one Ed25519 key per node with `generate_keypair()` → `(seed, public)`.
Keep seeds private and pin each peer public key to one unique node ID.
`PairingCodeManager.issue()` opens a 60-second pairing window; `redeem(code,
peer)` validates `id`, `name`, `public_key` (`ed25519:<base64>`), `tailscale_ip`
and `port`. Five failures revoke the code. Exchange and confirm descriptors
using an authenticated transport or another trusted channel, bind the address
to the transport identity, and persist the approved peer in your own registry.
A six-digit code is not a substitute for secure transport or key ownership.

```python
from hyperade_mesh_auth import (
    ClientHandshake, SessionAcceptor, SessionMacVerifier, SessionStore,
    generate_keypair, sign_session_request,
)

a_seed, a_pub = generate_keypair()
b_seed, b_pub = generate_keypair()
a_store, b_store = SessionStore(), SessionStore()
server = SessionAcceptor("node-b", b_seed, {"node-a": a_pub}.get, b_store)
client = ClientHandshake("node-a", "node-b", a_seed, b_pub, a_store)

# One exchange over your transport. Serialize only ClientHello and ServerHello
# (e.g. dataclasses.asdict and the corresponding constructors), never Session.
reply, _ = server.accept(client.hello)
session = client.finish(reply)

verifier = SessionMacVerifier(b_store)
headers = sign_session_request(session, "POST", "/api/items?view=all", b"data")
result = verifier.verify(headers, "POST", "/api/items?view=all", b"data")
assert result.ok and result.node_id == "node-a"
```

Both hellos are signed; fresh ephemeral X25519 shares and HKDF-SHA256 derive
a 32-byte session key and a session ID. Opposite directions use different MAC
keys. A server gets proof of client session-key possession with the first
verified MAC, not from the client hello alone. Sessions default to 1800
seconds, expire on monotonic clocks, support `store.revoke(session_id)`, and
evict the oldest session at capacity. Rehandshake on expiry or eviction.

## Requests and streaming

- Sign the exact raw path and query (no decoding or normalization) with an
  uppercase ASCII method (`[A-Z]+`). For Ed25519 recipient binding, send
  `target_node_id=` when signing and configure `expected_node_id=` on
  the receiver; that receiver rejects missing or mismatched target headers. Provide
  all header occurrences to the verifier so it can reject duplicates.
- API mode MACs bind `sha256(body)`. For chunked transfers, both sides can pass
  `content_sha256=` using the lowercase digest computed during streaming. If
  verifying a declared digest ahead of time, hash the bytes while receiving
  and compare before committing effects. `metadata_sha256=` binds only agreed
  canonical metadata, not the payload bytes; include chunk ID/order/content
  digest in the metadata as appropriate. The three modes are not interchangeable.
- Share one verifier and acceptor per process/trust domain. The wall-clock
  window is ±60 seconds by default. Live nonces are not evicted on overload;
  size the replay cache for the full timestamp window and reject or rate-limit
  when it fills. Multiple serving processes need shared replay enforcement
  or strict routing isolation. `sign_request` / `MeshVerifier` are for
  low-frequency control requests. `is_allowed_ip` is a separate network filter.
- This is authentication, not encryption. Use protected transport, keep keys
  out of logs, and do not use the pure-Python curve code where constant-time
  private-key operations or guaranteed memory erasure are required. The
  opt-in Windows `cng.verify_cng` takes a caller-owned `BCRYPT_KEY_HANDLE`
  and uses its provider algorithm; it is not a raw Ed25519 backend.

Run from this directory: `python -B -X utf8 -m unittest discover -s tests -v`.
Vectors: [RFC 8032 §7.1](https://www.rfc-editor.org/rfc/rfc8032.html#section-7.1),
[RFC 7748 §5.2 and §6.1](https://www.rfc-editor.org/rfc/rfc7748.html#section-5.2),
and [RFC 5869 Appendix A.1](https://www.rfc-editor.org/rfc/rfc5869.html#appendix-A.1).
