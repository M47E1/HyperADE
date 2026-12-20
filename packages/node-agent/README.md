# HyperADE Node Agent v1.0.1

Python 3.10+, no install step. From the repository root, use the shared
launcher and test runner; neither needs a manual `PYTHONPATH`:

```powershell
python -B scripts/hyperade.py node --help
python -B scripts/hyperade.py node --node-id desk --name Desk --data-dir ./data-node --print-pair-code
python -B -X utf8 -S scripts/run_all_tests.py

# Optional: only for direct module invocation instead of the shared launcher.
$env:PYTHONPATH = (@(
  "packages/node-agent", "packages/protocol", "packages/mesh-auth", "packages/loopback-auth",
  "packages/drop-v2", "packages/artifact-sandbox", "packages/git-diff", "packages/git-ops", "packages/ops-dx",
  "packages/adapters/base", "packages/adapters/acp", "packages/adapters/agy-acp",
  "packages/adapters/codex", "packages/adapters/claude-code", "packages/adapters/dsh", "packages/adapters/pi-rpc"
) | ForEach-Object { Join-Path $PWD $_ }) -join [IO.Path]::PathSeparator
python -B -m hyperade_node_agent --help
```

The default listener is `127.0.0.1:18090`. For mesh use, give each node a
distinct ID and set `--host` to its Tailscale IPv4 address. The default IP
allowlist accepts IPv4 loopback and Tailscale's IPv4 range; forwarded headers
are not trusted. `--print-pair-code` prints one 60-second code at startup.
`--parent-stdin` exits when its host closes the stdin pipe. For embedded
single-node use, construct `NodeApp()` and call it directly; no listener or
remote handshake is needed. Call `close()` at shutdown. With `NodeServer`,
call `shutdown()` from outside the serving thread and then `server_close()`.

For direct pairing on a trusted LAN, bind to the Node's LAN IP explicitly and
add the Hub source network with `--allow-cidr` (repeatable; does not replace the
default allowlist or change the listener). For example:

```powershell
python -B scripts/hyperade.py node --node-id desk --host 192.168.1.25 --allow-cidr 192.168.1.0/24 --print-pair-code
```

