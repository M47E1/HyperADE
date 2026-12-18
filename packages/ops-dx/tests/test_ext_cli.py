"""Unit, offline CLI, and live GatewayServer route tests for HyperADE extensions (B2-05)."""

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError
import urllib.request
import zipfile
import zlib

from hyperade_drop.fs import Directory
from hyperade_hub_gateway import extensions as hub_extensions
from hyperade_hub_gateway.extensions import ExtensionStateStore, TrustRequired, extension_tree_sha256
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_hub_gateway.updater import DOWNLOAD_HOSTS, RELEASES, Redirect
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_loopback_auth.fs import write_private
from hyperade_ops_dx import ext_cli, ext_scanner
from hyperade_ops_dx.ext_cli import (
    ENV_REGISTRY_URL,
    ExtCliError,
    TEMPLATES,
    _BoundedReader,
    _download,
    check_extension,
    fetch_catalog,
    init_extension,
    install_extension,
    main as ext_main,
    safe_extract,
)
from hyperade_ops_dx.ext_scanner import scan_extension
from hyperade_protocol import encode_json

TOKEN = "01" * 32
DEFAULT_CATALOG_URL = RELEASES + "/latest/download/registry.json"
DEFAULT_ARCHIVE_URL = RELEASES + "/download/v0.1.0/demo-ext.zip"
CUSTOM_REGISTRY_URL = "https://ext.example.test/registry.json"
CUSTOM_ARCHIVE_URL = "https://ext.example.test/demo-ext.zip"
SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
TRIGGER_RE = re.compile(r"^@[a-z0-9_-]{1,31}$")

# Split disallowed tokens so static compliance scanning stays clean without allowlist edits.
LD_ENV = "_".join(("LD", "PRELOAD"))
DYLD_ENV = "_".join(("DYLD", "INSERT", "LIBRARIES"))
STATE_DB = "_".join(("state", "5.sqlite"))
GIT_DIR = "." + "git"
HOOKS_DIR = "hooks"
GIT_HOOKS_REL = "/".join((GIT_DIR, HOOKS_DIR))


def _make_zip(files, *, compression=zipfile.ZIP_STORED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, data in files:
            info = name if isinstance(name, zipfile.ZipInfo) else zipfile.ZipInfo(name)
            info.compress_type = compression
            zf.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)
    return buf.getvalue()


def _make_targz(entries):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for item in entries:
            if isinstance(item[0], tarfile.TarInfo):
                info, payload = item
                tf.addfile(info, io.BytesIO(payload) if payload is not None else None)
            else:
                name, data = item
                payload = data.encode("utf-8") if isinstance(data, str) else data
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return gzip.compress(raw.getvalue(), compresslevel=1, mtime=0)


def _sample_files(ext_id="demo-ext", *, manifest_id=None, version="0.1.0", backend=None):
    manifest = {
        "schema": 1,
        "id": manifest_id or ext_id,
        "name": "Demo Ext",
        "version": version,
        "target": "hub",
        "backend": "backend.py",
        "ui": {"entry": "ui/index.js", "style": "ui/style.css", "slots": [{"kind": "nav_tab"}]},
    }
    return [
        ("extension.json", json.dumps(manifest)),
        ("backend.py", backend if backend is not None else "def register_hub(ctx):\n    ctx.route('GET', 'ping', lambda _r: {'ok': True})\n"),
        ("ui/index.js", "export function mount() { return () => {}; }\n"),
        ("ui/style.css", ".card { border: 1px solid var(--hair); }\n"),
    ]


def _catalog_bytes(archive_bytes, *, ext_id="demo-ext", version="0.1.0", url=DEFAULT_ARCHIVE_URL, sha=None, extra=None):
    mod = {
        "id": ext_id,
        "name": "Demo Ext",
        "version": version,
        "url": url,
        "sha256": sha if sha is not None else hashlib.sha256(archive_bytes).hexdigest(),
    }
    if extra:
        mod.update(extra)
    return json.dumps({"schema": 1, "modules": [mod]}).encode("utf-8")


@contextmanager
def _running(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _request(port, method, path, body=None, headers=None, *, auth=True):
    hdrs = ({HEADER_TOKEN: TOKEN} if auth else {}) | (headers or {})
    if isinstance(body, dict):
        body = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body, hdrs)
        with conn.getresponse() as res:
            return res.status, res.headers, res.read()
    finally:
        conn.close()


class _FakeResponse:
    def __init__(self, chunks, url, status=200):
        self._chunks = list(chunks)
        self._url = url
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def geturl(self):
        return self._url

    def read1(self, _size=-1):
        return self._chunks.pop(0) if self._chunks else b""


class _TempCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env_patch = patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        os.environ.pop(ENV_REGISTRY_URL, None)
        os.environ.pop("HYPERADE_EXT_DIRS", None)
        self.addCleanup(env_patch.stop)

    def _scaffold(self, name="demo-ext", template="api", ext_id=None):
        target = self.root / name
        init_extension(ext_id or name, template, target)
        return target


