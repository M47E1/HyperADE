"""Tests for the 5 official zero-dep demo modules, registry, and build_modules.py."""

from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import threading
import unittest

from hyperade_hub_gateway.extensions import validate_context_response
from hyperade_ops_dx.ext_cli import check_extension, fetch_catalog, safe_extract
from hyperade_protocol._extension_runtime import ExtensionContext, ExtensionRequest

ROOT = Path(__file__).resolve().parents[3]
MODULES_DIR = ROOT / "modules"
EXPECTED_MODULES = ("api-connector", "info-feed", "local-rag", "openai-compute", "webhook-inbox")
REQUIRED_FILES = ("extension.json", "backend.py", "ui/index.js", "ui/style.css", "README.md", "AGENT_SETUP.md")

_CSS_FORBIDDEN_RE = re.compile(
    r"\bborder-(?:left|inline-start)\b"
    r"|\bbox-shadow\s*:[^;{}]*\binset\s+[1-9]\d*px\s+0(?:px)?\s+0(?:px)?\b",
    re.IGNORECASE,
)
_JS_FORBIDDEN_RE = re.compile(r"\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b")


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _StubContext(ExtensionContext):
    def __init__(self, ext_id: str, ext_dir: Path, data_dir: Path | None = None, config: dict | None = None):
        super().__init__(ext_id, ext_dir, data_dir)
        self.config = {} if config is None else dict(config)

    def get_config(self) -> dict:
        return dict(self.config)


def _mount_backend(ext_id: str, *, data_dir: Path | None = None, config: dict | None = None) -> _StubContext:
    mod_dir = MODULES_DIR / ext_id
    backend = _load_script(f"_test_mod_{ext_id.replace('-', '_')}", mod_dir / "backend.py")
    ctx = _StubContext(ext_id, mod_dir, data_dir=data_dir, config=config)
    backend.register_hub(ctx)
    ctx._activate()
    return ctx


def _call(ctx: _StubContext, method: str, subpath: str, *, body=None, headers=None, query=None):
    if isinstance(body, (dict, list)):
        raw = json.dumps(body).encode("utf-8")
    elif isinstance(body, str):
        raw = body.encode("utf-8")
    elif body is None:
        raw = b""
    else:
        raw = body
    req = ExtensionRequest(method, subpath, query or {}, headers or {}, raw)
    status, resp_headers, resp_body = ctx._dispatch(req)
    parsed = json.loads(resp_body.decode("utf-8")) if resp_body else None
    return status, resp_headers, parsed, resp_body