The Hub must separately opt in with `hub.lan_pair_cidrs`. Direct HTTP does not
provide transport encryption. Direct LAN sessions require Mesh AEAD v2 and
optional crypto on both ends; they cannot fall back to v1. For a standalone
Node, install `hyperade[crypto]` in its own Python environment. On the Hub,
run `hyperade crypto enable`. `HyperADEShell.exe`, the `install.sh` and
Homebrew launchers, `hyperade up` and `hyperade hub` all use the verified
private environment. See the [2026-12-20 upgrade notes](../../CHANGELOG.md#101--2026-12-20).

Before upgrading, stop the services and back up the full Node and Hub data
directories. In mixed deployments **upgrade Nodes before the Hub**. Never
downgrade in place on a shared or migrated directory. For rollback, restore
the matching backup separately. Check [CLI name conflicts](../../docs/packaging.md#cli-name-conflicts)
on each Node before enabling `goose`, `auggie`, `cline` or `copilot`.

Use a private, trusted local state directory (`--data-dir`) per process/node.
Incoming files go to `<data-dir>/drop` (created if missing when Drop is enabled).
Override with `--drop-dir` only for a dedicated, trusted receive directory.
The default preview root is `<data-dir>/artifacts`. One or more `--artifact-root`
arguments replace that default. Do not grant an entire home directory.
The default Ed25519 identity survives restarts in `node.key`, a 64-hex seed
protected by a Windows DACL or POSIX mode 0600. An existing private POSIX binary
seed is upgraded in place without changing the public key. Explicitly supplied seeds stay in memory and paired
peer descriptors persist in an atomically replaced `peers.json`. Existing
peer IDs cannot be re-pinned through the pairing endpoint. Well-known
adapter constructors and executable discovery run off-thread; authenticated
status reports cached availability, not a live CLI probe. Pass
`adapters={}` to opt out of discovery. `PluginRegistry.register("adapter:<id>",
factory)` can override or extend discovery with an explicit factory that
accepts `node_id=`. Arbitrary registered objects are available through
`app.plugins.get(name)`; this registry does not execute custom request hooks.

## Wire contract

Use a protected transport and verify the peer public key through a trusted
channel. Request authentication is not encryption or response signing. Only
pair trusted operators: paired peers can read threads and invoke adapter
actions, and adapter execution policy is not replaced by the node.

All endpoints are under `/node/v1`. Within the allowlist, public `GET /health`
returns only `ok`, `node_id`, `name`, `protocol_version` and `version`.
POST `/pair` takes `{"code":"123456","peer":{"id":...,"name":...,
"public_key":...,"tailscale_ip":...,"port":...}}`. Outside loopback, the
descriptor address must match the socket peer. Use a Tailscale address
unless both sides explicitly opt into LAN pairing. POST
`/handshake` takes `asdict(ClientHandshake.hello)` and returns the fields
of `ServerHello`. For bidirectional access, pair both nodes.

Use `sign_session_request` with the exact method, raw path including query,
and body bytes. Legacy Ed25519 request signatures are accepted only for the
read-only adapter health diagnostic; writes require a session MAC. A session
request never falls back to Ed25519. A pre-dispatch transport rejection
returns `401` with `X-HyperADE-Auth-Failed: 1`; adapter errors omit this header.
`GET /agents/{adapter_id}/health` is authenticated and returns the
adapter's health result. `GET /status` requires a session MAC and returns
the node identity, cached `adapters`, `extensions` telemetry, `drop_enabled`
and version fields. No legacy signature is accepted for this snapshot.
Turn JSON uses the adapter-base `TurnRequest` fields; steer/stop accept
`{"text":"..."}` (optional for stop), and approve accepts
`{"request_id":"...","decision":...}` with `accept`, `decline`, `cancel`,
or a JSON object for interactive answers. Thread detail projects assistant Markdown artifact links into
`/api/nodes/{node_id}/artifacts/{kind}/{cap_id}`; the hub maps these to the
authenticated `/node/v1/artifacts/{kind}/{cap_id}` read. Set
`allowed_roots` in the embedding app to override the default preview root;
passing an explicit empty tuple disables static roots.
This is link projection, not redaction of arbitrary transcript text or
workspace fields.

`GET /events?since=N` replays node-wide SSE IDs and JSON records. An evicted
or future cursor returns `409 event_cursor_out_of_window`; omit `since` to
resume from the live edge. Named heartbeat events use sequence zero without
advancing the stream. In process, `stream_events` yields `AgentEvent` records
or `None` on idle. Replay holds up to 2,048 events / 16 MiB; frames that would
exceed 512 KiB are not published. POST `/media` accepts octet-stream bytes
and `X-HyperADE-Media-Name` (25 MiB per file; 128 MiB / 64 files total), returning `media_id`, safe
`name`, and `size`. Only local consumers resolve the receipt beneath
`data_dir/media/`; the receipt is not itself an adapter attachment.

Drop init, finish and cancel use the Drop v2 JSON messages. A chunk uses
octet-stream, `X-HyperADE-Drop-Session`, `X-HyperADE-Drop-Offset`,
`Content-Length`, and `X-HyperADE-Content-SHA256` (lowercase hex). It requires
a session MAC. Choose one of the following:

- **Metadata mode:** POST `/node/v1/drop/chunk` with no query. Pass
  `metadata_sha256=sha256(encode_json(metadata)).hexdigest()` to the signer.
  Build the metadata object in this exact key order: `session_id` (lowercase
  hex), `offset` (integer), `length` (integer), `content_sha256` (digest).
- **Content mode:** Include `?session_id=...&offset=...&length=...` matching
  the headers, and pass `content_sha256=<digest>` to the signer. The signed
  query binds the destination and byte range.
Both modes hash the stream as it is written to the partial file. A mismatch
does not advance the confirmed offset. `GET /drop/recent` returns
`{"files":[...],"truncated":false}`.