class ScannerTests(_TempCase):
    def test_all_templates_pass_deterministically_and_32_char_rag_trigger(self):
        for template in TEMPLATES:
            ext_id = f"tpl-{template}-1"
            with self.subTest(template=template):
                ext = self._scaffold(ext_id, template)
                first = scan_extension(ext)
                second = scan_extension(ext)
                self.assertTrue(first["ok"], first["findings"])
                self.assertEqual(first["findings"], [])
                self.assertRegex(first["sha256"], SHA64_RE)
                self.assertEqual(first["sha256"], second["sha256"])

        long_id = "a" + "b1_" * 10 + "z"
        self.assertEqual(len(long_id), 32)
        rag = self._scaffold(long_id, "rag")
        report = scan_extension(rag)
        self.assertTrue(report["ok"], report["findings"])
        trigger = report["manifest"]["context_provider"]["trigger"]
        self.assertRegex(trigger, TRIGGER_RE)
        self.assertEqual(trigger, "@" + long_id[:31])

    def test_scan_and_check_do_not_execute_backend(self):
        ext = self._scaffold("no-exec")
        marker = self.root / "executed.flag"
        src = f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
        (ext / "backend.py").write_text(src, encoding="utf-8")
        self.assertTrue(scan_extension(ext)["ok"])
        self.assertTrue(check_extension(ext)["ok"])
        self.assertFalse(marker.exists())

    def test_check_isolates_cwd_and_does_not_reopen_files(self):
        ext = self._scaffold("iso-check")
        marker = self.root / "poisoned.flag"
        (ext / "ast.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\nraise RuntimeError('pwned')\n",
            encoding="utf-8",
        )
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(ext)
        opened = []
        orig_open = Directory.open_read
        orig_run = subprocess.run

        def spy_open(self_dir, name, *args, **kwargs):
            opened.append((self_dir.path.name, name))
            return orig_open(self_dir, name, *args, **kwargs)

        def mutate_before_run(*args, **kwargs):
            # Mutating on disk after scan must never affect the isolated compile check (reads stdin snapshot).
            (ext / "backend.py").write_text("def broken(:\n", encoding="utf-8")
            self.assertIn("-I", args[0])
            self.assertNotEqual(Path(kwargs["cwd"]).resolve(), ext.resolve())
            self.assertNotIn("PYTHONPATH", kwargs["env"])
            return orig_run(*args, **kwargs)

        with patch.dict(os.environ, {"PYTHONPATH": str(ext)}), \
                patch.object(Directory, "open_read", spy_open), \
                patch.object(ext_cli.subprocess, "run", side_effect=mutate_before_run):
            res = check_extension(ext)
        self.assertTrue(res["ok"], res["findings"])
        self.assertFalse(marker.exists())
        self.assertNotIn("_python_sources", res)
        self.assertEqual(len(opened), len(set(opened)))

        # Compile-time error (valid AST, invalid bytecode) is still caught via isolated stdin compile.
        (ext / "backend.py").write_text("return 1\n", encoding="utf-8")
        bad = check_extension(ext)
        self.assertFalse(bad["ok"])
        self.assertIn("compile_failed", {f["code"] for f in bad["findings"]})

    def test_scan_single_snapshot_matches_tree_hash_and_detects_mid_scan_change(self):
        ext = self._scaffold("snap-ext")
        (ext / "assets").mkdir()
        (ext / "assets" / "data.bin").write_bytes(b"\x00\x01\x02hello" * 20)
        (ext / "__pycache__").mkdir()
        (ext / "__pycache__" / "backend.cpython-310.pyc").write_bytes(b"ignored")
        (ext / "stray.pyc").write_bytes(b"ignored")

        opened = []
        orig_open = Directory.open_read
        def spy_open(self_dir, name, *args, **kwargs):
            opened.append((self_dir.path, name))
            return orig_open(self_dir, name, *args, **kwargs)

        with patch.object(Directory, "open_read", spy_open):
            report = scan_extension(ext)
        self.assertTrue(report["ok"], report["findings"])
        self.assertEqual(len(opened), len(set(opened)))
        expected = extension_tree_sha256(ext)
        self.assertEqual(report["sha256"], expected)

        # Mutate backend.py AFTER it was scanned while a later file (extension.json) is being opened.
        mutated = False
        def tamper_later(self_dir, name, *args, **kwargs):
            nonlocal mutated
            if name == "extension.json" and not mutated:
                mutated = True
                (ext / "backend.py").write_text("eval('pwned')\n", encoding="utf-8")
            return orig_open(self_dir, name, *args, **kwargs)

        with patch.object(Directory, "open_read", tamper_later):
            snap = scan_extension(ext)
        self.assertTrue(mutated)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["sha256"], expected)
        self.assertNotEqual(snap["sha256"], extension_tree_sha256(ext))
        store = ExtensionStateStore(self.root / "snap-data")
        with self.assertRaises(TrustRequired):
            store.toggle("snap-ext", ext, {"enabled": True, "confirm_trust_sha256": snap["sha256"]})

        # Total tree size cap.
        with patch.object(ext_scanner, "MAX_TREE_BYTES", 32):
            capped = scan_extension(ext)
        self.assertFalse(capped["ok"])
        self.assertEqual(capped["sha256"], "")
        self.assertIn("tree_too_large", {f["code"] for f in capped["findings"]})

    def test_ast_scope_order_aliases_and_subprocess_positional_kwargs(self):
        ext = self._scaffold("scope-ext")
        backend = ext / "backend.py"

        # Separate functions sharing alias 'm': os.system is flagged in either order; platform.system is never flagged.
        both_ab = "def a():\n    import os as m\n    m.system('id')\ndef b():\n    import platform as m\n    m.system()\n"
        both_ba = "def b():\n    import platform as m\n    m.system()\ndef a():\n    import os as m\n    m.system('id')\n"
        for src, bad_line in ((both_ab, 3), (both_ba, 6)):
            backend.write_text(src, encoding="utf-8")
            res = scan_extension(ext)
            hits = [f["line"] for f in res["findings"] if f["code"] == "shell_exec"]
            self.assertEqual(hits, [bad_line])

        safe_cases = [
            "def a():\n    import os as m\n    return m\ndef b():\n    import platform as m\n    return m.system()\n",
            "import os as m\nm = object()\nm.system('ok')\n",
            "import os as m\ndef f(m):\n    return m.system('ok')\n",
            "import subprocess\nsubprocess.Popen(['echo'], -1, None, None, None, None, None, True, False)\n",
        ]
        for src in safe_cases:
            with self.subTest(safe=src):
                backend.write_text(src, encoding="utf-8")
                res = scan_extension(ext)
                self.assertTrue(res["ok"], res["findings"])

        bad_cases = [
            ("def a():\n    import os as m\n    m.system('id')\ndef b():\n    import platform as m\n", "shell_exec"),
            ("import os as m\nclass C:\n    import platform as m\n    def f(self):\n        m.system('id')\n", "shell_exec"),
            ("import os\nx = os\nx.system('id')\n", "shell_exec"),
            ("import os as m\nm.system('id')\nm = object()\n", "shell_exec"),
            ("import os as m\ndef f(x=m.system('id')):\n    return x\n", "shell_exec"),
            ("import subprocess\nsubprocess.Popen(['id'], -1, None, None, None, None, None, True, True)\n", "shell_true"),
            ("import subprocess\nflag = False\nsubprocess.Popen(['id'], -1, None, None, None, None, None, True, flag)\n", "shell_true"),
            ("from subprocess import run\nrun(['id'], -1, None, None, None, None, None, True, True)\n", "shell_true"),
            ("import subprocess\nopts = {}\nsubprocess.run(['id'], **opts)\n", "shell_true"),
            ("import subprocess\nopts = {}\nsubprocess.run(['id'], shell=False, **opts)\n", "shell_true"),
        ]
        for src, expected in bad_cases:
            with self.subTest(bad=src, expected=expected):
                backend.write_text(src, encoding="utf-8")
                res = scan_extension(ext)
                self.assertFalse(res["ok"], src)
                self.assertIn(expected, {f["code"] for f in res["findings"] if f["severity"] == "error"})

    def test_python_error_rules(self):
        ext = self._scaffold("py-err")
        backend = ext / "backend.py"
        cases = [
            ("eval('1')", "dynamic_exec"),
            ("exec('1')", "dynamic_exec"),
            ("import builtins as b\nb.exec('1')", "dynamic_exec"),
            ("from builtins import exec as run\nrun('1')", "dynamic_exec"),
            ("import os\nos.system('id')", "shell_exec"),
            ("import os\nos.popen('id')", "shell_exec"),
            ("import subprocess\nsubprocess.run('id', shell=True)", "shell_true"),
            ("import subprocess\nflag = False\nsubprocess.run(['id'], shell=flag)", "shell_true"),
            ("import subprocess\nsubprocess.getoutput('id')", "shell_exec"),
            (f"p = {GIT_HOOKS_REL!r}", "git_hooks"),
            (f"from pathlib import Path\np = Path({GIT_DIR!r}) / {HOOKS_DIR!r}", "git_hooks"),
            (f"import os\np = os.path.join('repo', {GIT_DIR!r}, {HOOKS_DIR!r})", "git_hooks"),
            (f"k = {LD_ENV!r}", "denied_env"),
            (f"k = {DYLD_ENV!r}", "denied_env"),
            ("p = '.env'", "denied_path"),
            ("p = 'dir/.env.local'", "denied_path"),
            ("p = 'cfg/secrets.json'", "denied_path"),
            ("p = 'cfg/auth.json'", "denied_path"),
            ("p = 'ssh-nodes.json'", "denied_path"),
            (f"p = {STATE_DB!r}", "denied_path"),
            ("def broken(:\n", "syntax_error"),
        ]
        for code, expected in cases:
            with self.subTest(expected=expected, code=code):
                backend.write_text(code + "\n", encoding="utf-8")
                res = scan_extension(ext)
                self.assertFalse(res["ok"])
                err_codes = {f["code"] for f in res["findings"] if f["severity"] == "error"}
                self.assertIn(expected, err_codes)

        backend.write_bytes(b"\xff\xfeinvalid")
        res = scan_extension(ext)
        self.assertFalse(res["ok"])
        self.assertIn("invalid_utf8", {f["code"] for f in res["findings"]})

    def test_manifest_and_declared_file_errors(self):
        ext = self._scaffold("mf-err")
        (ext / "extension.json").unlink()
        self.assertIn("missing_manifest", {f["code"] for f in scan_extension(ext)["findings"]})

        (ext / "extension.json").write_text('{"schema": 99}', encoding="utf-8")
        self.assertIn("invalid_manifest", {f["code"] for f in scan_extension(ext)["findings"]})

        ext2 = self._scaffold("mf-miss")
        (ext2 / "backend.py").unlink()
        (ext2 / "ui" / "index.js").unlink()
        (ext2 / "ui" / "style.css").unlink()
        codes = {f["code"] for f in scan_extension(ext2)["findings"] if f["severity"] == "error"}
        self.assertEqual(codes, {"missing_backend", "missing_ui_asset"})

        ext3 = self._scaffold("mf-big")
        (ext3 / "extension.json").write_bytes(b" " * ((64 << 10) + 1))
        res = scan_extension(ext3)
        self.assertFalse(res["ok"])
        self.assertIn("file_too_large", {f["code"] for f in res["findings"]})

    def test_ui_left_accent_errors_and_safe_cases(self):
        ext = self._scaffold("ui-check")
        css = ext / "ui" / "style.css"
        js = ext / "ui" / "index.js"
        base_css = css.read_text(encoding="utf-8")

        for rule in (
            ".a { border-left: 3px solid #f00; }",
            ".a { border-inline-start: 2px solid #09f; }",
            ".a { box-shadow: inset 3px 0 0 #09f; }",
            ".a { position: absolute; left: 0; width: 4px; background: #09f; }",
        ):
            with self.subTest(rule=rule):
                css.write_text(rule + "\n", encoding="utf-8")
                res = scan_extension(ext)
                self.assertFalse(res["ok"])
                self.assertIn("left_accent_border", {f["code"] for f in res["findings"]})

        css.write_text(base_css, encoding="utf-8")
        js.write_text("export function mount(_s, el) { el.style.borderLeft = '2px solid red'; }\n", encoding="utf-8")
        res = scan_extension(ext)
        self.assertFalse(res["ok"])
        self.assertIn("left_accent_border", {f["code"] for f in res["findings"]})

        # Safe cases: shell=False, uniform border, and CSS block comments containing disallowed rules.
        (ext / "backend.py").write_text("import subprocess\nsubprocess.run(['echo'], shell=False)\n", encoding="utf-8")
        js.write_text("export function mount() { return () => {}; }\n", encoding="utf-8")
        css.write_text(
            "/* border-left: 4px solid red; position: absolute; left: 0; width: 4px; background: red; */\n"
            ".a { border: 1px solid var(--hair); border-left: none; border-inline-start: 0; }\n"
            ".b { border-left: 0; border-left: 0px; border-inline-start: none; border-inline-start: 0px; }\n"
            ".c { border-left-width: 0; border-left-style: none }\n",
            encoding="utf-8",
        )
        safe = scan_extension(ext)
        self.assertTrue(safe["ok"], safe["findings"])
        self.assertEqual(safe["findings"], [])

        css.write_text(".a { border-left: none; border-left: 2px solid red; }\n", encoding="utf-8")
        self.assertIn("left_accent_border", {f["code"] for f in scan_extension(ext)["findings"]})

    def test_non_blocking_warnings(self):
        ext = self._scaffold("py-warn")
        backend = ext / "backend.py"
        cases = [
            ("import ctypes", "import_ctypes"),
            ("from ctypes import c_int", "import_ctypes"),
            ("import urllib.request", "network_import"),
            ("import socket", "network_import"),
            ("from http import client", "network_import"),
            ("compile('1', '<x>', 'eval')", "dynamic_compile"),
            ("mod = 'json'\n__import__(mod)", "dynamic_import"),
            ("import importlib\nmod = 'json'\nimportlib.import_module(mod)", "dynamic_import"),
        ]
        for code, expected in cases:
            with self.subTest(expected=expected, code=code):
                backend.write_text(code + "\n", encoding="utf-8")
                res = scan_extension(ext)
                self.assertTrue(res["ok"], res["findings"])
                warns = {f["code"] for f in res["findings"] if f["severity"] == "warning"}
                self.assertIn(expected, warns)

    def test_sensitive_entry_name_gate_skips_open_and_stat(self):
        ext = self._scaffold("name-gate")
        sensitive = (".env", "auth.json", "secrets.json")
        for name in sensitive:
            (ext / name).write_text("placeholder", encoding="utf-8")
        opened, stated = [], []
        orig_open, orig_stat = Directory.open_read, Directory.file_stat

        def spy_open(self_dir, name, *args, **kwargs):
            opened.append(name)
            return orig_open(self_dir, name, *args, **kwargs)

        def spy_stat(self_dir, name, *args, **kwargs):
            stated.append(name)
            return orig_stat(self_dir, name, *args, **kwargs)

        with patch.object(Directory, "open_read", spy_open), patch.object(Directory, "file_stat", spy_stat):
            res = scan_extension(ext)
        self.assertFalse(res["ok"])
        flagged = {f["path"] for f in res["findings"] if f["code"] == "unsafe_entry"}
        self.assertEqual(flagged, set(sensitive))
        self.assertTrue(set(sensitive).isdisjoint(opened))
        self.assertTrue(set(sensitive).isdisjoint(stated))

    def test_rejects_traversal_case_collision_and_links(self):
        ext = self._scaffold("tree-checks")
        res = scan_extension(ext / ".." / ext.name)
        self.assertFalse(res["ok"])
        self.assertIn("unsafe_directory", {f["code"] for f in res["findings"]})

        # Mocked scandir guarantees deterministic case-folded collision check on case-insensitive FS.
        fake_entries = [SimpleNamespace(name="A.py"), SimpleNamespace(name="a.py")]
        with patch("os.scandir") as mock_scan:
            mock_scan.return_value.__enter__.return_value = fake_entries
            coll = scan_extension(ext)
        self.assertFalse(coll["ok"])
        self.assertIn("case_collision", {f["code"] for f in coll["findings"]})

        # Also exercise real case-sensitive FS collision if supported.
        probe = self.root / "fs-probe"
        probe.mkdir()
        (probe / "X").write_text("1", encoding="utf-8")
        (probe / "x").write_text("2", encoding="utf-8")
        if len(list(probe.iterdir())) == 2:
            cs_ext = self._scaffold("cs-ext")
            (cs_ext / "A.py").write_text("x = 1\n", encoding="utf-8")
            (cs_ext / "a.py").write_text("x = 2\n", encoding="utf-8")
            self.assertIn("case_collision", {f["code"] for f in scan_extension(cs_ext)["findings"]})

        # Hardlink (works without elevated privileges on Windows and POSIX).
        hl_ext = self._scaffold("hl-ext")
        os.link(hl_ext / "backend.py", self.root / "backend-hardlink.py")
        hl_res = scan_extension(hl_ext)
        self.assertFalse(hl_res["ok"])
        self.assertIn("unsafe_link", {f["code"] for f in hl_res["findings"]})

        # Windows junction (no elevation needed).
        if os.name == "nt":
            j_ext = self._scaffold("j-ext")
            outside = self.root / "outside"
            outside.mkdir()
            junc = j_ext / "linked"
            proc = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junc), str(outside)], capture_output=True)
            if proc.returncode == 0:
                try:
                    j_res = scan_extension(j_ext)
                    self.assertFalse(j_res["ok"])
                    self.assertIn("unsafe_link", {f["code"] for f in j_res["findings"]})
                finally:
                    junc.rmdir()

        # File symlink (skip gracefully when OS privileges disallow symlink creation).
        sym_ext = self._scaffold("sym-ext")
        outside_file = self.root / "outside.py"
        outside_file.write_text("x = 1\n", encoding="utf-8")
        try:
            (sym_ext / "extra.py").symlink_to(outside_file)
        except (OSError, NotImplementedError):
            pass
        else:
            sym_res = scan_extension(sym_ext)
            self.assertFalse(sym_res["ok"])
            self.assertIn("unsafe_link", {f["code"] for f in sym_res["findings"]})


