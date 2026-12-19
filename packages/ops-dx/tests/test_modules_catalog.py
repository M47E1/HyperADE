"""Tests for the official zero-dep modules, registry, and build_modules.py."""

from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
from time import process_time
import unittest
from unittest import mock
from urllib import error as urlerror, parse as urlparse

from hyperade_adapter_base.blocks import redact as host_redact
from hyperade_hub_gateway.extensions import validate_context_response
from hyperade_hub_gateway.updater import RELEASES
from hyperade_ops_dx.ext_cli import check_extension, fetch_catalog, install_extension, safe_extract
from hyperade_protocol._extension_runtime import ExtensionContext, ExtensionRequest

ROOT = Path(__file__).resolve().parents[3]
MODULES_DIR = ROOT / "modules"
EXPECTED_MODULES = (
    "api-connector", "bot-bridge", "cloud-vm-recipes", "design-picker", "info-feed",
    "issue-tracker", "local-rag", "model-gateway", "openai-compute", "quota-panel", "webhook-inbox",
)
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
                payload = (out1 / archive_name).read_bytes()
                self.assertEqual(hashlib.sha256(payload).hexdigest(), entry["sha256"])
                self.assertEqual(entry["url"], f"{RELEASES}/latest/download/{archive_name}")
                safe_extract(payload, archive_name, dest, ext_id=entry["id"])
                self.assertTrue((dest / "extension.json").is_file())
                self.assertEqual((dest / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes().replace(b"\r\n", b"\n"))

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

    def test_api_connector_default_path_round_trip(self):
        routes = {
            "/v1/latest": "test",
            "/v1/devices": "dev",
            "/v1/check?q=demo+key&v=1": "demo key",
            "/v1/status": "/v1",
        }
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200 if self.path in routes else 404)
                self.end_headers()

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("api-connector", config={"base_url": base})
            self.addCleanup(ctx._close)
            for path, secret in routes.items():
                with self.subTest(path=path):
                    ctx.config.update(default_path=path, api_key=secret)
                    st, _, info, raw = _call(ctx, "GET", "info")
                    self.assertEqual(st, 200)
                    self.assertNotIn(secret.encode(), raw)
                    self.assertNotIn(urlparse.quote_plus(secret).encode(), raw)
                    prefill = info["default_path"].strip()
                    self.assertTrue(prefill.startswith("/") and not prefill.startswith("//"))
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": prefill})
                    self.assertEqual((st, data["status"], seen[-1]), (200, 200, path))

            # A caller-edited path must never expand a marker into the configured secret.
            edited = "/manual/[REDACTED]"
            _call(ctx, "POST", "request", body={"method": "GET", "path": edited})
            self.assertEqual(seen[-1], edited)

    def test_build_modules_rejects_archive_filename_collision(self):
        builder = _load_script("_test_build_modules_b1", ROOT / "scripts/build_modules.py")

        def _write_mod(root: Path, mod_id: str, version: str) -> None:
            d = root / mod_id
            d.mkdir(parents=True)
            (d / "extension.json").write_text(
                json.dumps({"schema": 1, "id": mod_id, "name": mod_id, "version": version, "target": "hub"}),
                encoding="utf-8",
            )

        for pair in ((("demo", "1-2"), ("demo-1", "2")), (("demo", "A-1"), ("demo-a", "1"))):
            with TemporaryDirectory() as tmp:
                mods = Path(tmp) / "modules"
                out = Path(tmp) / "out"
                reg = Path(tmp) / "registry.json"
                for mid, ver in pair:
                    _write_mod(mods, mid, ver)
                with self.assertRaises(ValueError) as cm_chk:
                    builder.build_modules(mods, check=True)
                msg = str(cm_chk.exception)
                self.assertIn(pair[0][0], msg)
                self.assertIn(pair[1][0], msg)
                self.assertIn("hyperade-mod-", msg)
                with self.assertRaises(ValueError) as cm_bld:
                    builder.build_modules(mods, out, reg)
                self.assertIn(pair[0][0], str(cm_bld.exception))
                self.assertFalse(out.exists())
                self.assertFalse(reg.exists())

    def test_build_modules_base_url_validation_and_sanitized_errors(self):
        builder = _load_script("_test_build_modules_b2", ROOT / "scripts/build_modules.py")
        secret_tok = "top-secret-pw-9911"
        bad_urls = (
            "",
            "   ",
            " https://example.test",
            "https://example.test ",
            "https://example.test/?",
            "https://example.test/#",
            "https://example.test/?token=" + secret_tok,
            "https://example.test/#" + secret_tok,
            "http://example.test",
            "HTTPS://example.test",
            "https://example.test/a/../b",
            "https://example.test:notaport",
            f"https://user:{secret_tok}@example.test/dl",
            "https://bad|host:443/",
            "https://bad host/",
            "https://[fe80::1%25eth0]:443/",
            "https://[127.0.0.1]/",
            "https://-bad.test/",
            "https://bad-.test/",
            "https://example.test../",
            "https://a..b/",
        )
        for bad in bad_urls:
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad!r}") as cm:
                builder.build_modules(MODULES_DIR, base_url=bad, check=True)
            msg = str(cm.exception)
            self.assertNotIn(secret_tok, msg)
            self.assertNotIn("notaport", msg)
            self.assertNotIn("bad|host", msg)
            self.assertIsNone(cm.exception.__cause__)
        for good in ("https://[::1]:443/", "https://127.0.0.1:443/dl", "https://example.test./"):
            reg = builder.build_modules(MODULES_DIR, base_url=good, check=True)
            self.assertTrue(reg["modules"][0]["url"].startswith(good.rstrip("/") + "/"))

    def test_build_modules_rejects_denied_names_bounds_and_top_links(self):
        builder = _load_script("_test_build_modules_hygiene", ROOT / "scripts/build_modules.py")

        def _make_base(root: Path) -> Path:
            d = root / "demo"
            d.mkdir(parents=True)
            (d / "extension.json").write_text(
                json.dumps({"schema": 1, "id": "demo", "name": "Demo", "version": "0.1.0", "target": "hub"}),
                encoding="utf-8",
            )
            return d

        for bad_name in ("peers.json", "workspaces.json", "partial.part", "License"):
            with TemporaryDirectory() as tmp:
                mods = Path(tmp) / "modules"
                d = _make_base(mods)
                (d / bad_name).write_text("x", encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Expected rejection for {bad_name}"):
                    builder.build_modules(mods, check=True)

        with TemporaryDirectory() as tmp:
            mods = Path(tmp) / "modules"
            cur = _make_base(mods)
            for i in range(18):
                cur = cur / f"d{i}"
                cur.mkdir()
            with self.assertRaises(ValueError):
                builder.build_modules(mods, check=True)

        with TemporaryDirectory() as tmp:
            mods = Path(tmp) / "modules"
            d = _make_base(mods)
            license_size = len((ROOT / "LICENSE").read_bytes().replace(b"\r\n", b"\n"))
            with mock.patch.object(builder, "_MAX_MODULE_BYTES", license_size + 1024):
                builder.build_modules(mods, check=True)  # LICENSE and extension.json fit.
                (d / "big.txt").write_bytes(b"x" * 1025)
                with self.assertRaisesRegex(ValueError, r"maximum total size .*: demo$"):
                    builder.build_modules(mods, check=True)

        with TemporaryDirectory() as tmp:
            mods = Path(tmp) / "modules"
            d = _make_base(mods)
            for i in range(10):
                (d / f"f{i}.txt").write_text("x", encoding="utf-8")
            with mock.patch.object(builder, "_MAX_MODULE_FILES", 5):
                with self.assertRaises(ValueError):
                    builder.build_modules(mods, check=True)

        with TemporaryDirectory() as tmp:
            mods = Path(tmp) / "modules"
            _make_base(mods)
            with mock.patch.object(builder, "_is_link_or_reparse", return_value=True):
                with self.assertRaises(ValueError):
                    builder.build_modules(mods, check=True)

    def test_api_connector_strict_path_and_header_rejection(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                raw = json.dumps({"path": self.path}).encode("utf-8")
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
                "api_key": "valid-key",
                "auth_header": "X-Api-Key",
                "auth_prefix": "",
            })
            try:
                bad_paths = (
                    " /health", "/health ", "\t/health", "/health\n", "/health\r",
                    "/health\x00", "/health\x7f", "/health\x85", "//evil.test",
                    "/%252e%252e/etc", "/%2e/a", "/%2f/a", "/%5c/a", "/%2", "/%ZZ",
                    "/%ff", "/health?q=%252e", "/health?q=%2e", "/health?q=%ZZ",
                    "/health?q=%0d%0a", "/health?q=%00", "/health?q=%7f",
                    "/health?q=%c2%85", "/health?q=a\\b", "/health#frag",
                )
                for bad_path in bad_paths:
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": bad_path})
                    self.assertEqual((st, data["error"]), (400, "invalid_path"), f"bad_path={bad_path!r}")

                bad_headers = (
                    " X-Api-Key", "X-Api-Key ", "X-Api-Key\r\n", "X-Api-Key\x00",
                    "X-Api-Key\x85", "X-Api: Key", "", "Host", "Connection",
                    "Keep-Alive", "Transfer-Encoding", "Content-Length", "Content-Type",
                    "TE", "Trailer", "Upgrade", "Cookie", "Forwarded",
                    "X-Forwarded-For", "X-Forwarded-Custom", "X-Real-IP",
                    "X-HyperADE-Token", "X-HyperADE-Custom", "Proxy-Authorization",
                    "Sec-Fetch-Site", "Origin", "Referer", "Via",
                )
                for hdr in bad_headers:
                    ctx.config["auth_header"] = hdr
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health"})
                    self.assertEqual((st, data["error"]), (400, "invalid_auth_header"), f"hdr={hdr!r}")
                ctx.config["auth_header"] = "X-Api-Key"

                for prefix in (
                    "Bearer\r\n", "Bearer\n", "Bearer\x00", "Bearer\x7f", " Bearer ",
                    "Bearer  ", "Bearer\t", "Bearer\u00a0", " ", "\u00a0Bearer",
                ):
                    ctx.config["auth_prefix"] = prefix
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health"})
                    self.assertEqual((st, data["error"]), (400, "invalid_auth_prefix"), f"prefix={prefix!r}")
                for ok_prefix in ("Bearer ", "Bearer", ""):
                    ctx.config["auth_prefix"] = ok_prefix
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health"})
                    self.assertEqual(st, 200, f"ok_prefix={ok_prefix!r}, data={data}")
                ctx.config["auth_prefix"] = ""

                for key in ("sk\r\n1", "sk\n1", "sk\x001", "sk\x851", " sk", "sk ", "sk\u00a0", "\u00a0sk", "sk\u0100"):
                    ctx.config["api_key"] = key
                    st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health"})
                    self.assertEqual((st, data["error"]), (400, "invalid_api_key"), f"key={key!r}")
                ctx.config["api_key"] = "valid-key"

                st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/health?v=1&q=hi%20there"})
                self.assertEqual(st, 200)
                self.assertTrue(data["ok"])
            finally:
                ctx._close()

    def test_api_connector_and_openai_secret_redaction(self):
        secret = "Api-Secret-Mix-77"
        escaped = "\\u0041pi-Secret-Mix-77"

        class ApiHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/escaped":
                    body = f'{{"echo": "{escaped}", "{escaped}": "val"}}'.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", f"application/vnd.{secret}+json; charset=utf-8")
                elif self.path == "/err":
                    body = f'{{"detail": "{escaped}"}}'.encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", f"application/problem+{secret}")
                else:
                    body = f'{{"echo": "{escaped}", "pad": "'.encode("utf-8") + (b"x" * (260 << 10))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        with _local_server(ApiHandler) as base:
            ctx = _mount_backend("api-connector", config={"base_url": base, "api_key": secret})
            try:
                for route, ok_flag in (("/escaped", True), ("/err", False), ("/trunc", True)):
                    st, _, data, raw = _call(ctx, "POST", "request", body={"method": "GET", "path": route})
                    self.assertEqual(st, 200)
                    self.assertEqual(data["ok"], ok_flag)
                    self.assertNotIn(secret.encode("utf-8"), raw)
                    self.assertNotIn(secret.lower().encode("utf-8"), raw.lower())
                    self.assertNotIn(secret.lower(), data["content_type"].lower())
                    if route == "/escaped":
                        inner = json.loads(data["body"])
                        self.assertEqual(inner["echo"], "[REDACTED]")
                        self.assertEqual(inner["[REDACTED]"], "val")
                    elif route == "/trunc":
                        self.assertIn("[REDACTED]", data["body"])
            finally:
                ctx._close()

        ui_js = (MODULES_DIR / "api-connector/ui/index.js").read_text(encoding="utf-8")
        fmt_match = re.search(r"function formatBody\b[\s\S]*?\n\}", ui_js)
        self.assertIsNotNone(fmt_match)
        self.assertNotIn("JSON.parse", fmt_match.group(0))

        oai_secret = "sk-local-echo-9988"

        class OaiHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = (
                    '{"data": [{"id": "llama3.2"}, '
                    f'{{"id": "m-{oai_secret}"}}, '
                    '{"id": "e-\\u0073k-local-echo-9988"}, '
                    f'{{"id": "{"a" * 150}{oai_secret}"}}, '
                    '{"id": "pct-sk-local%2decho-99%388"}]}'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        with _local_server(OaiHandler) as base:
            ctx = _mount_backend("openai-compute", config={"base_url": f"{base}/v1", "api_key": oai_secret})
            try:
                st, _, data, raw = _call(ctx, "POST", "probe")
                self.assertEqual(st, 200)
                self.assertNotIn(oai_secret.encode("utf-8"), raw)
                self.assertNotIn(b"sk-loc", raw)
                self.assertNotIn(b"sk-local-echo", raw)
                self.assertIn("llama3.2", data["models"])
                self.assertIn("m-[REDACTED]", data["models"])
                self.assertIn("e-[REDACTED]", data["models"])
                self.assertIn("pct-[REDACTED]", data["models"])
            finally:
                ctx._close()

    def test_info_feed_strict_encoding_and_per_feed_isolation(self):
        utf16 = '<?xml version="1.0"?><rss><channel><item><title>BadU16</title></item></channel></rss>'.encode("utf-16")
        latin1 = b'<?xml version="1.0" encoding="iso-8859-1"?><rss><channel><item><title>BadL1</title></item></channel></rss>'
        unknown = b'<?xml version="1.0" encoding="no-such-enc"?><rss><channel><item><title>BadUnk</title></item></channel></rss>'
        bad_utf8 = b'<rss><channel><item><title>\x80</title></item></channel></rss>'
        json_nul = b'{"items": [{"id": "n1", "title": "BadNul"}]}\x00'
        json_types = json.dumps({
            "items": [
                {"id": "ns-1", "summary": 12345},
                {"id": "ns-2", "title": "SafeItem", "url": "https://example.test/safe", "summary": ["bad"]},
            ],
        }).encode("utf-8")
        good = b'<?xml version="1.0" encoding="UTF-8"?><rss><channel><item><title>GoodSibling</title><link>https://example.test/good</link></item></channel></rss>'

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                routes = {
                    "/utf16": ("application/xml", utf16),
                    "/latin1": ("application/xml", latin1),
                    "/unknown": ("application/xml", unknown),
                    "/badutf8": ("application/xml", bad_utf8),
                    "/jsonnul": ("application/feed+json", json_nul),
                    "/jsontypes": ("application/feed+json", json_types),
                    "/good": ("application/rss+xml", good),
                }
                ctype, payload = routes[self.path]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        with TemporaryDirectory() as data_dir, _local_server(Handler) as base:
            urls = "\n".join(f"{base}{p}" for p in ("/utf16", "/latin1", "/unknown", "/badutf8", "/jsonnul", "/jsontypes", "/good"))
            ctx = _mount_backend("info-feed", data_dir=Path(data_dir), config={"feed_urls": urls})
            try:
                st, _, data, _ = _call(ctx, "POST", "refresh")
                self.assertEqual(st, 200)
                titles = {item["title"] for item in data["items"]}
                self.assertIn("GoodSibling", titles)
                self.assertIn("SafeItem", titles)
                self.assertFalse(titles & {"BadU16", "BadL1", "BadUnk", "BadNul"})
                safe_item = next(i for i in data["items"] if i["title"] == "SafeItem")
                self.assertEqual(safe_item["summary"], "")
                self.assertEqual(len(data["errors"]), 5)
            finally:
                ctx._close()

            # Oversized read.json containing a real read ID is safely ignored by bounded fd reader.
            good_id = hashlib.sha256(b"https://example.test/good").hexdigest()
            (Path(data_dir) / "read.json").write_bytes(
                f'["{good_id}"'.encode("utf-8") + b" " * (70 << 10) + b"]"
            )
            ctx2 = _mount_backend("info-feed", data_dir=Path(data_dir), config={"feed_urls": f"{base}/good"})
            try:
                st, _, data, _ = _call(ctx2, "POST", "refresh")
                self.assertEqual((st, data["unread"]), (200, 1))
                self.assertEqual(data["items"][0]["id"], good_id)
                self.assertFalse(data["items"][0]["read"])
            finally:
                ctx2._close()

    def test_openai_compute_cache_invalidation_and_stale_probe(self):
        first_entered = threading.Event()
        release_first = threading.Event()
        call_num = 0
        call_lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                nonlocal call_num
                auth = self.headers.get("Authorization") or ""
                with call_lock:
                    call_num += 1
                    idx = call_num
                if idx == 3:
                    first_entered.set()
                    release_first.wait(timeout=5)
                    models = [{"id": "stale-model"}]
                elif idx == 4:
                    models = [{"id": "fresh-model"}]
                elif auth == "Bearer k1":
                    models = [{"id": "m1"}]
                elif auth == "Bearer k2":
                    models = [{"id": "m2"}]
                else:
                    models = [{"id": "anon"}]
                raw = json.dumps({"data": models}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("openai-compute", config={"base_url": f"{base}/v1", "api_key": "k1"})
            try:
                st, _, data, _ = _call(ctx, "POST", "probe")
                self.assertEqual((st, data["models"]), (200, ["m1"]))
                self.assertNotIn("fp", data)

                # Changing api_key invalidates cache on same base_url.
                ctx.config["api_key"] = "k2"
                st, _, data, _ = _call(ctx, "GET", "models")
                self.assertEqual((st, data["checked"], data["online"], data["models"], data["error"]), (200, False, False, [], ""))

                st, _, data, _ = _call(ctx, "POST", "probe")
                self.assertEqual((st, data["models"]), (200, ["m2"]))

                # Clearing api_key also invalidates cache.
                ctx.config["api_key"] = ""
                st, _, data, _ = _call(ctx, "GET", "models")
                self.assertEqual((st, data["checked"], data["models"]), (200, False, []))

                # Stale slow probe (idx=3) cannot overwrite newer probe (idx=4).
                stale_result = {}

                def _run_slow():
                    stale_result["val"] = _call(ctx, "POST", "probe")

                t = threading.Thread(target=_run_slow)
                t.start()
                self.assertTrue(first_entered.wait(timeout=5))
                st2, _, data2, _ = _call(ctx, "POST", "probe")
                self.assertEqual((st2, data2["models"]), (200, ["fresh-model"]))
                release_first.set()
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
                self.assertEqual(stale_result["val"][2]["models"], ["fresh-model"])
                st3, _, data3, _ = _call(ctx, "GET", "models")
                self.assertEqual((st3, data3["models"]), (200, ["fresh-model"]))

                # Config change mid-probe must prevent stale result from populating cache.
                first_entered.clear()
                release_first.clear()
                with call_lock:
                    call_num = 2
                ctx.config["api_key"] = "k1"
                t2 = threading.Thread(target=_run_slow)
                t2.start()
                self.assertTrue(first_entered.wait(timeout=5))
                ctx.config["api_key"] = "k2"
                release_first.set()
                t2.join(timeout=5)
                self.assertFalse(t2.is_alive())
                st4, _, data4, _ = _call(ctx, "GET", "models")
                self.assertEqual((st4, data4["checked"], data4["models"]), (200, False, []))
            finally:
                release_first.set()
                ctx._close()

    def test_local_rag_post_redaction_budget(self):
        expanding = " ".join(["token=x"] * 3000)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                raw = json.dumps({"items": [{"title": "Doc", "source": "s.md", "snippet": expanding}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("local-rag", config={"endpoint_url": f"{base}/query"})
            try:
                st, hdrs, data, raw = _call(ctx, "POST", "context", body={"query": "expand"})
                self.assertEqual(st, 200)
                raw_total = sum(len(v.encode("utf-8")) for item in data["items"] for v in item.values())
                redacted_total = sum(len(host_redact(v).encode("utf-8")) for item in data["items"] for v in item.values())
                self.assertLessEqual(raw_total, 28 * 1024)
                self.assertLessEqual(redacted_total, 28 * 1024)
                self.assertLessEqual(raw_total, 32768)
                self.assertLessEqual(redacted_total, 32768)
                vst, _, vbody = validate_context_response(st, hdrs, raw)
                self.assertEqual(vst, 200)
                vitems = json.loads(vbody)["items"]
                self.assertEqual(len(vitems), 1)
                vtotal = sum(len(v.encode("utf-8")) for v in vitems[0].values())
                self.assertLessEqual(vtotal, 28 * 1024)
                self.assertLessEqual(vtotal, 32768)
            finally:
                ctx._close()

        # Verify standalone fallback (without host redactor import) also stays within 32 KiB.
        rag_mod = _load_script("_test_local_rag_standalone", MODULES_DIR / "local-rag/backend.py")
        with mock.patch.object(rag_mod, "_host_redact", None):
            items = rag_mod._normalize_items([{"title": "Doc", "source": "s.md", "snippet": expanding}], 5, "host", "")
        payload = json.dumps({"items": items}).encode("utf-8")
        vst, _, _ = validate_context_response(200, {}, payload)
        self.assertEqual(vst, 200)

    def test_webhook_inbox_dual_signature_headers(self):
        secret = "dual-header-signing-secret"
        body = b'{"event":"ping"}'
        digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        sig = f"sha256={digest}"
        sig_upper = f"sha256={digest.upper()}"
        other = "sha256=" + ("0" * 64 if digest != "0" * 64 else "1" * 64)
        ctx = _mount_backend("webhook-inbox", config={"signing_secret": secret})
        try:
            for bad_headers in (
                {"X-Hub-Signature-256": "", "X-Webhook-Signature-256": sig},
                {"X-Hub-Signature-256": sig, "X-Webhook-Signature-256": ""},
                {"X-Hub-Signature-256": "   ", "X-Webhook-Signature-256": sig},
                {"X-Hub-Signature-256": sig, "X-Webhook-Signature-256": other},
                {"X-Webhook-Signature-256": f"{sig}, {sig}"},
                {"X-Webhook-Signature-256": f"{sig}\n"},
            ):
                st, _, data, _ = _call(ctx, "POST", "ingest", body=body, headers=bad_headers)
                self.assertEqual((st, data["error"]), (401, "invalid_signature"), f"headers={bad_headers!r}")

            for ok_headers in (
                {"X-Hub-Signature-256": sig, "X-Webhook-Signature-256": sig},
                {"X-Hub-Signature-256": sig, "X-Webhook-Signature-256": sig_upper},
            ):
                st, _, data, _ = _call(ctx, "POST", "ingest", body=body, headers=ok_headers)
                self.assertEqual((st, data["accepted"]), (202, True))
        finally:
            ctx._close()

    def test_module_uis_ignore_stale_async_responses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

class Node extends EventTarget {
  constructor(tag) {
    super();
    this.tagName = tag.toUpperCase();
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.dataset = {};
    this.children = [];
    this.value = "";
    this.type = "";
    this.href = "";
  }
  append(...items) {
    for (const item of items) { item.parent = this; this.children.push(item); }
  }
  replaceChildren(...items) {
    this.children = [];
    this.append(...items);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
  }
  setAttribute(k, v) { this[k] = v; }
  querySelector(sel) {
    const cls = sel.startsWith(".") ? sel.slice(1) : null;
    const tag = cls ? null : sel.toUpperCase();
    for (const c of this.children) {
      if ((cls && c.className.split(/\s+/).includes(cls)) || (tag && c.tagName === tag)) return c;
      const hit = c.querySelector(sel);
      if (hit) return hit;
    }
    return null;
  }
  click() { this.dispatchEvent(new Event("click")); }
}
globalThis.document = { createElement: (t) => new Node(t) };
globalThis.window = new EventTarget();
const flush = async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); };
const defer = () => { let r; const p = new Promise(res => { r = res; }); return { p, r }; };
const base = process.argv[1];

// 1. openai-compute: stale GET models must not overwrite newer POST probe.
{
  const mod = await import(pathToFileURL(base + "/openai-compute/ui/index.js").href);
  const dGet = defer(), dProbe = defer();
  const c = new Node("div");
  const cleanup = mod.mount("fleet_compute_card", c, {
    fetchExt: (p) => (p === "models" ? dGet.p : dProbe.p),
  });
  c.querySelector(".hm-oai-btn").click();
  dProbe.r({ configured: true, checked: true, online: true, host: "h", models: ["new"], model_count: 1 });
  await flush();
  assert.equal(c.querySelector(".hm-oai-badge").textContent, "Online");
  dGet.r({ configured: true, checked: true, online: false, host: "h", models: [], model_count: 0, error: "old" });
  await flush();
  assert.equal(c.querySelector(".hm-oai-badge").textContent, "Online");
  cleanup();
}

// 2. info-feed: stale GET items must not overwrite newer POST refresh.
{
  const mod = await import(pathToFileURL(base + "/info-feed/ui/index.js").href);
  const dGet = defer(), dRef = defer();
  const c = new Node("div");
  const cleanup = mod.mount("nav_tab", c, {
    fetchExt: (p) => (p === "items" ? dGet.p : dRef.p),
    notifyBadges: () => {},
  });
  c.querySelector(".hm-feed-btn-primary").click();
  dRef.r({ configured: true, unread: 1, errors: [], items: [{ id: "1", title: "Fresh", read: false }] });
  await flush();
  assert.equal(c.querySelector(".hm-feed-pill").textContent, "1 unread");
  dGet.r({ configured: true, unread: 9, errors: [], items: [{ id: "0", title: "Stale", read: false }] });
  await flush();
  assert.equal(c.querySelector(".hm-feed-pill").textContent, "1 unread");
  cleanup();
}

// 3. webhook-inbox: stale GET events must not overwrite newer GET events after clear.
{
  const mod = await import(pathToFileURL(base + "/webhook-inbox/ui/index.js").href);
  const d1 = defer(), dClear = defer(), d2 = defer();
  let gets = 0;
  const c = new Node("div");
  const cleanup = mod.mount("nav_tab", c, {
    fetchExt: (p) => (p === "clear" ? dClear.p : (++gets === 1 ? d1.p : d2.p)),
    notifyBadges: () => {},
  });
  c.querySelector(".hm-hook-btn-danger").click();
  dClear.r({ unread: 0, count: 0 });
  await flush();
  d2.r({ configured: true, unread: 0, events: [] });
  await flush();
  assert.equal(c.querySelector(".hm-hook-pill").textContent, "0 unread");
  d1.r({ configured: true, unread: 3, events: [{ id: "e1", summary: "Old", read: false }] });
  await flush();
  assert.equal(c.querySelector(".hm-hook-pill").textContent, "0 unread");
  cleanup();
}
console.log("UI_RACE_OK");
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script, str(MODULES_DIR)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("UI_RACE_OK", proc.stdout)

    def test_api_connector_percent_redaction_and_non_finite_json(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                routes = {
                    "/json": (
                        "application/vnd.demo%2fke%79+json",
                        b'{"a":"demo%2fkey","b":"demo%2Fkey","c":"demo%2fke%79","demo%2fkey":"k"}',
                    ),
                    "/raw": (
                        "text/plain",
                        b"plain demo/key low demo%2fkey up demo%2Fkey mix demo%2fke%79 esc demo%2\\u0066key",
                    ),
                    "/space": (
                        "application/vnd.demo+key",
                        b'{"p":"demo+key","q":"demo%20key"}',
                    ),
                    "/inf": (
                        "application/json",
                        b'{"n": 1e400, "s": "demo%2fkey"}',
                    ),
                    "/inftop": (
                        "application/json",
                        b"1e400",
                    ),
                    "/ctcase": (
                        "application/vnd.%44emo%2f%4bey",
                        b"ok",
                    ),
                }
                ctype, payload = routes[self.path]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("api-connector", config={"base_url": base, "api_key": "demo/key"})
            try:
                for route in ("/json", "/raw", "/inf"):
                    st, _, data, raw = _call(ctx, "POST", "request", body={"method": "GET", "path": route})
                    self.assertEqual(st, 200, f"route={route}, data={data}")
                    body_low = data["body"].lower()
                    for needle in ("demo/key", "demo%2fkey", "demo%2fke%79", "demo%2\\u0066key"):
                        self.assertNotIn(needle, body_low, f"route={route} leaked {needle!r} in body")
                    self.assertIn("[REDACTED]", data["body"])
                st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/json"})
                self.assertNotIn("demo", data["content_type"].lower())
                self.assertIn("[REDACTED]", data["content_type"])
                inner = json.loads(data["body"])
                self.assertEqual(inner, {"a": "[REDACTED]", "b": "[REDACTED]", "c": "[REDACTED]", "[REDACTED]": "k"})

                st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/inftop"})
                self.assertEqual((st, data["body"]), (200, "1e400"))

                ctx.config["api_key"] = "Demo/Key"
                st, _, data, _ = _call(ctx, "POST", "request", body={"method": "GET", "path": "/ctcase"})
                self.assertEqual(st, 200)
                self.assertNotIn("demo", data["content_type"].lower())
                self.assertIn("[REDACTED]", data["content_type"])

                ctx.config["api_key"] = "demo key"
                st, _, data, raw = _call(ctx, "POST", "request", body={"method": "GET", "path": "/space"})
                self.assertEqual(st, 200)
                self.assertNotIn(b"demo", raw.lower())
                self.assertEqual(json.loads(data["body"]), {"p": "[REDACTED]", "q": "[REDACTED]"})
            finally:
                ctx._close()

    def test_request_credentials_stay_out_of_diagnostics(self):
        secret = "private+key &value"
        path = "/check?v=1&q=hello%20world&key=" + urlparse.quote_plus(secret)
        base = "https://example.test/private-target"
        for module, get, post, header, prefix in (
            ("api-connector", "info", "request", "X-Private", "Token "),
            ("openai-compute", "models", "probe", "Authorization", "Bearer "),
        ):
            with self.subTest(module=module), mock.patch("urllib.request.build_opener") as build:
                opener = build.return_value
                opener.open.side_effect = urlerror.URLError(f"{header}: {prefix}{secret} at {base}{path}")
                ctx = _mount_backend(module, config={
                    "base_url": base, "api_key": secret, "default_path": path,
                    "auth_header": header, "auth_prefix": prefix, "provider_label": f"Lab {secret}",
                })
                self.addCleanup(ctx._close)
                st, _, info, before = _call(ctx, "GET", get)
                self.assertEqual(st, 200)
                if get == "info":
                    self.assertEqual(info["default_path"], "/check?v=1&q=hello%20world&key=[REDACTED]")
                else:
                    self.assertEqual(info["label"], "Lab [REDACTED]")
                body = {"method": "GET", "path": path} if post == "request" else None
                st, _, data, failed = _call(ctx, "POST", post, body=body)
                self.assertEqual(st, 502)
                self.assertIn(data["error"], ("upstream_unreachable", "Endpoint unreachable"))
                req = opener.open.call_args.args[0]
                self.assertEqual(req.get_header(header.capitalize()), prefix + secret)
                self.assertNotIn(header.capitalize(), req.headers)
                for private in (secret, urlparse.quote_plus(secret), header, prefix, "private-target"):
                    self.assertNotIn(private.encode(), before + failed)

    def test_redaction_standard_forms_and_text_fidelity(self):
        api = _load_script("_api_echo", MODULES_DIR / "api-connector/backend.py")
        oai = _load_script("_oai_echo", MODULES_DIR / "openai-compute/backend.py")
        secret = "Ab%41/é +&?"
        forms = [secret, urlparse.quote(secret), urlparse.quote(secret, safe=""), urlparse.quote_plus(secret)]
        plain = "All systems OK. 100% ready.\nhttps://example.test/a%2Fb?q=caf%C3%A9+tea&x=%ff&n=42 %z %2"
        echo = plain + " | " + " | ".join(forms)
        expected = plain + " | [REDACTED]" * len(forms)
        self.assertEqual(api._preview(echo.encode(), secret, False), (expected, False))
        doc = {"data": [{"id": f"m{i}-{form}"} for i, form in enumerate(forms)]}
        self.assertEqual(oai._extract_models(doc, secret), [f"m{i}-[REDACTED]" for i in range(len(forms))])
        for redact in (api._redact_text, oai._redact_secret):
            self.assertEqual(redact(plain, "demo key"), plain)
            self.assertEqual(redact(plain + " café d%65mo+key %2f", "demo key"), plain + " café [REDACTED] %2f")
        self.assertEqual(api._clean_content_type("application/vnd.%44emo%2f%4bey+json", "demo/key"),
                         "application/vnd.[REDACTED]+json")

    def test_redaction_short_special_and_repetitive_inputs(self):
        api = _load_script("_api_short", MODULES_DIR / "api-connector/backend.py")
        oai = _load_script("_oai_short", MODULES_DIR / "openai-compute/backend.py")
        for redact in (api._redact_text, oai._redact_secret):
            self.assertEqual(redact("keep %20 + words", ""), "keep %20 + words")
            self.assertEqual(redact("", "x"), "")
            self.assertEqual(redact("E %45 %20", "E"), "[REDACTED] [REDACTED] %20")
            for key in ("x", "%", "+", "/", "[", "]", ".*?"):
                with self.subTest(redact=redact.__name__, key=key):
                    text = f"left {key} middle {urlparse.quote_plus(key)} right"
                    self.assertEqual(redact(text, key), "left [REDACTED] middle [REDACTED] right")
            key = "%" * 240 + "Z"
            repeated = "%25" * 80000
            started = process_time()
            self.assertEqual(redact(repeated + " " + key, key), repeated + " [REDACTED]")
            self.assertLess(process_time() - started, 5)
        for key in ('"', "E", "123"):
            doc = {"echo": key, "n": 123}
            preview, _ = api._preview(json.dumps(doc).encode(), key, False)
            self.assertEqual(json.loads(preview), {"echo": "[REDACTED]", "n": "[REDACTED]" if key == "123" else 123})

    def test_webhook_inbox_non_dict_roots_and_escape_redaction(self):
        secret = "demo/key"
        ctx = _mount_backend("webhook-inbox", config={"signing_secret": secret})
        try:
            payloads = (
                b'["demo\\/key"]',
                b'"demo\\u002fkey"',
                b"true",
                b"null",
                b"42",
                b'[1e400, "demo\\u002fkey"]',
                b'["demo\\/key", "demo\\u002fkey"',
            )
            for body in payloads:
                sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
                st, _, data, _ = _call(ctx, "POST", "ingest", body=body, headers={"X-Webhook-Signature-256": sig})
                self.assertEqual((st, data["accepted"]), (202, True), f"body={body!r}")
            st, _, evs, raw = _call(ctx, "GET", "events")
            self.assertEqual(st, 200)
            self.assertEqual(len(evs["events"]), len(payloads))
            low = raw.lower()
            for needle in (b"demo/key", b"demo\\/key", b"demo\\u002fkey", b"demo"):
                self.assertNotIn(needle, low)
            previews = [ev["payload_preview"] for ev in evs["events"]]
            self.assertIn("true", previews)
            self.assertIn("null", previews)
            self.assertIn("42", previews)
            self.assertGreaterEqual(sum("[REDACTED]" in p for p in previews), 4)
        finally:
            ctx._close()

    def test_info_feed_huge_int_id_and_overflow_isolation(self):
        huge_id = str(10 ** 400)
        huge_feed = f'{{"items":[{{"id":{huge_id},"title":"HugeInt"}}]}}'.encode("utf-8")
        good = b'<?xml version="1.0" encoding="UTF-8"?><rss><channel><item><title>GoodAfterHuge</title><link>https://example.test/g2</link></item></channel></rss>'

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                ctype, payload = ("application/feed+json", huge_feed) if self.path == "/huge" else ("application/rss+xml", good)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        with TemporaryDirectory() as data_dir, _local_server(Handler) as base:
            ctx = _mount_backend("info-feed", data_dir=Path(data_dir), config={"feed_urls": f"{base}/huge\n{base}/good"})
            try:
                st, _, data, _ = _call(ctx, "POST", "refresh")
                self.assertEqual(st, 200)
                titles = {item["title"] for item in data["items"]}
                self.assertEqual(titles, {"HugeInt", "GoodAfterHuge"})
                self.assertEqual(data["errors"], [])
            finally:
                ctx._close()

            mod = _load_script("_test_info_feed_ovf", MODULES_DIR / "info-feed/backend.py")
            ctx_ovf = _StubContext("info-feed", MODULES_DIR / "info-feed", data_dir=Path(data_dir), config={"feed_urls": f"{base}/huge\n{base}/good"})
            mod.register_hub(ctx_ovf)
            ctx_ovf._activate()
            try:
                with mock.patch.object(mod, "_parse_json_feed", side_effect=OverflowError("boom")):
                    st, _, data, _ = _call(ctx_ovf, "POST", "refresh")
                self.assertEqual(st, 200)
                self.assertEqual([item["title"] for item in data["items"]], ["GoodAfterHuge"])
                self.assertEqual(len(data["errors"]), 1)
            finally:
                ctx_ovf._close()

    def test_openai_compute_get_models_mid_probe_does_not_invalidate(self):
        b_entered = threading.Event()
        release_b = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                auth = self.headers.get("Authorization") or ""
                if auth == "Bearer B":
                    b_entered.set()
                    release_b.wait(timeout=5)
                    models = [{"id": "model-b"}]
                else:
                    models = [{"id": "model-a"}]
                raw = json.dumps({"data": models}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        with _local_server(Handler) as base:
            ctx = _mount_backend("openai-compute", config={"base_url": f"{base}/v1", "api_key": "A"})
            try:
                st, _, data, _ = _call(ctx, "POST", "probe")
                self.assertEqual((st, data["models"]), (200, ["model-a"]))

                ctx.config["api_key"] = "B"
                res_b = {}

                def _probe_b():
                    res_b["val"] = _call(ctx, "POST", "probe")

                t = threading.Thread(target=_probe_b)
                t.start()
                self.assertTrue(b_entered.wait(timeout=5))

                st_mid, _, mid, _ = _call(ctx, "GET", "models")
                self.assertEqual((st_mid, mid["checked"], mid["models"]), (200, False, []))

                release_b.set()
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
                self.assertEqual((res_b["val"][0], res_b["val"][2]["online"], res_b["val"][2]["models"]), (200, True, ["model-b"]))

                st_after, _, after, _ = _call(ctx, "GET", "models")
                self.assertEqual((st_after, after["checked"], after["online"], after["models"]), (200, True, True, ["model-b"]))
            finally:
                release_b.set()
                ctx._close()

    def test_local_rag_host_first_redact_and_invalid_api_key(self):
        rag_mod = _load_script("_test_local_rag_b7", MODULES_DIR / "local-rag/backend.py")
        with mock.patch.object(rag_mod, "_SECRET_RE") as fake_re:
            out = rag_mod._redact_text("token=secret123")
            self.assertEqual(out, "[REDACTED]")
            fake_re.sub.assert_not_called()

        ctx = _mount_backend("local-rag", config={"endpoint_url": "http://127.0.0.1:9/query", "api_key": ""})
        try:
            for bad_key in (" sk", "sk ", "sk\u00a0", "sk\r\n1", "sk\u0100", " ", 123):
                ctx.config["api_key"] = bad_key
                st, _, data, _ = _call(ctx, "POST", "context", body={"query": "hi"})
                self.assertEqual((st, data["error"]), (400, "invalid_config"), f"bad_key={bad_key!r}")
        finally:
            ctx._close()

    def test_module_uis_dual_slot_ordering_and_mutation_serialization(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

class Node extends EventTarget {
  constructor(tag) {
    super();
    this.tagName = tag.toUpperCase();
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.dataset = {};
    this.children = [];
    this.value = "";
    this.type = "";
    this.href = "";
  }
  append(...items) {
    for (const item of items) { item.parent = this; this.children.push(item); }
  }
  replaceChildren(...items) {
    this.children = [];
    this.append(...items);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
  }
  setAttribute(k, v) { this[k] = v; }
  querySelectorAll(sel) {
    const cls = sel.startsWith(".") ? sel.slice(1) : null;
    const tag = cls ? null : sel.toUpperCase();
    const out = [];
    for (const c of this.children) {
      if ((cls && c.className.split(/\s+/).includes(cls)) || (tag && c.tagName === tag)) out.push(c);
      out.push(...c.querySelectorAll(sel));
    }
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  click() { this.dispatchEvent(new Event("click")); }
}
globalThis.document = { createElement: (t) => new Node(t) };
globalThis.window = new EventTarget();
const flush = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };
const defer = () => { let r, j; const p = new Promise((res, rej) => { r = res; j = rej; }); return { p, r, j }; };
const base = process.argv[1];

// B9a: dual-slot openai-compute initiation ordering (both return orders -> B wins on both slots).
for (const bFirst of [false, true]) {
  const mod = await import(pathToFileURL(base + "/openai-compute/ui/index.js").href + `?case=${bFirst ? 2 : 1}`);
  const dInitA = defer(), dInitB = defer(), dProbeA = defer(), dProbeB = defer();
  const cA = new Node("div"), cB = new Node("div");
  const unA = mod.mount("fleet_compute_card", cA, { fetchExt: (p) => (p === "models" ? dInitA.p : dProbeA.p) });
  const unB = mod.mount("topology_node_card", cB, { fetchExt: (p) => (p === "models" ? dInitB.p : dProbeB.p) });
  dInitA.r({ configured: true, checked: false, host: "h", models: [], model_count: 0 });
  dInitB.r({ configured: true, checked: false, host: "h", models: [], model_count: 0 });
  await flush();
  cA.querySelector(".hm-oai-btn").click(); // earlier seq
  cB.querySelector(".hm-oai-btn").click(); // later seq
  const payA = { configured: true, checked: true, online: true, host: "A", models: ["mA"], model_count: 1 };
  const payB = { configured: true, checked: true, online: true, host: "B", models: ["mB"], model_count: 1 };
  if (bFirst) {
    dProbeB.r(payB);
    await flush();
    dProbeA.r(payA);
    await flush();
  } else {
    dProbeA.r(payA);
    await flush();
    dProbeB.r(payB);
    await flush();
  }
  assert.equal(cA.querySelector(".hm-oai-chip").textContent, "mB");
  assert.equal(cB.querySelector(".hm-oai-chip").textContent, "mB");
  unA();
  unB();
}

// B9b-1: info-feed two concurrent markRead serialize FIFO and end in authoritative state.
{
  const mod = await import(pathToFileURL(base + "/info-feed/ui/index.js").href + "?case=b9b");
  const state = [
    { id: "i1", title: "One", read: false },
    { id: "i2", title: "Two", read: false },
    { id: "i3", title: "Three", read: false },
  ];
  const log = [];
  const pending = new Map();
  let badges = 0;
  let initDone = false;
  const c = new Node("div");
  const un = mod.mount("nav_tab", c, {
    fetchExt: (p, opts) => {
      if (p === "items") {
        log.push("GET:items");
        const snap = () => ({ configured: true, unread: state.filter(x => !x.read).length, errors: [], items: state.map(x => ({ ...x })) });
        if (!initDone) { initDone = true; return Promise.resolve(snap()); }
        return Promise.resolve(snap());
      }
      const body = JSON.parse(opts.body);
      const key = `POST:${p}:${body.id || "all"}`;
      log.push(key);
      const d = defer();
      pending.set(key, { d, body });
      return d.p;
    },
    notifyBadges: () => { badges += 1; },
  });
  await flush();
  const btns = c.querySelectorAll(".hm-feed-mark");
  assert.equal(btns.length, 3);
  btns[0].click();
  btns[1].click();
  await flush();
  // Second POST must not start until first POST settles.
  assert.deepEqual(log, ["GET:items", "POST:read:i1"]);
  state[0].read = true;
  pending.get("POST:read:i1").d.r({ unread: 2, count: 2 });
  await flush();
  assert.deepEqual(log, ["GET:items", "POST:read:i1", "POST:read:i2"]);
  state[1].read = true;
  pending.get("POST:read:i2").d.r({ unread: 1, count: 1 });
  await flush();
  assert.deepEqual(log, ["GET:items", "POST:read:i1", "POST:read:i2", "GET:items"]);
  assert.equal(c.querySelector(".hm-feed-pill").textContent, "1 unread");
  assert.equal(c.querySelectorAll(".hm-feed-mark").length, 1);
  assert.equal(badges, 1);
  un();
}

// B9b-2: webhook-inbox clear + markRead serialize FIFO and end in authoritative state.
{
  const mod = await import(pathToFileURL(base + "/webhook-inbox/ui/index.js").href + "?case=b9b");
  let events = [
    { id: "e1", summary: "First", read: false },
    { id: "e2", summary: "Second", read: false },
  ];
  const log = [];
  const pending = new Map();
  let badges = 0;
  const c = new Node("div");
  const un = mod.mount("nav_tab", c, {
    fetchExt: (p, opts) => {
      if (p === "events") {
        log.push("GET:events");
        return Promise.resolve({ configured: true, unread: events.filter(x => !x.read).length, events: events.map(x => ({ ...x })) });
      }
      const key = p === "clear" ? "POST:clear" : `POST:read:${JSON.parse(opts.body).id}`;
      log.push(key);
      const d = defer();
      pending.set(key, d);
      return d.p;
    },
    notifyBadges: () => { badges += 1; },
  });
  await flush();
  const markBtn = c.querySelector(".hm-hook-mark");
  const clearBtn = c.querySelector(".hm-hook-btn-danger");
  clearBtn.click();
  markBtn.click();
  await flush();
  assert.deepEqual(log, ["GET:events", "POST:clear"]);
  events = [];
  pending.get("POST:clear").r({ unread: 0, count: 0 });
  await flush();
  assert.deepEqual(log, ["GET:events", "POST:clear", "POST:read:e1"]);
  pending.get("POST:read:e1").r({ unread: 0, count: 0 });
  await flush();
  assert.deepEqual(log, ["GET:events", "POST:clear", "POST:read:e1", "GET:events"]);
  assert.equal(c.querySelector(".hm-hook-pill").textContent, "0 unread");
  assert.equal(clearBtn.disabled, true);
  assert.equal(badges, 1);
  un();
}
console.log("UI_ORDER_OK");
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script, str(MODULES_DIR)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("UI_ORDER_OK", proc.stdout)

    def test_r1c_regression_guards(self):
        import re as _re
        builder = _load_script("_test_build_modules_r1c", ROOT / "scripts/build_modules.py")
        # B2: non-IPv6 empty port rejected.
        for bad in ("https://example.test:/", "https://127.0.0.1:/", "https://example.test:"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                builder._validate_base_url(bad, None)

        # B4a: mixed %20 and + in one string, compound escape in Content-Type, and zero secret cached in re._cache.
        api_mod = _load_script("_test_api_r1c", MODULES_DIR / "api-connector/backend.py")
        oai_mod = _load_script("_test_oai_r1c", MODULES_DIR / "openai-compute/backend.py")
        _re.purge()
        space_secret = "demo key"
        mixed = "x d%65mo%20key y d%65mo+key z"
        self.assertEqual(api_mod._redact_text(mixed, space_secret), "x [REDACTED] y [REDACTED] z")
        self.assertEqual(oai_mod._redact_secret(mixed, space_secret), "x [REDACTED] y [REDACTED] z")
        slash_secret = "demo/key"
        ct = api_mod._clean_content_type("application/vnd.demo%2\\u0066key", slash_secret)
        self.assertNotIn("demo", ct.lower())
        self.assertIn("[REDACTED]", ct)
        ct_upper = api_mod._clean_content_type("application/vnd.%44emo%2f%4bey", slash_secret)
        self.assertNotIn("demo", ct_upper.lower())
        self.assertIn("[REDACTED]", ct_upper)
        # B4a-2: Unicode multi-byte percent-encoded Content-Type case folding (Ékey vs %C3%89key, İkey vs %C4%B0key).
        ct_uni = api_mod._clean_content_type("application/vnd.%C3%89key", "Ékey")
        self.assertEqual(ct_uni, "application/vnd.[REDACTED]")
        ct_uni_lo = api_mod._clean_content_type("application/vnd.%c3%a9key", "Ékey")
        self.assertEqual(ct_uni_lo, "application/vnd.[REDACTED]")
        ct_doti = api_mod._clean_content_type("application/vnd.%C4%B0key", "İkey")
        self.assertEqual(ct_doti, "application/vnd.[REDACTED]")
        ct_doti_lit = api_mod._clean_content_type("application/vnd.İkey", "İkey")
        self.assertEqual(ct_doti_lit, "application/vnd.[REDACTED]")
        # B4a-1: literal percent sequences, raw and quoted once.
        for redact in (api_mod._redact_text, oai_mod._redact_secret):
            self.assertEqual(redact("v=a%41/b&w=a%2541%2Fb", "a%41/b"), "v=[REDACTED]&w=[REDACTED]")
            self.assertEqual(redact("1a%3 1a%253", "1a%3"), "[REDACTED] [REDACTED]")
        for cache_key in list(_re._cache):
            self.assertNotIn("demo", str(cache_key))
            self.assertNotIn("a%41", str(cache_key))

        # B4c: numeric webhook secret spanning 160-char summary boundary redacted before truncation.
        num_secret = "98765432109876543210"
        pad = "a" * 144
        raw_num = json.dumps([pad, int(num_secret)]).encode("utf-8")
        wh_ctx = _mount_backend("webhook-inbox", config={"signing_secret": num_secret})
        try:
            sig = "sha256=" + hmac.new(num_secret.encode("utf-8"), raw_num, hashlib.sha256).hexdigest()
            st, _, _, _ = _call(wh_ctx, "POST", "ingest", body=raw_num, headers={"X-Webhook-Signature-256": sig})
            self.assertEqual(st, 202)
            st, _, evs, _ = _call(wh_ctx, "GET", "events")
            self.assertEqual(st, 200)
            self.assertNotIn("9876", evs["events"][0]["summary"])
            self.assertIn("[REDACTED]", evs["events"][0]["summary"])
            self.assertNotIn("9876", evs["events"][0]["payload_preview"])
            self.assertIn("[REDACTED]", evs["events"][0]["payload_preview"])
        finally:
            for fn in reversed(getattr(wh_ctx, "_closers", getattr(wh_ctx, "closers", ()))):
                fn()

        # B9a & B9b: cross-mount cache vs probe, probeBtn stays disabled, tail GET failure restores both buttons.
        node = shutil.which("node")
        if not node:
            return
        script = r"""
import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";
const root = process.argv[1];
const def = () => { let r, j; const p = new Promise((a, b) => { r = a; j = b; }); return { p, r, j }; };
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
class El {
  constructor(tag) { this.tag = tag; this.className = ""; this.textContent = ""; this.dataset = {}; this.children = []; this.listeners = new Map(); this.disabled = false; this.hidden = false; }
  append(...xs) { this.children.push(...xs); }
  replaceChildren(...xs) { this.children = [...xs]; }
  addEventListener(k, fn) { (this.listeners.get(k) || this.listeners.set(k, []).get(k)).push(fn); }
  click() { for (const fn of this.listeners.get("click") || []) fn(); }
  querySelectorAll(sel) {
    const cls = sel.startsWith(".") ? sel.slice(1) : null;
    const out = [];
    const walk = n => { for (const c of n.children || []) { if (cls && String(c.className).split(" ").includes(cls)) out.push(c); walk(c); } };
    walk(this); return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
const winListeners = new Map();
globalThis.document = { createElement: t => new El(t) };
globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init?.detail; } };
globalThis.window = {
  addEventListener(k, fn) { (winListeners.get(k) || winListeners.set(k, new Set()).get(k)).add(fn); },
  removeEventListener(k, fn) { winListeners.get(k)?.delete(fn); },
  dispatchEvent(ev) { for (const fn of [...(winListeners.get(ev.type) || [])]) fn(ev); },
};

// B9a: A starts probe, B mounts and loads stale cache, A finishes -> B converges to A; B's own probe stays disabled when A broadcasts.
const oai = await import(pathToFileURL(path.join(root, "openai-compute/ui/index.js")).href);
const aModels = def(), aProbe = def(), bModels = def(), bProbe = def();
const ca = new El("div"), cb = new El("div");
const una = oai.mount("fleet_compute_card", ca, { fetchExt: (p) => p === "models" ? aModels.p : aProbe.p });
aModels.r({ configured: true, checked: false, host: "h" });
await flush();
ca.querySelector(".hm-oai-btn").click();
const unb = oai.mount("topology_node_card", cb, { fetchExt: (p) => p === "models" ? bModels.p : bProbe.p });
bModels.r({ configured: true, checked: true, online: false, host: "h", error: "old" });
await flush();
cb.querySelector(".hm-oai-btn").click();
assert.equal(cb.querySelector(".hm-oai-btn").disabled, true);
aProbe.r({ configured: true, checked: true, online: true, host: "h", model_count: 1, models: ["m1"] });
await flush();
assert.equal(cb.querySelector(".hm-oai-badge").textContent, "Online");
assert.equal(cb.querySelector(".hm-oai-btn").disabled, true);
bProbe.r({ configured: true, checked: true, online: true, host: "h", model_count: 2, models: ["m1", "m2"] });
await flush();
assert.equal(cb.querySelector(".hm-oai-btn").disabled, false);
assert.equal(ca.querySelector(".hm-oai-badge").textContent, "Online");
assert.equal(ca.querySelectorAll(".hm-oai-chip").length, 2);
una(); unb();

// B9b: info-feed two concurrent markRead where tail GET fails restores BOTH buttons and notifies badges.
const feed = await import(pathToFileURL(path.join(root, "info-feed/ui/index.js")).href);
const cf = new El("div");
let fBadges = 0, fGets = 0;
const r1 = def(), r2 = def(), fGet2 = def();
const unf = feed.mount("nav_tab", cf, {
  notifyBadges() { fBadges++; },
  fetchExt(p, init) {
    if (p === "items") { fGets++; return fGets === 1 ? Promise.resolve({ configured: true, unread: 2, items: [{ id: "1", title: "a", read: false }, { id: "2", title: "b", read: false }], errors: [] }) : fGet2.p; }
    if (p === "read") return JSON.parse(init.body).id === "1" ? r1.p : r2.p;
  },
});
await flush();
const [b1, b2] = cf.querySelectorAll(".hm-feed-mark");
b1.click(); b2.click();
assert.equal(b1.disabled, true); assert.equal(b2.disabled, true);
r1.r({ unread: 1 }); await flush();
r2.r({ unread: 0 }); await flush();
fGet2.j(new Error("boom")); await flush();
assert.equal(b1.disabled, false); assert.equal(b2.disabled, false);
assert.equal(fBadges, 1);
unf();
console.log("R1C_UI_OK");
"""
        proc = subprocess.run([node, "--input-type=module", "-e", script, str(MODULES_DIR)],
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("R1C_UI_OK", proc.stdout)

    def test_build_modules_rejects_protected_dirs_and_sensitive_filenames(self):
        builder = _load_script("_test_build_modules_r104", ROOT / "scripts/build_modules.py")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            dir_a = fake_home / ("." + "claude")
            dir_b = fake_home / ("." + "codex")
            dir_a.mkdir()
            dir_b.mkdir()
            safe_out = root / "safe-out"
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
                for base in (dir_a, dir_b):
                    with self.assertRaises(ValueError):
                        builder.build_modules(MODULES_DIR, base / "out", root / "reg.json")
                    self.assertFalse((base / "out").exists())
                    with self.assertRaises(ValueError):
                        builder.build_modules(MODULES_DIR, safe_out, base / "reg.json")
                    self.assertFalse((base / "reg.json").exists())
                    self.assertFalse(safe_out.exists())

                alias = root / "agent-link"
                linked = False
                if os.name == "nt":
                    proc = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(dir_a)],
                                          capture_output=True)
                    linked = proc.returncode == 0
                else:
                    try:
                        alias.symlink_to(dir_a)
                        linked = True
                    except (OSError, NotImplementedError):
                        linked = False
                if linked:
                    try:
                        with self.assertRaises(ValueError):
                            builder.build_modules(MODULES_DIR, alias / "out", root / "reg.json")
                        self.assertFalse((dir_a / "out").exists())
                    finally:
                        if os.name == "nt" and alias.exists():
                            alias.rmdir()
                        elif alias.is_symlink():
                            alias.unlink()

                sensitive = (
                    ".env", ".ENV", ".env.local", "secrets.json", "auth.json", "ssh-nodes.json",
                    "extensions.state.json", "loopback.token", "notify.json", ".git" + "config",
                    "state" + "_5.sqlite", "state" + "_5.sqlite-wal",
                    "tls.pem", "private.KEY", "id_rsa", "id_rsa.pub", "id_ed25519",
                )
                for name in sensitive:
                    with self.subTest(name=name):
                        with self.assertRaises(ValueError):
                            builder.build_modules(MODULES_DIR, safe_out, root / name)
                        self.assertFalse((root / name).exists())
                        self.assertFalse(safe_out.exists())
                        with self.assertRaises(ValueError):
                            builder.build_modules(MODULES_DIR, root / name, root / "reg.json")
                        self.assertFalse((root / name).exists())
                        self.assertFalse((root / "reg.json").exists())

                # Canonical/8.3-expanded sensitive leaf filename is rejected before writing.
                orig_long = builder._win_long_path
                def fake_long(text: str) -> str:
                    if os.path.basename(text).upper() == "SECRET~1.JSO":
                        return os.path.join(os.path.dirname(text), "secrets.json")
                    return orig_long(text)
                short_target = root / "SECRET~1.JSO"
                short_target.write_text("keep", encoding="utf-8")
                with mock.patch.object(builder, "_win_long_path", side_effect=fake_long), \
                        self.assertRaises(ValueError):
                    builder.build_modules(MODULES_DIR, safe_out, short_target)
                self.assertEqual(short_target.read_text(encoding="utf-8"), "keep")
                self.assertFalse(safe_out.exists())

            # Redirected protected agent root (.claude -> real_target) protects canonical target too.
            redir_home = root / "redir-home"
            real_target = root / "redir-real"
            redir_home.mkdir()
            real_target.mkdir()
            dot_agent = redir_home / ("." + "claude")
            r_linked = False
            if os.name == "nt":
                proc = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(dot_agent), str(real_target)],
                                      capture_output=True)
                r_linked = proc.returncode == 0
            else:
                try:
                    dot_agent.symlink_to(real_target)
                    r_linked = True
                except (OSError, NotImplementedError):
                    r_linked = False
            if r_linked:
                try:
                    with mock.patch.dict(os.environ, {"HOME": str(redir_home), "USERPROFILE": str(redir_home)}):
                        for target in (dot_agent / "out", real_target / "out"):
                            with self.assertRaises(ValueError):
                                builder.build_modules(MODULES_DIR, target, root / "reg.json")
                            self.assertFalse(target.exists())
                finally:
                    if os.name == "nt" and dot_agent.exists():
                        dot_agent.rmdir()
                    elif dot_agent.is_symlink():
                        dot_agent.unlink()

    def test_catalog_install_with_release_tag_and_module_version(self):
        builder = _load_script("_test_build_modules_r103", ROOT / "scripts/build_modules.py")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            reg_path = out / "registry.json"
            reg = builder.build_modules(MODULES_DIR, out, reg_path, tag="v0.6.0")
            entry = next(m for m in reg["modules"] if m["id"] == "local-rag")
            self.assertEqual(entry["version"], "0.1.0")
            reg_bytes = reg_path.read_bytes()
            arc_name = entry["url"].rsplit("/", 1)[-1]
            arc_bytes = (out / arc_name).read_bytes()
            expected_reg_url = f"{RELEASES}/download/v0.6.0/registry.json"
            seen = []

            def fake_fetch(url, _limit):
                seen.append(url)
                if url == expected_reg_url:
                    return reg_bytes
                if url == entry["url"]:
                    return arc_bytes
                raise AssertionError(f"unexpected url: {url}")

            res = install_extension(
                "local-rag",
                data_dir=root / "hub-data",
                release_tag="v0.6.0",
                expected_version="0.1.0",
                expected_sha256=entry["sha256"],
                trust=False,
                fetch=fake_fetch,
                notify_hub=False,
            )
            self.assertEqual((res["ok"], res["id"], res["version"], res["enabled"]), (True, "local-rag", "0.1.0", False))
            self.assertEqual(seen, [expected_reg_url, entry["url"]])


if __name__ == "__main__":
    unittest.main()