@contextmanager
def _local_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class DemoModulesCatalogTests(unittest.TestCase):
    def test_required_files_and_static_checks(self):
        discovered = sorted(p.name for p in MODULES_DIR.iterdir() if p.is_dir() and (p / "extension.json").is_file())
        self.assertEqual(discovered, list(EXPECTED_MODULES))
        for ext_id in EXPECTED_MODULES:
            mod_dir = MODULES_DIR / ext_id
            for rel in REQUIRED_FILES:
                self.assertTrue((mod_dir / rel).is_file(), f"Missing {ext_id}/{rel}")
            css = (mod_dir / "ui/style.css").read_text(encoding="utf-8")
            self.assertIsNone(_CSS_FORBIDDEN_RE.search(css), f"Forbidden CSS accent rule in {ext_id}")
            js = (mod_dir / "ui/index.js").read_text(encoding="utf-8")
            self.assertIsNone(_JS_FORBIDDEN_RE.search(js), f"Forbidden DOM sink in {ext_id}")
            report = check_extension(mod_dir)
            errors = [f for f in report["findings"] if f["severity"] == "error"]
            warnings = [f for f in report["findings"] if f["severity"] == "warning"]
            self.assertTrue(report["ok"], f"{ext_id} failed ext check: {errors}")
            self.assertEqual(errors, [], f"{ext_id} has errors: {errors}")
            if ext_id == "webhook-inbox":
                self.assertEqual(warnings, [], f"webhook-inbox should have zero warnings: {warnings}")
            else:
                self.assertTrue(
                    all(w["code"] == "network_import" for w in warnings),
                    f"{ext_id} had unexpected warnings: {warnings}",
                )

    def test_extension_agent_guide_size_budget(self):
        raw = (ROOT / "docs/extension-agent-guide.md").read_bytes()
        lf = raw.replace(b"\r\n", b"\n")
        crlf = lf.replace(b"\n", b"\r\n")
        self.assertLessEqual(len(lf), 4096)
        self.assertLessEqual(len(crlf), 4096)

    def test_build_modules_determinism_registry_and_catalog(self):
        builder = _load_script("_test_build_modules", ROOT / "scripts/build_modules.py")
        checked = builder.build_modules(MODULES_DIR, check=True)
        stored = json.loads((MODULES_DIR / "registry.json").read_text(encoding="utf-8"))
        self.assertEqual(checked, stored)
        self.assertEqual([m["id"] for m in stored["modules"]], list(EXPECTED_MODULES))
        for entry in stored["modules"]:
            self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(entry["url"].startswith("https://"))

        with TemporaryDirectory() as tmp1, TemporaryDirectory() as tmp2:
            out1, out2 = Path(tmp1) / "out", Path(tmp2) / "out"
            reg1, reg2 = Path(tmp1) / "registry.json", Path(tmp2) / "registry.json"
            builder.build_modules(MODULES_DIR, out1, reg1)
            builder.build_modules(MODULES_DIR, out2, reg2)
            self.assertEqual(reg1.read_bytes(), reg2.read_bytes())
            self.assertEqual(json.loads(reg1.read_text(encoding="utf-8")), stored)
            archives1 = sorted(p.name for p in out1.iterdir())
            archives2 = sorted(p.name for p in out2.iterdir())
            self.assertEqual(archives1, archives2)
            self.assertEqual(len(archives1), len(EXPECTED_MODULES))
            for name in archives1:
                self.assertEqual((out1 / name).read_bytes(), (out2 / name).read_bytes())

            # Validate checked-in registry.json via ext_cli.fetch_catalog (no network).
            raw_reg = (MODULES_DIR / "registry.json").read_bytes()
            catalog = fetch_catalog(fetch=lambda _url, _limit: raw_reg)
            self.assertEqual(catalog, stored)

            # Verify safe_extract cleanly unpacks each deterministic archive.
            extract_root = Path(tmp1) / "extracted"
            extract_root.mkdir()
            for entry in stored["modules"]:
                archive_name = f"hyperade-mod-{entry['id']}-{entry['version']}.tar.gz"
                dest = extract_root / entry["id"]
                dest.mkdir()
                safe_extract((out1 / archive_name).read_bytes(), archive_name, dest, ext_id=entry["id"])
                self.assertTrue((dest / "extension.json").is_file())

    def test_package_portable_excludes_modules(self):
        packager = _load_script("_test_package_portable", ROOT / "scripts/package_portable.py")
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "portable"
            manifest = packager.build_portable(ROOT, out, allow_demo_only=True)
            paths = [row["path"] for row in manifest["files"]]
            self.assertFalse(any(p == "modules" or p.startswith("modules/") for p in paths))
            self.assertFalse((out / "modules").exists())

    def test_info_feed_rss_atom_json_dtd_and_read_state(self):
        rss = b"""<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0"><channel><title>RSS News</title>
          <item><title>Hello &lt;b&gt;RSS&lt;/b&gt;</title><link>https://example.test/rss-1</link>
          <description>&lt;p&gt;Summary &amp; details&lt;/p&gt;</description><pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate></item>
          <item><title>Bad Link</title><link>javascript:alert(1)</link><guid>bad-1</guid></item>
        </channel></rss>"""
        atom = b"""<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Feed</title>
          <entry><id>atom-1</id><title>Atom Entry</title>
          <link rel="alternate" href="https://example.test/atom-1"/>
          <summary>Atom body</summary><updated>2026-01-02T00:00:00Z</updated></entry>
        </feed>"""
        jfeed = json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "title": "JSON Feed",
            "items": [
                {"id": "j-1", "title": "JSON Item", "url": "https://example.test/json-1", "content_text": "JSON body"},
                {"id": "j-dup", "title": "Duplicate", "url": "https://example.test/rss-1"},
            ],
        }).encode("utf-8")
        dtd = b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "x">]><rss><channel><item><title>&a;</title></item></channel></rss>'
        hits = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                routes = {
                    "/rss": ("application/rss+xml", rss),
                    "/atom": ("application/atom+xml", atom),
                    "/feed.json": ("application/feed+json", jfeed),
                    "/dtd": ("application/xml", dtd),
                }
                if self.path not in routes:
                    self.send_response(404)
                    self.end_headers()
                    return
                ctype, payload = routes[self.path]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        with TemporaryDirectory() as data_dir, _local_server(Handler) as base:
            cfg = {"feed_urls": f"{base}/rss\n{base}/atom, {base}/feed.json\n{base}/dtd", "max_items": 20}
            ctx = _mount_backend("info-feed", data_dir=Path(data_dir), config=cfg)
            try:
                # Never fetches on startup or GET items/badge.
                st, _, data, _ = _call(ctx, "GET", "items")
                self.assertEqual(st, 200)
                self.assertEqual(data["items"], [])
                self.assertTrue(data["configured"])
                self.assertEqual(hits, [])

                st, _, data, _ = _call(ctx, "POST", "refresh")
                self.assertEqual(st, 200)
                self.assertEqual(len(data["items"]), 4)
                self.assertEqual(data["unread"], 4)
                self.assertTrue(any("DOCTYPE/ENTITY" in err for err in data["errors"]))
                bad_item = next(i for i in data["items"] if i["title"] == "Bad Link")
                self.assertEqual(bad_item["link"], "")
                rss_item = next(i for i in data["items"] if i["link"] == "https://example.test/rss-1")
                self.assertEqual(rss_item["id"], hashlib.sha256(b"https://example.test/rss-1").hexdigest())

                st, _, badge, _ = _call(ctx, "GET", "badge")
                self.assertEqual((st, badge), (200, {"unread": 4, "count": 4}))

                st, _, badge, _ = _call(ctx, "POST", "read", body={"id": rss_item["id"]})
                self.assertEqual((st, badge), (200, {"unread": 3, "count": 3}))

                # Refresh preserves read state.
                st, _, data, _ = _call(ctx, "POST", "refresh")
                self.assertEqual(data["unread"], 3)

                st, _, badge, _ = _call(ctx, "POST", "read", body={"all": True})
                self.assertEqual((st, badge), (200, {"unread": 0, "count": 0}))
            finally:
                ctx._close()

    def test_webhook_inbox_hmac_bounds_and_lifecycle(self):
        secret = "super-secret-webhook-signing-key"
        ctx = _mount_backend("webhook-inbox", config={})
        try:
            body = json.dumps({"event": "deploy", "summary": "Release v1", "source": "ci"}).encode("utf-8")
            st, _, data, _ = _call(ctx, "POST", "ingest", body=body)
            self.assertEqual(st, 503)
            self.assertEqual(data["error"], "webhook_secret_not_configured")

            ctx.config["signing_secret"] = secret
            st, _, data, _ = _call(ctx, "POST", "ingest", body=body)
            self.assertEqual((st, data["error"]), (401, "invalid_signature"))

            st, _, data, _ = _call(ctx, "POST", "ingest", body=body, headers={"X-Hub-Signature-256": "sha256=" + "0" * 64})
            self.assertEqual((st, data["error"]), (401, "invalid_signature"))

            sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            st, _, data, _ = _call(
                ctx, "POST", "ingest", body=body,
                headers={"X-Hub-Signature-256": sig, "X-Webhook-Signature-256": "sha256=" + "f" * 64},
            )
            self.assertEqual((st, data["error"]), (401, "invalid_signature"))

            oversized = b"x" * ((64 << 10) + 1)
            st, _, data, _ = _call(ctx, "POST", "ingest", body=oversized, headers={"X-Webhook-Signature-256": sig})
            self.assertEqual((st, data["error"]), (413, "payload_too_large"))

            st, _, data, _ = _call(ctx, "POST", "ingest", body=body, headers={"X-Webhook-Signature-256": sig})
            self.assertEqual(st, 202)
            self.assertTrue(data["accepted"])

            st, _, badge, _ = _call(ctx, "GET", "badge")
            self.assertEqual((st, badge), (200, {"unread": 1, "count": 1}))

            st, _, evs, raw = _call(ctx, "GET", "events")
            self.assertEqual(st, 200)
            self.assertNotIn(secret.encode("utf-8"), raw)
            self.assertEqual(evs["events"][0]["event"], "deploy")

            st, _, badge, _ = _call(ctx, "POST", "clear")
            self.assertEqual((st, badge), (200, {"unread": 0, "count": 0}))
        finally:
            ctx._close()

    def test_local_rag_normalization_budget_and_secret_hygiene(self):
        secret = "rag-secret-token-xyz"
        seen_auth = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length", "0"))
                req_doc = json.loads(self.rfile.read(length).decode("utf-8"))
                if req_doc["query"] == "big":
                    payload = {"results": [
                        {"title": f"Doc {i}", "path": f"docs/{i}.md", "content": ("a" * 4000) + secret}
                        for i in range(20)
                    ]}
                elif req_doc["query"] == "err":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(secret.encode("utf-8"))
                    return
                else:
                    payload = {"documents": [
                        {"name": "Guide", "source": "README.md", "text": f"Hello {secret}"},
                    ]}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        ctx = _mount_backend("local-rag", config={})
        try:
            st, _, data, _ = _call(ctx, "POST", "context", body={"query": "hi"})
            self.assertEqual(st, 503)

            with _local_server(Handler) as base:
                ctx.config = {"endpoint_url": f"{base}/query", "api_key": secret, "timeout_sec": 5}
                st, _, status_data, raw_status = _call(ctx, "GET", "status")
                self.assertEqual(st, 200)
                self.assertTrue(status_data["configured"])
                self.assertNotIn(secret.encode("utf-8"), raw_status)

                st, hdrs, data, raw = _call(ctx, "POST", "context", body={"query": "hi", "max_items": 5})
                self.assertEqual(st, 200)
                self.assertEqual(seen_auth[-1], f"Bearer {secret}")
                self.assertNotIn(secret.encode("utf-8"), raw)
                self.assertEqual(data["items"][0]["title"], "Guide")
                vst, _, vbody = validate_context_response(st, hdrs, raw)
                self.assertEqual(vst, 200)
                self.assertEqual(len(json.loads(vbody)["items"]), 1)

                st, hdrs, data, raw = _call(ctx, "POST", "context", body={"query": "big", "max_items": 50})
                self.assertEqual(st, 200)
                self.assertNotIn(secret.encode("utf-8"), raw)
                total = sum(len(v.encode("utf-8")) for item in data["items"] for v in item.values())
                self.assertLessEqual(total, 28 << 10)
                vst, _, _ = validate_context_response(st, hdrs, raw)
                self.assertEqual(vst, 200)

                st, _, err_data, err_raw = _call(ctx, "POST", "context", body={"query": "err"})
                self.assertEqual(st, 502)
                self.assertNotIn(secret.encode("utf-8"), err_raw)
        finally:
            ctx._close()

    def test_openai_compute_probe_and_secret_hygiene(self):
        secret = "sk-local-test-secret-999"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/v1/models" or self.headers.get("Authorization") != f"Bearer {secret}":
                    self.send_response(401)
                    self.end_headers()
                    return
                raw = json.dumps({"data": [{"id": "llama3.2"}, {"id": "qwen2.5"}, {"id": "llama3.2"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("openai-compute", config={"base_url": f"{base}/v1", "api_key": secret})
            try:
                st, _, data, raw = _call(ctx, "GET", "models")
                self.assertEqual(st, 200)
                self.assertFalse(data["checked"])
                self.assertNotIn(secret.encode("utf-8"), raw)

                st, _, data, raw = _call(ctx, "POST", "probe")
                self.assertEqual(st, 200)
                self.assertTrue(data["online"])
                self.assertEqual(data["models"], ["llama3.2", "qwen2.5"])
                self.assertNotIn(secret.encode("utf-8"), raw)
            finally:
                ctx._close()

    def test_api_connector_validation_redirect_and_proxy(self):
        secret = "api-secret-abc-123"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/steal")
                    self.end_headers()
                    return
                raw = json.dumps({
                    "ok": True,
                    "path": self.path,
                    "authed": self.headers.get("X-Api-Key") == secret,
                    "echo": secret,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("api-connector", config={
                "base_url": base,
                "api_key": secret,
                "auth_header": "X-Api-Key",
                "auth_prefix": "",
                "default_path": "/health",
            })
            try:
                st, _, info, raw = _call(ctx, "GET", "info")
                self.assertEqual(st, 200)
                self.assertTrue(info["configured"])
                self.assertNotIn(secret.encode("utf-8"), raw)

                for bad_path in ("//evil.test/x", "/../etc", "/%2e%2e/etc", "relative", "/a\\b"):
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": bad_path})
                    self.assertEqual(st, 400, f"Expected 400 for {bad_path!r}, got {st}: {data}")

                st, _, _, _ = _call(ctx, "POST", "request", body={"method": "DELETE", "path": "/health"})
                self.assertEqual(st, 400)

                st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/redirect"})
                self.assertEqual((st, data["error"]), (502, "redirect_blocked"))

                st, _, data, raw = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health?v=1"})
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
                self.assertNotIn(secret.encode("utf-8"), raw)
                inner = json.loads(data["body"])
                self.assertTrue(inner["authed"])
                self.assertEqual(inner["echo"], "[REDACTED]")

                ctx.config["auth_header"] = "Host"
                st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health"})
                self.assertEqual((st, data["error"]), (400, "invalid_auth_header"))
            finally:
                ctx._close()


if __name__ == "__main__":
    unittest.main()