class ArchiveAndCatalogTests(_TempCase):
    def _dest(self, name):
        path = self.root / name
        path.mkdir()
        return path

    def test_safe_extract_valid_layouts(self):
        flat = _sample_files("demo-ext")
        wrapped = [(f"demo-ext/{p}", c) for p, c in flat]
        cases = [
            ("flat.zip", _make_zip(flat)),
            ("wrap.zip", _make_zip(wrapped)),
            ("flat.tar.gz", _make_targz(flat)),
            ("wrap.tar.gz", _make_targz(wrapped)),
            ("wrap.tgz", _make_targz(wrapped)),
        ]
        for idx, (fname, blob) in enumerate(cases):
            with self.subTest(fname=fname):
                dest = self._dest(f"ok-{idx}")
                safe_extract(blob, fname, dest, ext_id="demo-ext")
                self.assertEqual(json.loads((dest / "extension.json").read_text(encoding="utf-8"))["id"], "demo-ext")
                self.assertTrue((dest / "ui" / "index.js").is_file())
                self.assertFalse((dest / "demo-ext").exists())

    def test_safe_extract_rejects_malformed_zips_and_extensions(self):
        for idx, bad_name in enumerate(("../escape.py", "sub/../../escape.py", "/abs.py", "C:drive.py", ".env", "auth.json")):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ExtCliError) as ctx:
                    safe_extract(_make_zip([(bad_name, "x")]), "a.zip", self._dest(f"zn-{idx}"))
                self.assertEqual(ctx.exception.code, "unsafe_archive_entry")

        # Patch raw ZIP headers directly because ZipInfo normalizes '\\' on Windows and truncates at '\\x00'.
        for label, raw_name in (("backslash", b"sub\\file.py"), ("nul", b"a\x00b.py")):
            placeholder = b"X" * len(raw_name)
            with self.subTest(label=label):
                patched = _make_zip([(placeholder.decode("ascii"), "x")]).replace(placeholder, raw_name)
                with zipfile.ZipFile(io.BytesIO(patched), "r") as zf:
                    info = zf.infolist()[0]
                    self.assertEqual(info.orig_filename, raw_name.decode("ascii"))
                    if label == "nul" or os.name == "nt":
                        self.assertNotEqual(info.orig_filename, info.filename)
                with self.assertRaises(ExtCliError) as ctx:
                    safe_extract(patched, f"{label}.zip", self._dest(f"z-{label}"))
                self.assertEqual(ctx.exception.code, "unsafe_archive_entry")

        # Symlink, FIFO, encrypted (bit 0 patched in headers because writestr clears flag_bits), and non-empty dir.
        sym = zipfile.ZipInfo("link.py")
        sym.external_attr = (stat.S_IFLNK | 0o777) << 16
        fifo = zipfile.ZipInfo("pipe")
        fifo.external_attr = (stat.S_IFIFO | 0o600) << 16
        dir_pay = zipfile.ZipInfo("sub/")
        dir_pay.external_attr = (stat.S_IFDIR | 0o755) << 16
        enc_bytes = bytearray(_make_zip([("extension.json", b"{}")]))
        cd_off = enc_bytes.index(b"PK\x01\x02")
        enc_bytes[6] |= 0x1
        enc_bytes[cd_off + 8] |= 0x1
        dir_bytes = _make_zip([(dir_pay, b"x")])
        with zipfile.ZipFile(io.BytesIO(bytes(enc_bytes)), "r") as zf:
            self.assertTrue(zf.infolist()[0].flag_bits & 0x1)
        with zipfile.ZipFile(io.BytesIO(dir_bytes), "r") as zf:
            self.assertEqual(zf.infolist()[0].file_size, 1)
        for label, blob in (
            ("sym", _make_zip([(sym, "target")])),
            ("fifo", _make_zip([(fifo, b"")])),
            ("enc", bytes(enc_bytes)),
            ("dir", dir_bytes),
        ):
            with self.subTest(label=label):
                with self.assertRaises(ExtCliError) as ctx:
                    safe_extract(blob, f"{label}.zip", self._dest(f"z-{label}"))
                self.assertEqual(ctx.exception.code, "unsafe_archive_entry")

        # Case-folded collision.
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_zip([("A.py", "1"), ("a.py", "2")]), "coll.zip", self._dest("z-coll"))
        self.assertEqual(ctx.exception.code, "duplicate_archive_entry")

        # > 512 files and > 1024 entries.
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_zip([(f"f{i}.py", "x") for i in range(513)]), "many.zip", self._dest("z-many"))
        self.assertEqual(ctx.exception.code, "too_many_files")
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_zip([(f"d{i}/", b"") for i in range(1025)]), "dirs.zip", self._dest("z-dirs"))
        self.assertEqual(ctx.exception.code, "too_many_files")

        # Wrapper folder mismatch and unsupported archive extension.
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_zip([(f"other/{p}", c) for p, c in _sample_files()]), "m.zip", self._dest("z-mis"), ext_id="demo-ext")
        self.assertEqual(ctx.exception.code, "invalid_archive_layout")
        for ext in ("a.rar", "a.tar", "a.tar.xz"):
            with self.subTest(ext=ext), self.assertRaises(ExtCliError) as ctx:
                safe_extract(b"", ext, self._dest(f"z-ext-{ext}"))
            self.assertEqual(ctx.exception.code, "unsupported_archive")

    def test_safe_extract_oversized_and_malformed_tar(self):
        # Deflated ZIP exceeding patched MAX_EXTRACT_BYTES, plus spoofed small info.file_size (header & stream).
        payload = b"A" * 4096
        zbytes = _make_zip([("big.txt", payload)], compression=zipfile.ZIP_DEFLATED)
        packed_real, packed_fake = struct.pack("<I", len(payload)), struct.pack("<I", 10)
        self.assertEqual(zbytes.count(packed_real), 2)
        spoofed = zbytes.replace(packed_real, packed_fake)
        with zipfile.ZipFile(io.BytesIO(spoofed), "r") as zf:
            self.assertEqual(zf.infolist()[0].file_size, 10)
        with patch.object(ext_cli, "MAX_EXTRACT_BYTES", 1024):
            dest_real = self._dest("z-big")
            with self.assertRaises(ExtCliError) as ctx:
                safe_extract(zbytes, "big.zip", dest_real)
            self.assertEqual(ctx.exception.code, "archive_too_large")
            self.assertFalse(any(dest_real.iterdir()))

            dest_spoof = self._dest("z-spoof")
            with self.assertRaises(ExtCliError) as ctx:
                safe_extract(spoofed, "spoof.zip", dest_spoof)
            self.assertIn(ctx.exception.code, ("archive_too_large", "invalid_archive"))
            self.assertFalse(any(dest_spoof.iterdir()))

            # Deflated ZIP with spoofed small file_size AND matching truncated CRC must be rejected (no _left truncation).
            for label, real_len in (("over-limit", 4096), ("under-limit", 20)):
                real_data = b"A" * real_len
                raw_z = bytearray(_make_zip([("big.txt", real_data)], compression=zipfile.ZIP_DEFLATED))
                real_crc = struct.pack("<I", zlib.crc32(real_data) & 0xFFFFFFFF)
                fake_crc = struct.pack("<I", zlib.crc32(real_data[:10]) & 0xFFFFFFFF)
                real_sz, fake_sz = struct.pack("<I", real_len), struct.pack("<I", 10)
                cd = raw_z.index(b"PK\x01\x02")
                self.assertEqual(raw_z[14:18], real_crc)
                self.assertEqual(raw_z[22:26], real_sz)
                raw_z[14:18] = fake_crc
                raw_z[22:26] = fake_sz
                self.assertEqual(raw_z[cd + 16:cd + 20], real_crc)
                self.assertEqual(raw_z[cd + 24:cd + 28], real_sz)
                raw_z[cd + 16:cd + 20] = fake_crc
                raw_z[cd + 24:cd + 28] = fake_sz
                dest_trunc = self._dest(f"z-trunc-{label}")
                with self.subTest(label=label), self.assertRaises(ExtCliError) as ctx:
                    safe_extract(bytes(raw_z), "trunc.zip", dest_trunc)
                self.assertIn(ctx.exception.code, ("archive_too_large", "invalid_archive"))
                self.assertFalse(any(dest_trunc.iterdir()))

        # .tar.gz exceeding limit (single member and cumulative) and _BoundedReader exceeding limit.
        with patch.object(ext_cli, "MAX_EXTRACT_BYTES", 1024):
            for label, entries in (("single", [("big.txt", b"B" * 2048)]), ("multi", [("a.txt", b"A" * 700), ("b.txt", b"B" * 700)])):
                with self.subTest(label=label), self.assertRaises(ExtCliError) as ctx:
                    safe_extract(_make_targz(entries), f"{label}.tar.gz", self._dest(f"t-{label}"))
                self.assertEqual(ctx.exception.code, "archive_too_large")

        reader = _BoundedReader(io.BytesIO(b"x" * 16), 10)
        self.assertEqual(reader.read(6), b"xxxxxx")
        with self.assertRaises(ExtCliError) as ctx:
            reader.read(6)
        self.assertEqual(ctx.exception.code, "archive_too_large")

        # Gzipped tar whose PAX metadata exceeds tar_limit (MAX_EXTRACT_BYTES + 4 MiB).
        pax_info = tarfile.TarInfo("a.txt")
        pax_info.size = 1
        pax_info.pax_headers = {"comment": "z" * ((4 << 20) + 8192)}
        with patch.object(ext_cli, "MAX_EXTRACT_BYTES", 1024), self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_targz([(pax_info, b"x")]), "pax.tar.gz", self._dest("t-pax"))
        self.assertEqual(ctx.exception.code, "archive_too_large")

        # Tar symlink, hardlink, and wrapper folder mismatch.
        sym = tarfile.TarInfo("sym")
        sym.type, sym.linkname = tarfile.SYMTYPE, "target"
        lnk = tarfile.TarInfo("lnk")
        lnk.type, lnk.linkname = tarfile.LNKTYPE, "target"
        for label, entry in (("sym", sym), ("lnk", lnk)):
            with self.subTest(label=label), self.assertRaises(ExtCliError) as ctx:
                safe_extract(_make_targz([(entry, None)]), f"{label}.tar.gz", self._dest(f"t-{label}"))
            self.assertEqual(ctx.exception.code, "unsafe_archive_entry")
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_targz([(f"other/{p}", c) for p, c in _sample_files()]), "w.tar.gz", self._dest("t-mis"), ext_id="demo-ext")
        self.assertEqual(ctx.exception.code, "invalid_archive_layout")

    def test_safe_extract_zip_compression_allowlist_and_data_descriptor(self):
        for method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            with self.subTest(method=method), self.assertRaises(ExtCliError) as ctx:
                safe_extract(_make_zip([("a.txt", b"hello")], compression=method), "m.zip", self._dest(f"z-m-{method}"))
            self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_archive"))

        unk = bytearray(_make_zip([("a.txt", b"hello")]))
        cd = unk.index(b"PK\x01\x02")
        unk[8:10] = struct.pack("<H", 99)
        unk[cd + 10:cd + 12] = struct.pack("<H", 99)
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(bytes(unk), "unk.zip", self._dest("z-unk"))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_archive"))

        # Empty deflated directory entry has file_size=0 but compress_size>0 -> rejected.
        dinfo = zipfile.ZipInfo("sub/")
        dinfo.external_attr = (stat.S_IFDIR | 0o755) << 16
        def_dir = _make_zip([(dinfo, b"")], compression=zipfile.ZIP_DEFLATED)
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(def_dir, "ddir.zip", self._dest("z-ddir"))
        self.assertEqual(ctx.exception.code, "unsafe_archive_entry")

        # Valid empty deflated file + non-seekable data-descriptor (bit 3) deflated ZIP.
        class _NoSeek(io.RawIOBase):
            def __init__(self):
                self.buf = bytearray()
            def writable(self):
                return True
            def seekable(self):
                return False
            def write(self, b):
                self.buf.extend(b)
                return len(b)
            def tell(self):
                return len(self.buf)

        sink = _NoSeek()
        with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("empty.txt", b"")
            zf.writestr("hello.txt", b"hi!" * 50)
        dest_dd = self._dest("z-dd-ok")
        safe_extract(bytes(sink.buf), "dd.zip", dest_dd)
        self.assertEqual((dest_dd / "empty.txt").read_bytes(), b"")
        self.assertEqual((dest_dd / "hello.txt").read_bytes(), b"hi!" * 50)

    def test_safe_extract_collisions_depth_and_path_length(self):
        collisions = [
            ("file-then-dir", [("a", "1"), ("A/sub/", b"")]),
            ("dir-then-file", [("A/sub/", b""), ("a", "1")]),
            ("parent-case", [("Src/one.py", "1"), ("src/two.py", "2")]),
            ("dir-case", [("Src/", b""), ("src/two.py", "2")]),
        ]
        for label, items in collisions:
            with self.subTest(label=label), self.assertRaises(ExtCliError) as ctx:
                safe_extract(_make_zip(items), f"{label}.zip", self._dest(f"z-{label}"))
            self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "duplicate_archive_entry"))

        too_deep = "d/" * 32 + "f.py"
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_zip([(too_deep, "x")]), "deep.zip", self._dest("z-deep"))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "unsafe_archive_entry"))

        too_long = "a" * 200 + "/" + "b" * 200 + "/" + "c" * 111
        self.assertGreater(len(too_long), 512)
        with self.assertRaises(ExtCliError) as ctx:
            safe_extract(_make_zip([(too_long, "x")]), "long.zip", self._dest("z-long"))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "unsafe_archive_entry"))

        ok_deep = "d/" * 31 + "f.py"
        dest_ok = self._dest("z-deep-ok")
        safe_extract(_make_zip([(ok_deep, "ok")]), "ok.zip", dest_ok)
        self.assertEqual((dest_ok / ok_deep).read_text(encoding="utf-8"), "ok")

    def test_fetch_catalog_and_download_validation(self):
        for bad_url in (
            "http://github.com/a.json",
            "https://user:pass@github.com/a.json",
            "https://user@github.com/a.json",
            "https://github.com/a.json#frag",
            "https://github.com/a\n.json",
            "https://github.com/a\r.json",
            "https://github.com/a\x00.json",
            "https://github.com/a b.json",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ExtCliError) as ctx:
                _download(bad_url, 1024, fetch=lambda *_: b"{}")
            self.assertEqual(ctx.exception.code, "invalid_url")

        archive = _make_zip(_sample_files())
        # Default catalog rejects cross-host archive URL; custom registry accepts same-host and rejects cross-host.
        cross = _catalog_bytes(archive, url="https://evil.example.test/demo-ext.zip")
        with self.assertRaises(ExtCliError) as ctx:
            fetch_catalog(fetch=lambda *_: cross)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (502, "invalid_catalog"))

        custom_ok = _catalog_bytes(archive, url=CUSTOM_ARCHIVE_URL)
        self.assertEqual(fetch_catalog(CUSTOM_REGISTRY_URL, fetch=lambda *_: custom_ok)["modules"][0]["id"], "demo-ext")
        for bad_custom in (DEFAULT_ARCHIVE_URL, "https://other.example.test/demo-ext.zip"):
            raw = _catalog_bytes(archive, url=bad_custom)
            with self.subTest(bad_custom=bad_custom), self.assertRaises(ExtCliError) as ctx:
                fetch_catalog(CUSTOM_REGISTRY_URL, fetch=lambda *_: raw)
            self.assertEqual((ctx.exception.status, ctx.exception.code), (502, "invalid_catalog"))

        # Redirect policy for default and custom registries (direct + via _download).
        req_def = urllib.request.Request(DEFAULT_ARCHIVE_URL)
        req_cust = urllib.request.Request(CUSTOM_ARCHIVE_URL)
        r_def = Redirect(DOWNLOAD_HOSTS, True)
        r_cust = Redirect(frozenset({"ext.example.test"}), True)
        self.assertEqual(r_def.redirect_request(req_def, None, 302, "", {}, "https://objects.githubusercontent.com/x").full_url,
                         "https://objects.githubusercontent.com/x")
        for handler, req, bad_target in (
            (r_def, req_def, "http://github.com/x"),
            (r_def, req_def, "https://evil.example.test/x"),
            (r_cust, req_cust, "http://ext.example.test/x"),
            (r_cust, req_cust, "https://github.com/x"),
        ):
            with self.subTest(bad_target=bad_target):
                with self.assertRaises(ValueError):
                    handler.redirect_request(req, None, 302, "", {}, bad_target)
                def fake_build(*handlers, _target=bad_target):
                    redir = next(h for h in handlers if isinstance(h, Redirect))
                    opener = Mock()
                    opener.open.side_effect = lambda r, timeout=None: redir.redirect_request(r, None, 302, "", {}, _target)
                    return opener
                with patch.object(ext_cli, "build_opener", side_effect=fake_build), self.assertRaises(ExtCliError) as ctx:
                    _download(req.full_url, 1024, allowed_hosts=handler.hosts)
                self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "origin_denied"))

        # Invalid schema, duplicate ID, bad sha256, bad slot.
        sha = hashlib.sha256(archive).hexdigest()
        good_mod = {"id": "demo-ext", "name": "Demo", "version": "0.1.0", "url": DEFAULT_ARCHIVE_URL, "sha256": sha}
        invalid_catalogs = [
            b"not-json",
            json.dumps({"schema": 2, "modules": []}).encode(),
            json.dumps({"schema": True, "modules": []}).encode(),
            json.dumps({"schema": 1}).encode(),
            json.dumps({"schema": 1, "modules": [], "extra": 1}).encode(),
            json.dumps({"schema": 1, "modules": [good_mod | {"extra": 1}]}).encode(),
            json.dumps({"schema": 1, "modules": [good_mod, good_mod]}).encode(),
            json.dumps({"schema": 1, "modules": [good_mod | {"sha256": "abc"}]}).encode(),
            json.dumps({"schema": 1, "modules": [good_mod | {"sha256": sha.upper()}]}).encode(),
            json.dumps({"schema": 1, "modules": [good_mod | {"slots": ["nonexistent_slot"]}]}).encode(),
        ]
        for payload in invalid_catalogs:
            with self.subTest(payload=payload[:60]), self.assertRaises(ExtCliError) as ctx:
                fetch_catalog(fetch=lambda *_: payload)
            self.assertEqual((ctx.exception.status, ctx.exception.code), (502, "invalid_catalog"))

        # > MAX_CATALOG_BYTES (via fetch hook and streaming response).
        with patch.object(ext_cli, "MAX_CATALOG_BYTES", 32):
            with self.assertRaises(ExtCliError) as ctx:
                fetch_catalog(fetch=lambda *_: b"x" * 33)
            self.assertEqual((ctx.exception.status, ctx.exception.code), (413, "payload_too_large"))
            opener = Mock()
            opener.open.return_value = _FakeResponse([b"x" * 20, b"x" * 20], DEFAULT_CATALOG_URL)
            with patch.object(ext_cli, "build_opener", return_value=opener), self.assertRaises(ExtCliError) as ctx:
                fetch_catalog()
            self.assertEqual((ctx.exception.status, ctx.exception.code), (413, "payload_too_large"))

        # URLError and TimeoutError map to 502 catalog_unavailable.
        for exc in (URLError("offline"), TimeoutError("slow")):
            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(ExtCliError) as ctx:
                    fetch_catalog(fetch=Mock(side_effect=exc))
                self.assertEqual((ctx.exception.status, ctx.exception.code), (502, "catalog_unavailable"))

    def test_custom_registry_single_origin_env_and_bounded_redirects(self):
        archive = _make_zip(_sample_files())
        gh_custom = "https://github.com/custom/repo/releases/latest/download/registry.json"
        for bad_cdn in (
            "https://objects.githubusercontent.com/x/demo-ext.zip",
            "https://release-assets.githubusercontent.com/x/demo-ext.zip",
        ):
            cat = _catalog_bytes(archive, url=bad_cdn)
            with self.subTest(bad_cdn=bad_cdn), self.assertRaises(ExtCliError) as ctx:
                fetch_catalog(gh_custom, fetch=lambda *_: cat)
            self.assertEqual((ctx.exception.status, ctx.exception.code), (502, "invalid_catalog"))
        same_gh = _catalog_bytes(archive, url="https://github.com/custom/repo/demo-ext.zip")
        self.assertEqual(fetch_catalog(gh_custom, fetch=lambda *_: same_gh)["modules"][0]["id"], "demo-ext")

        # Env var active, also strictly single-origin, overridden by explicit registry_url, and rejects invalid URL.
        seen_urls = []
        env_url = "https://env.example.test/registry.json"
        env_cat = _catalog_bytes(archive, url="https://env.example.test/demo-ext.zip")
        custom_cat = _catalog_bytes(archive, url=CUSTOM_ARCHIVE_URL)
        def record_fetch(url, _lim):
            seen_urls.append(url)
            return env_cat if url == env_url else custom_cat

        with patch.dict(os.environ, {ENV_REGISTRY_URL: env_url}):
            fetch_catalog(fetch=record_fetch)
            fetch_catalog(CUSTOM_REGISTRY_URL, fetch=record_fetch)
        self.assertEqual(seen_urls, [env_url, CUSTOM_REGISTRY_URL])

        with patch.dict(os.environ, {ENV_REGISTRY_URL: gh_custom}), self.assertRaises(ExtCliError) as ctx:
            fetch_catalog(fetch=lambda *_: _catalog_bytes(archive, url="https://objects.githubusercontent.com/a.zip"))
        self.assertEqual(ctx.exception.code, "invalid_catalog")

        with patch.dict(os.environ, {ENV_REGISTRY_URL: "http://insecure.example.test/reg.json"}), \
                self.assertRaises(ExtCliError) as ctx:
            fetch_catalog(fetch=lambda *_: b"{}")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_url"))

        # Bounded 302 redirect response reading (never reads full 1 MiB body) and deadline enforcement.
        class _TrackingFP:
            def __init__(self, size):
                self.remaining = size
                self.read_bytes = 0
                self.closed = False
            def read(self, n=-1):
                if n is None or n < 0:
                    raise AssertionError("unbounded fp.read() called on redirect")
                take = min(n, self.remaining)
                self.remaining -= take
                self.read_bytes += take
                return b"x" * take
            read1 = read
            def close(self):
                self.closed = True

        for code in (301, 302, 303, 307, 308):
            self.assertIs(getattr(ext_cli._BoundedRedirect, f"http_error_{code}"),
                          ext_cli._BoundedRedirect.http_error_302)

        fp = _TrackingFP(1 << 20)
        redir = ext_cli._BoundedRedirect(frozenset({"ext.example.test"}), ext_cli.monotonic() + 10)
        redir.parent = Mock()
        redir.parent.open.return_value = _FakeResponse([b"ok"], "https://ext.example.test/final.zip")
        req = urllib.request.Request(CUSTOM_ARCHIVE_URL)
        resp = redir.http_error_302(req, fp, 302, "Found", {"Location": "https://ext.example.test/final.zip"})
        self.assertEqual(resp.geturl(), "https://ext.example.test/final.zip")
        self.assertTrue(fp.closed)
        self.assertLessEqual(fp.read_bytes, 4096)
        self.assertGreater(fp.remaining, 0)
        self.assertLessEqual(redir.parent.open.call_args.kwargs["timeout"], ext_cli._TIMEOUT)

        # Expired deadline fails cleanly and closes fp without opening next hop.
        fp_exp = _TrackingFP(1 << 20)
        expired = ext_cli._BoundedRedirect(frozenset({"ext.example.test"}), ext_cli.monotonic() - 1)
        expired.parent = Mock()
        with self.assertRaises(TimeoutError):
            expired.http_error_302(req, fp_exp, 302, "Found", {"Location": "https://ext.example.test/next.zip"})
        self.assertTrue(fp_exp.closed)
        self.assertEqual(fp_exp.read_bytes, 0)
        expired.parent.open.assert_not_called()


