# HyperADE Loopback Auth

Copy this directory as-is and put it on `PYTHONPATH` (or copy the
`hyperade_loopback_auth/` import directory alongside your app). Python 3.10+;
no packages to install.

```python
from hyperade_loopback_auth import BrowserSessions, browser_ticket, create

token = create()  # server startup; replaces the previous published token
sessions = BrowserSessions()  # keep one per server process
# Client: ticket = browser_ticket(host="127.0.0.1", port=18089)
```

- `create()` and `current()` use the platform state directory by default.
  An explicit path is supported; its parent must be app-controlled. On POSIX
  the direct parent must be owned by the process user with mode `0700`; on
  Windows, use a local volume with persistent ACLs. Symlink/reparse paths and
  multiply linked files are rejected. `create(isolated=True)` never writes;
  only that mode reads the optional `HYPERADE_LOOPBACK_TOKEN` override.
- Bind your HTTP server to loopback. Implement `GET /api/health`: return
  `200`, one `X-HyperADE-Proof` computed with `proof(token, nonce)`, a fixed
  `Content-Length` of 1–4096 bytes, and keep the connection open. The nonce
  comes from `X-HyperADE-Nonce`. HMAC uses the **ASCII token text** as key and
  `hyperade-health:` followed by the nonce as message. Do not require or echo the
  master token on the health route.
- On `POST /api/browser/ticket`, validate `X-HyperADE-Token` with `checked` and
  compare against the server token with `accepts`. Return ASCII `sessions.issue()`
  as a raw, 64-byte `200` response with `Content-Length: 64` on the same
  connection. `browser_ticket` will not reconnect after proof.
- A browser exchanges a one-use ticket with `sessions.claim(ticket)`, then
  authenticates with the returned tab token via `sessions.accepts(token)`.
  Tickets expire after 30 seconds and issuance raises `OverflowError` when
  eight are pending. The ninth active tab evicts the oldest. Set strict
  Host/Origin and cookie policies on browser routes; never log credentials.
  This does not protect against theft of the master token or a live relay
  to the legitimate service. Do not put a proxy in the trusted connection path.

Run from this directory: `python -B -X utf8 -m unittest discover -s tests -v`.
