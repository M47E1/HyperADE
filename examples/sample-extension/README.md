# Hello Warroom

A zero-build HyperADE Extension API v1 example. Install nothing: repeat
`--ext-dir` on the Hub or Node command you already use, or put the explicit
directories in `HYPERADE_EXT_DIRS` (semicolon-separated on Windows,
colon-separated on Unix). For this example, pass either
`--ext-dir examples/sample-extension` or
`--ext-dir examples/sample-extension/hello-warroom` from the repository root.
With neither option nor environment variable, no extension directory is scanned.

The Hub exposes the sample's `GET /api/ext/hello-warroom/ping` and
`POST /api/ext/hello-warroom/echo` (JSON object or array). These routes,
`GET /api/extensions`, and UI assets require normal Hub authentication.
Node info is available via `GET /api/nodes/<node_id>/ext/hello-warroom/info`
on the Hub, or through the node's HMAC session API at
`GET /node/v1/ext/hello-warroom/info`. Node telemetry is published in node
health and reflected in the Hub mesh state.

The ES module exports `mount(slot, container, api)`, which returns a cleanup
function. It displays all four slot variants without needing a framework.
This wave serves the manifest and assets; it does not change the built-in
web UI to mount extensions.

Only enable extensions you trust. Backend modules run in-process with the
service's permissions. A dedicated data directory and safe asset resolution
are not a Python sandbox.