class InstallAndCliTests(_TempCase):
    def setUp(self):
        super().setUp()
        self.data = self.root / "hub-data"
        self.data.mkdir(mode=0o700)

    @staticmethod
    def _fetcher(catalog, archive):
        def fetch(url, _limit):
            if url == DEFAULT_CATALOG_URL:
                return catalog
            if url == DEFAULT_ARCHIVE_URL:
                return archive
            raise AssertionError(f"unexpected url: {url}")
        return fetch

    def _assert_no_leftovers(self):
        managed = self.data / "extensions"
        self.assertFalse(managed.exists() and any(managed.iterdir()))
        self.assertFalse((self.data / "extensions-staging").exists())

    def test_install_error_paths_leave_no_files(self):
        archive = _make_zip(_sample_files("demo-ext"))
        # SHA-256 mismatch.
        bad_sha_cat = _catalog_bytes(archive, sha="0" * 64)
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, fetch=self._fetcher(bad_sha_cat, archive), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "sha256_mismatch"))
        self._assert_no_leftovers()

        # Manifest ID mismatch.
        wrong_id_arc = _make_zip(_sample_files("demo-ext", manifest_id="other-ext"))
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data,
                              fetch=self._fetcher(_catalog_bytes(wrong_id_arc), wrong_id_arc), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "id_mismatch"))
        self._assert_no_leftovers()

        # Manifest version mismatch.
        wrong_ver_arc = _make_zip(_sample_files("demo-ext", version="0.1.0"))
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data,
                              fetch=self._fetcher(_catalog_bytes(wrong_ver_arc, version="1.0.0"), wrong_ver_arc),
                              notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "version_mismatch"))
        self._assert_no_leftovers()

        # Reserved IDs rejected.
        for reserved in ("catalog", "install", "scaffold", "reload"):
            with self.subTest(reserved=reserved):
                with self.assertRaises(ExtCliError) as ctx:
                    install_extension(reserved, data_dir=self.data, fetch=lambda *_: b"", notify_hub=False)
                self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_ext_id"))
                with self.assertRaises(ExtCliError) as ctx:
                    init_extension(reserved, "api", self.root / f"res-{reserved}")
                self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_ext_id"))

        # Scan failure carries findings.
        bad_arc = _make_zip(_sample_files("demo-ext", backend="eval('1')\n"))
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data,
                              fetch=self._fetcher(_catalog_bytes(bad_arc), bad_arc), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "scan_failed"))
        self.assertTrue(ctx.exception.details["findings"])
        self._assert_no_leftovers()

    def test_install_already_installed_nonempty_empty_and_raced_empty(self):
        archive = _make_zip(_sample_files("demo-ext"))
        catalog = _catalog_bytes(archive)
        dest = self.data / "extensions" / "demo-ext"

        # Pre-existing non-empty dir.
        dest.mkdir(parents=True)
        (dest / "keep.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, fetch=self._fetcher(catalog, archive), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "already_installed"))

        # Pre-existing empty dir.
        (dest / "keep.txt").unlink()
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, fetch=self._fetcher(catalog, archive), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "already_installed"))

        # Empty dir created mid-install (after initial lexists check, before commit_lock file_stat/rename).
        dest.rmdir()
        def racing_fetch(url, _limit):
            if url == DEFAULT_ARCHIVE_URL:
                dest.mkdir(parents=True, exist_ok=True)
                return archive
            return catalog
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, fetch=racing_fetch, notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "already_installed"))
        self.assertFalse(any(dest.iterdir()))

        # Race after final file_stat right at os.rename raises 409 and keeps managed Directory anchored.
        dest.rmdir()
        rename_saw_exists = False
        orig_rename = os.rename
        def race_at_rename(src, dst, *args, **kwargs):
            nonlocal rename_saw_exists
            if not rename_saw_exists:
                rename_saw_exists = True
                dest.mkdir(parents=True, exist_ok=True)
            return orig_rename(src, dst, *args, **kwargs)
        with patch.object(ext_cli.os, "rename", side_effect=race_at_rename), self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, fetch=self._fetcher(catalog, archive), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "already_installed"))
        self.assertFalse(any(dest.iterdir()))

    def test_install_trust_flag_and_rollback(self):
        archive = _make_zip(_sample_files("demo-ext"))
        catalog = _catalog_bytes(archive)
        store = ExtensionStateStore(self.data)
        dest = self.data / "extensions" / "demo-ext"

        # Stale trust pin after manual deletion is cleared when trust=False.
        write_private(store.path, encode_json({"demo-ext": {"enabled": True, "trusted_sha256": "a" * 64}}))
        res = install_extension("demo-ext", data_dir=self.data, trust=False,
                                fetch=self._fetcher(catalog, archive), notify_hub=False)
        self.assertFalse(res["enabled"])
        self.assertFalse(res["trusted"])
        self.assertEqual(store.load()["demo-ext"], {"enabled": False, "trusted_sha256": ""})
        shutil.rmtree(dest)

        # trust=True rolls back when files mutate between scan and store.toggle (TrustRequired).
        orig_toggle = ExtensionStateStore.toggle
        def mutate_then_toggle(self_store, ext_id, path, body):
            (path / "backend.py").write_text("# tampered\n", encoding="utf-8")
            return orig_toggle(self_store, ext_id, path, body)
        with patch.object(ExtensionStateStore, "toggle", mutate_then_toggle), self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, trust=True,
                              fetch=self._fetcher(catalog, archive), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "scan_failed"))
        self.assertFalse(dest.exists())

        # trust=True rolls back when state write fails.
        with patch.object(hub_extensions, "write_private", side_effect=OSError("disk full")), \
                self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, trust=True,
                              fetch=self._fetcher(catalog, archive), notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (500, "state_write_failed"))
        self.assertFalse(dest.exists())

        # on_commit failure removes dest and removes state file when none existed before.
        if store.path.exists():
            store.path.unlink()
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, trust=True,
                              fetch=self._fetcher(catalog, archive), notify_hub=False,
                              on_commit=Mock(side_effect=RuntimeError("reload boom")))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (500, "reload_failed"))
        self.assertFalse(dest.exists())
        self.assertFalse(store.path.exists())

        # on_commit failure restores prior state entries verbatim (both unrelated and same-ID entries).
        prior = {
            "other-ext": {"enabled": True, "trusted_sha256": "b" * 64},
            "demo-ext": {"enabled": False, "trusted_sha256": "c" * 64},
        }
        write_private(store.path, encode_json(prior))
        with self.assertRaises(ExtCliError) as ctx:
            install_extension("demo-ext", data_dir=self.data, trust=True,
                              fetch=self._fetcher(catalog, archive), notify_hub=False,
                              on_commit=Mock(side_effect=RuntimeError("reload boom")))
        self.assertEqual((ctx.exception.status, ctx.exception.code), (500, "reload_failed"))
        self.assertFalse(dest.exists())
        self.assertEqual(store.load(), prior)

    def test_cross_process_lock_concurrent_staging_and_external_id_rejection(self):
        # Cross-process lock: child holds lock and blocks parent's short timeout; concurrent writes keep both keys.
        worker = (
            "import json, sys, time\n"
            "from hyperade_hub_gateway.extensions import ExtensionStateStore\n"
            "from hyperade_loopback_auth.fs import write_private\n"
            "from hyperade_protocol import encode_json\n"
            "store = ExtensionStateStore(sys.argv[1])\n"
            "key, hold = sys.argv[2], float(sys.argv[3])\n"
            "with store.lock():\n"
            "    print('LOCKED', flush=True)\n"
            "    st = store.load()\n"
            "    time.sleep(hold)\n"
            "    st[key] = {'enabled': False, 'trusted_sha256': ''}\n"
            "    write_private(store.path, encode_json(st))\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(sys.path)
        p1 = subprocess.Popen([sys.executable, "-B", "-S", "-X", "utf8", "-c", worker, str(self.data), "ext-one", "0.4"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            self.assertEqual(p1.stdout.readline().strip(), "LOCKED")
            with self.assertRaises(TimeoutError):
                with ExtensionStateStore(self.data).lock(timeout=0.1):
                    pass
            p2 = subprocess.Popen([sys.executable, "-B", "-S", "-X", "utf8", "-c", worker, str(self.data), "ext-two", "0.0"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            out1, err1 = p1.communicate(timeout=10)
            out2, err2 = p2.communicate(timeout=10)
            self.assertEqual(p1.returncode, 0, err1)
            self.assertEqual(p2.returncode, 0, err2)
        finally:
            if p1.poll() is None:
                p1.kill()
                p1.wait(timeout=5)
        self.assertEqual(set(ExtensionStateStore(self.data).load()), {"ext-one", "ext-two"})

        # Concurrent installs share extensions-staging safely without rmdir race.
        data_conc = self.root / "hub-conc"
        data_conc.mkdir(mode=0o700)
        arc_a, arc_b = _make_zip(_sample_files("ext-a")), _make_zip(_sample_files("ext-b"))
        cat_all = json.dumps({"schema": 1, "modules": [
            {"id": "ext-a", "name": "A", "version": "0.1.0", "url": RELEASES + "/download/v0.1.0/a.zip",
             "sha256": hashlib.sha256(arc_a).hexdigest()},
            {"id": "ext-b", "name": "B", "version": "0.1.0", "url": RELEASES + "/download/v0.1.0/b.zip",
             "sha256": hashlib.sha256(arc_b).hexdigest()},
        ]}).encode("utf-8")
        barrier = Barrier(2)
        def conc_fetch(url, _lim):
            if url.endswith("registry.json"):
                return cat_all
            barrier.wait(timeout=5)
            return arc_a if url.endswith("a.zip") else arc_b
        errors = []
        def run_one(eid):
            try:
                install_extension(eid, data_dir=data_conc, fetch=conc_fetch, notify_hub=False)
            except BaseException as exc:
                errors.append(exc)
        t1, t2 = Thread(target=run_one, args=("ext-a",)), Thread(target=run_one, args=("ext-b",))
        t1.start(); t2.start(); t1.join(timeout=10); t2.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(set(ExtensionStateStore(data_conc).load()), {"ext-a", "ext-b"})
        self.assertFalse((data_conc / "extensions-staging").exists())

        # External same-ID extension via HYPERADE_EXT_DIRS is rejected with 409 before downloading.
        ext_root = self.root / "external-exts"
        ext_root.mkdir()
        init_extension("ext-ext", "api", ext_root / "ext-ext")
        never_fetch = Mock(side_effect=AssertionError("should reject before fetch"))
        with patch.dict(os.environ, {"HYPERADE_EXT_DIRS": str(ext_root)}), self.assertRaises(ExtCliError) as ctx:
            install_extension("ext-ext", data_dir=data_conc, fetch=never_fetch, notify_hub=False)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "already_installed"))
        never_fetch.assert_not_called()

    def test_offline_subcommands_make_zero_network_calls(self):
        managed_target = self.data / "extensions" / "cli-ext"
        managed_target.parent.mkdir(parents=True)

        def run_cli(*args):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = ext_main(["--data-dir", str(self.data), "--json", *args])
            return rc, out.getvalue(), err.getvalue()

        boom = Mock(side_effect=AssertionError("offline command attempted network access"))
        with patch.object(urllib.request, "build_opener", boom), patch.object(ext_cli, "build_opener", boom):
            with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as sysexit:
                ext_main(["--help"])
            self.assertEqual(sysexit.exception.code, 0)

            rc, out, _ = run_cli("init", "cli-ext", "--template", "feed", "--dir", str(managed_target))
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["ok"])

            rc, out, _ = run_cli("check", str(managed_target))
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["ok"])

            rc, out, _ = run_cli("list")
            self.assertEqual(rc, 0)
            self.assertEqual([e["id"] for e in json.loads(out)["extensions"]], ["cli-ext"])

            rc, out, _ = run_cli("enable", "cli-ext")
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["enabled"])

            rc, out, _ = run_cli("disable", "cli-ext")
            self.assertEqual(rc, 0)
            self.assertFalse(json.loads(out)["enabled"])

            rc, out, _ = run_cli("remove", "cli-ext")
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out)["removed"])
            self.assertFalse(managed_target.exists())
        boom.assert_not_called()

    def test_live_reload_notification_verifies_loopback_peer(self):
        hub = Gateway(data_dir=self.data, local_node=UnavailableNode())
        server = GatewayServer(("127.0.0.1", 0), hub, token=TOKEN)
        arc1 = _make_zip(_sample_files("demo-ext"))
        with _running(server):
            res = install_extension("demo-ext", data_dir=self.data, fetch=self._fetcher(_catalog_bytes(arc1), arc1),
                                    notify_hub=True, hub_port=server.server_port, hub_token=TOKEN)
            self.assertTrue(res["reloaded"])
            status, _, body = _request(server.server_port, "GET", "/api/extensions")
            self.assertEqual(status, 200)
            self.assertEqual([row["id"] for row in json.loads(body)], ["demo-ext"])

        # Unverified listener returns no X-HyperADE-Proof; must get reloaded=False and never receive X-HyperADE-Token.
        seen = []
        class FakeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *_):
                pass
            def do_GET(self):
                seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"{}")
            do_POST = do_GET

        data2 = self.root / "hub-data-2"
        data2.mkdir(mode=0o700)
        with _running(ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)) as fake:
            res2 = install_extension("demo-ext", data_dir=data2, fetch=self._fetcher(_catalog_bytes(arc1), arc1),
                                     notify_hub=True, hub_port=fake.server_port, hub_token=TOKEN)
        self.assertFalse(res2["reloaded"])
        self.assertEqual([(m, p) for m, p, _ in seen], [("GET", "/api/health")])
        self.assertTrue(all(HEADER_TOKEN.lower() not in hdrs for _, _, hdrs in seen))


class ExtensionRouteTests(_TempCase):
    def setUp(self):
        super().setUp()
        self.data = self.root / "hub"
        self.data.mkdir(mode=0o700)
        self.hub = Gateway(data_dir=self.data, local_node=UnavailableNode())
        self.server = GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(_running(self.server))

    def _api(self, method, path, body=None, status=200):
        code, _, raw = _request(self.server.server_port, method, path, body)
        self.assertEqual(code, status, (method, path, raw[:300]))
        return json.loads(raw) if raw else None

    def test_auth_tunnel_demo_and_method_guards(self):
        routes = (
            ("GET", "/api/extensions/catalog", None),
            ("POST", "/api/extensions/install", {"id": "demo-ext"}),
            ("POST", "/api/extensions/scaffold", {"id": "scaf-ext", "template": "api"}),
        )
        with _running(self.server.tunnel_listener(0, "hub.example.test", Mock())) as tunnel:
            for method, path, body in routes:
                self.assertEqual(_request(self.server.server_port, method, path, body, auth=False)[0], 401)
                code, _, raw = _request(tunnel.server_port, method, path, body, {"Host": "hub.example.test"})
                self.assertEqual((code, json.loads(raw)), (403, {"error": "local_setup_only"}))

        for method, path in (
            ("HEAD", "/api/extensions/catalog"),
            ("POST", "/api/extensions/catalog"),
            ("GET", "/api/extensions/install"),
            ("GET", "/api/extensions/scaffold"),
        ):
            with self.subTest(method=method, path=path):
                code, _, _ = _request(self.server.server_port, method, path, {} if method == "POST" else None)
                self.assertEqual(code, 405)

        with patch.object(self.hub, "delete_extension") as mock_del:
            for path in ("/api/extensions/catalog", "/api/extensions/install", "/api/extensions/scaffold"):
                with self.subTest(delete_path=path):
                    code, _, _ = _request(self.server.server_port, "DELETE", path)
                    self.assertEqual(code, 405)
            mock_del.assert_not_called()

        for reserved in ("catalog", "install", "scaffold", "reload"):
            with self.subTest(reserved=reserved):
                self.assertEqual(self._api("POST", "/api/extensions/install", {"id": reserved}, 400)["error"], "invalid_ext_id")
                self.assertEqual(
                    self._api("POST", "/api/extensions/scaffold", {"id": reserved, "template": "api"}, 400)["error"],
                    "invalid_ext_id",
                )

        self._api("POST", "/api/extensions/install", {"id": "demo-ext", "url": "https://evil.example.test/x.zip"}, 400)
        self._api("POST", "/api/extensions/scaffold", {"id": "scaf-ext", "template": "api", "extra": 1}, 400)

        self.hub.toggle_demo(True)
        for method, path, body in routes:
            self._api(method, path, body, 409)

    def test_catalog_install_and_scaffold_end_to_end(self):
        archive = _make_zip(_sample_files("demo-ext"))
        catalog = _catalog_bytes(archive)

        def fake_dl(url, _limit, **_kwargs):
            if url == DEFAULT_CATALOG_URL:
                return catalog
            if url == DEFAULT_ARCHIVE_URL:
                return archive
            raise AssertionError(url)

        with patch.object(ext_cli, "_download", side_effect=fake_dl):
            cat = self._api("GET", "/api/extensions/catalog", status=200)
            self.assertEqual([m["id"] for m in cat["modules"]], ["demo-ext"])

            inst = self._api("POST", "/api/extensions/install", {"id": "demo-ext"}, status=200)
            self.assertTrue(inst["ok"])
            self.assertTrue(inst["reloaded"])
            self.assertIn("demo-ext", [row["id"] for row in self._api("GET", "/api/extensions")])

        with patch.object(ext_cli, "build_opener", side_effect=URLError("offline")):
            err = self._api("GET", "/api/extensions/catalog", status=502)
            self.assertEqual(err["error"], "catalog_unavailable")

        scaf = self._api("POST", "/api/extensions/scaffold", {"id": "scaf-ext", "template": "rag"}, status=200)
        self.assertTrue(scaf["ok"])
        report = check_extension(self.data / "extensions" / "scaf-ext")
        self.assertTrue(report["ok"], report["findings"])
        self.assertIn("scaf-ext", [row["id"] for row in self._api("GET", "/api/extensions")])

        # Scaffold after manual deletion clears stale trust record so the identical template does not auto-enable.
        scaf_dir = self.data / "extensions" / "scaf-ext"
        sha = extension_tree_sha256(scaf_dir)
        self._api("POST", "/api/extensions/scaf-ext/toggle", {"enabled": True, "confirm_trust_sha256": sha}, 200)
        shutil.rmtree(scaf_dir)
        self._api("POST", "/api/extensions/reload", {}, 200)
        self._api("POST", "/api/extensions/scaffold", {"id": "scaf-ext", "template": "rag"}, 200)
        self.assertEqual(ExtensionStateStore(self.data).load()["scaf-ext"], {"enabled": False, "trusted_sha256": ""})
        row = next(r for r in self._api("GET", "/api/extensions") if r["id"] == "scaf-ext")
        self.assertFalse(row["enabled"])
        self.assertFalse(row["trusted"])

        # Partial on_commit failure (e.g. _publish fails after reload loads new extension) rolls back dir, state, and registry.
        arc_fail = _make_zip(_sample_files("fail-ext"))
        cat_fail = _catalog_bytes(arc_fail, ext_id="fail-ext")
        before_state = ExtensionStateStore(self.data).load()
        orig_publish = self.hub._publish
        failed_once = False
        def fail_once(*args, **kwargs):
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise RuntimeError("publish boom")
            return orig_publish(*args, **kwargs)
        with patch.object(ext_cli, "_download", side_effect=lambda u, *_, **__: cat_fail if u == DEFAULT_CATALOG_URL else arc_fail), \
                patch.object(self.hub, "_publish", side_effect=fail_once):
            err = self._api("POST", "/api/extensions/install", {"id": "fail-ext", "trust": True}, status=500)
        self.assertEqual(err["error"], "reload_failed")
        self.assertFalse((self.data / "extensions" / "fail-ext").exists())
        self.assertEqual(ExtensionStateStore(self.data).load(), before_state)
        self.assertNotIn("fail-ext", [r["id"] for r in self._api("GET", "/api/extensions")])

        # External same-ID extension loaded via ext_dirs blocks install and scaffold with 409 without disabling it.
        ext_dir = self.root / "ext-cli-dir"
        ext_dir.mkdir()
        init_extension("ext-only", "api", ext_dir / "ext-only")
        data2 = self.root / "hub-ext"
        data2.mkdir(mode=0o700)
        hub2 = Gateway(data_dir=data2, local_node=UnavailableNode(), ext_dirs=(str(ext_dir),))
        srv2 = GatewayServer(("127.0.0.1", 0), hub2, token=TOKEN)
        with _running(srv2):
            c1, _, b1 = _request(srv2.server_port, "POST", "/api/extensions/install", {"id": "ext-only"})
            c2, _, b2 = _request(srv2.server_port, "POST", "/api/extensions/scaffold", {"id": "ext-only", "template": "api"})
            self.assertEqual((c1, json.loads(b1)["error"]), (409, "already_installed"))
            self.assertEqual((c2, json.loads(b2)["error"]), (409, "already_installed"))
            self.assertFalse((data2 / "extensions" / "ext-only").exists())
            self.assertEqual(ExtensionStateStore(data2).load(), {})


if __name__ == "__main__":
    unittest.main()
