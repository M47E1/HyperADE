import ctypes
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hyperade_artifact_sandbox import (
    ArtifactMissing, ArtifactStore, HTML_CSP, SVG_CSP, redact_markdown, verify_proxy_headers,
)
from hyperade_artifact_sandbox.policy import MAX_BYTES, sensitive_segment


def short_path(path):
    get_short = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    get_short.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
    get_short.restype = ctypes.c_uint32
    buf = ctypes.create_unicode_buffer(32768)
    count = get_short(str(path), buf, len(buf))
    if not 0 < count < len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return Path(buf.value)


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        # Use a project artifact directory so normal downloads are not in system TEMP.
        fixture = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(fixture.cleanup)
        self.fixture = Path(fixture.name).resolve()
        self.root = self.fixture / "reports"
        self.root.mkdir()
        self.store = ArtifactStore([self.root], node_id="node-a")

    def write(self, name, data=b"evidence"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_valid_kinds_and_headers(self):
        for name, expected, caps in (
            ("photo.png", "img", None), ("chart.svg", "img", SVG_CSP),
            ("page.html", "html", HTML_CSP), ("Résumé.pdf", "file", None),
            ("explanation.md", "file", None),
        ):
            with self.subTest(name=name):
                path = self.write(name)
                kind, url, token = self.store.mint(path)
                self.assertEqual(kind, expected)
                self.assertRegex(token, r"^node-a_[a-f0-9]{32}$")
                self.assertEqual(url, f"/api/nodes/node-a/artifacts/{kind}/{token}")
                data, headers = self.store.read(kind, token)
                self.assertEqual(data, path.read_bytes())
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "private, no-store")
                self.assertEqual(headers.get("Content-Security-Policy"), caps)
                self.assertTrue(verify_proxy_headers(kind, headers.items()))
                if kind == "file":
                    self.assertTrue(headers["Content-Disposition"].startswith("attachment; filename*=UTF-8''"))
                else:
                    self.assertEqual(headers["Content-Disposition"], "inline")
                if name.endswith(".pdf"):
                    self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''R%C3%A9sum%C3%A9.pdf")
                if kind == "html":
                    self.assertEqual(headers["Referrer-Policy"], "no-referrer")

    def test_proxy_rejects_tampering_and_duplicates(self):
        for name, field, modified in (
            ("page.html", "Content-Security-Policy", HTML_CSP + "; connect-src *"),
            ("page.html", "Referrer-Policy", "unsafe-url"),
            ("page.html", "Cache-Control", "public"),
            ("chart.svg", "Content-Security-Policy", HTML_CSP),
            ("photo.png", "Content-Disposition", "attachment"),
            ("report.txt", "Content-Disposition", "attachment; filename*=UTF-8''..%2Fsecret.txt"),
            ("report.txt", "Content-Disposition", "attachment; filename*=UTF-8''x%0D%0A.txt"),
            ("report.txt", "Content-Disposition", "attachment; filename*=UTF-8''safe.txt; filename=bad"),
            ("report.txt", "Content-Type", "text/html; charset=utf-8"),
        ):
            with self.subTest(name=name, field=field, modified=modified):
                kind, _, token = self.store.mint(self.write(name))
                _, headers = self.store.read(kind, token)
                duplicate = list(headers.items()) + [(field.lower(), modified)]
                self.assertFalse(verify_proxy_headers(kind, duplicate))
                original = headers.pop(field)
                self.assertFalse(verify_proxy_headers(kind, headers.items()))
                self.assertNotEqual(original, modified)
                headers[field] = modified
                self.assertFalse(verify_proxy_headers(kind, headers.items()))

    def test_private_paths_and_outside_root(self):
        names = (
            "state_5.sqlite", "state_5.sqlite-wal", "state_5.sqlite.report.txt",
            ".env", ".env.local", ".env.runtime.txt", "secret.key", "cert.pem",
            "loopback.token", "bundle.pfx", "nodes.json", "SETUP.json", ".git/config", ".GIT/readme.txt",
            ".ssh/photo.png", ".gnupg/chart.svg", ".scratch/data.pdf",
            "node_modules/index.html", "receipts/report.json", "queue.db/backlog.csv",
            "app.db-wal/file.txt", "cache.db-shm/photo.jpg", "service.lock/index.htm",
            "notes.sqlite3/data.txt",
        )
        for name in names:
            with self.subTest(name=name):
                with self.assertRaises(ArtifactMissing):
                    self.store.mint(self.write(name))
        outside = self.fixture / "reports-sibling" / "outside.txt"
        outside.parent.mkdir()
        outside.write_text("private", encoding="utf-8")
        with self.assertRaisesRegex(ArtifactMissing, "^Artifact unavailable$"):
            self.store.mint(outside)
        self.assertEqual(self.store.rewrite_markdown(f"[x](<{outside.as_posix()}>)"), "[x](<[local-path]>)")

    def test_database_files_and_disguised_backups_are_private(self):
        for name in ("state.db", "state.db-wal", "state.db-shm", "STATE.DB.backup.txt",
                     "state.db-journal", "cache.SQLITE3-wal.json"):
            with self.subTest(name=name):
                self.assertTrue(sensitive_segment(name))
                with self.assertRaises(ArtifactMissing):
                    self.store.mint(self.write(name))

    def test_agent_and_module_secrets_are_not_artifacts(self):
        for name in (".codex", ".claude", ".codex.json", ".claude.json", "auth.json",
                     ".credentials.json", "credentials.json", "oauth_creds.json",
                     "bridge.json", "tracker.json", "channels.json"):
            with self.subTest(name=name):
                self.assertTrue(sensitive_segment(name.upper()))
                path = name.upper() if name.endswith(".json") else name.upper() + "/result.txt"
                with self.assertRaises(ArtifactMissing):
                    self.store.mint(self.write(path))
        for name in ("notify.json", "bridge-example.json", "channels.public.json"):
            self.assertFalse(sensitive_segment(name))

    def test_temp_documents_denied_but_images_allowed(self):
        document = self.write("tmp/private.txt")
        image = self.write("tmp/photo.jpg")
        with patch.dict(os.environ, {"TEMP": str(document.parent), "TMP": str(document.parent)}):
            store = ArtifactStore([self.root])
            with self.assertRaises(ArtifactMissing):
                store.mint(document)
            kind, _, cap_id = store.mint(image)
            self.assertEqual(store.read(kind, cap_id)[0], b"evidence")
        explicit = ArtifactStore([self.root], temp_roots=[document.parent])
        with self.assertRaises(ArtifactMissing):
            explicit.mint(document)

    def test_hardlinks_and_changed_files_denied(self):
        source = self.write("source.txt")
        kind, _, cap_id = self.store.mint(source)
        os.link(source, self.root / "hard.txt")
        with self.assertRaises(ArtifactMissing):
            self.store.mint(self.root / "hard.txt")
        with self.assertRaises(ArtifactMissing):
            self.store.read(kind, cap_id)
        (self.root / "hard.txt").unlink()
        source.unlink()
        self.write("source.txt", b"replacement")
        with self.assertRaises(ArtifactMissing):
            self.store.read(kind, cap_id)

    def test_rejects_link_targets_and_ancestors(self):
        source = self.write("actual/image.webp")
        link = self.root / "alias.webp"
        file_link = self.root / "link.webp"
        if os.name == "nt":
            cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
            result = subprocess.run([str(cmd), "/d", "/c", "mklink", "/J", link.name, source.parent.name],
                                    cwd=self.root, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            self.addCleanup(link.rmdir)
            self.assertEqual(link.lstat().st_reparse_tag, stat.IO_REPARSE_TAG_MOUNT_POINT)
        else:
            link.symlink_to(source.parent, target_is_directory=True)
            self.addCleanup(link.unlink)
        self.assertEqual((link / source.name).read_bytes(), b"evidence")
        self.assertEqual(self.store.mint(source)[0], "img")
        for path in (link, link / source.name):
            with self.subTest(path=path), self.assertRaises(ArtifactMissing):
                self.store.mint(path)

        # File symlinks are supplemental on Windows; the junction above is mandatory.
        try:
            file_link.symlink_to(source)
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) != 1314:
                raise
        else:
            self.addCleanup(file_link.unlink)
            with self.assertRaises(ArtifactMissing):
                self.store.mint(file_link)

    @unittest.skipUnless(os.name == "nt", "DOS aliases require Windows")
    def test_reads_artifact_through_short_ancestor(self):
        with tempfile.TemporaryDirectory(prefix="Wave artifact folder ") as temporary:
            long_root = Path(temporary).resolve()
            short_root = short_path(long_root)
            if short_root == long_root:
                self.skipTest("This volume did not supply an 8.3 alias")
            self.assertTrue(short_root.samefile(long_root))
            (long_root / "plot.png").write_bytes(b"ordinary file")
            (long_root / "private.txt").write_bytes(b"temporary document")
            for store, path in (
                (ArtifactStore([short_root]), long_root / "plot.png"),
                (ArtifactStore([], dynamic_roots=lambda: [short_root]), short_root / "plot.png"),
            ):
                kind, _, token = store.mint(path)
                self.assertEqual(store.read(kind, token)[0], b"ordinary file")
            denied = ArtifactStore([long_root], temp_roots=[short_root])
            with self.assertRaises(ArtifactMissing):
                denied.mint(short_root / "private.txt")

    @unittest.skipUnless(os.name == "nt", "DOS aliases require Windows")
    def test_denies_sensitive_short_filename_in_mint_and_markdown(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            # Both .html and its 8.3 .HTM extension are otherwise servable.
            sensitive = root / ".env.preview.html"
            sensitive.write_bytes(b"synthetic credential fixture")
            alias = short_path(sensitive)
            if alias.name.casefold() == sensitive.name.casefold():
                self.skipTest("This volume did not supply an 8.3 filename alias")
            self.assertTrue(alias.samefile(sensitive))
            self.assertEqual(alias.suffix.lower(), ".htm")
            store = ArtifactStore([root])
            for path in (sensitive, alias):
                with self.subTest(path=path):
                    with self.assertRaises(ArtifactMissing):
                        store.mint(path)
                    self.assertEqual(store.rewrite_markdown(f"[preview](<{path.as_uri()}>)"),
                                     "[preview](<[local-path]>)")

    def test_size_cap(self):
        path = self.write("large.htm")
        with path.open("r+b") as stream:
            stream.truncate(MAX_BYTES["html"] + 1)
        with self.assertRaises(ArtifactMissing):
            self.store.mint(path)

    def test_markdown_and_fences_and_projection(self):
        path = self.write("plot (a).svg")
        original = f"![chart](<{path.as_uri()}#L10-L20>)"
        frozen = "\x60\x60\x60md\n" + original + "\n\x60\x60\x60\n~~~\n" + original + "\n~~~\n"
        remote = "[public](https://example.org/chart.svg)"
        text = original + "\n" + frozen + remote
        changed = self.store.rewrite_markdown(text)
        active, rest = changed.split("\n", 1)
        self.assertRegex(active, r"^!\[chart\]\(</api/nodes/node-a/artifacts/img/node-a_[a-f0-9]{32}>\)$")
        self.assertEqual(rest, frozen + remote)
        raw = f"[source]({path.as_posix()}#L2 \"source\")"
        self.assertIn("/artifacts/img/", self.store.rewrite_markdown(raw))
        thread = {"messages": [{"role": "assistant", "content": original}, {"role": "user", "content": original}],
                  "turns": [{"items": [{"type": "agentMessage", "text": original,
                                        "blocks": [{"kind": "text", "text": original}]}]}]}
        projection = self.store.project_thread(thread)
        self.assertEqual(thread["messages"][0]["content"], original)
        self.assertEqual(projection["messages"][1], thread["messages"][1])
        self.assertIn("/artifacts/img/", projection["messages"][0]["content"])
        self.assertIn("/artifacts/img/", projection["turns"][0]["items"][0]["text"])
        self.assertEqual(projection["turns"][0]["items"][0]["blocks"][0]["text"], active)

    def test_projects_block_links_with_the_same_scope_as_assistant_text(self):
        original = f"![report](<{self.write('chart.png').as_uri()}>)"
        blocks = [{"kind": "text", "text": original}, {"kind": "thinking", "text": original},
                  {"kind": "tool_call", "output": original}]
        row = {"role": "assistant", "text": original, "blocks": blocks}
        thread = {"messages": [row, dict(row, role="user")]}
        projected, user = self.store.project_thread(thread, url_prefix="/preview/")["messages"]
        self.assertIn("/preview/img/node-a_", projected["text"])
        self.assertEqual([b["text"] for b in projected["blocks"][:2]], [projected["text"]] * 2)
        self.assertEqual(projected["blocks"][2]["output"], original)
        self.assertEqual(user, thread["messages"][1])
        self.assertEqual(row["blocks"][0]["text"], original)
        denied = ArtifactStore([]).project_thread(thread)["messages"][0]
        self.assertIn("[local-path]", denied["blocks"][0]["text"])

    def test_projected_blocks_fit_the_wire_budget_after_link_expansion(self):
        link = f"![report](<{self.write('report.png').as_uri()}>)"
        blocks = [{"kind": "thinking", "text": "界" * 87100}, {"kind": "text", "text": link}]
        row = {"role": "assistant", "text": link, "blocks": blocks}

        def size(value):
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

        self.assertLessEqual(size(blocks), 256 << 10)
        prefix = "/" + "preview/" * 150
        projected = self.store.project_thread({"messages": [row]}, url_prefix=prefix)["messages"][0]
        self.assertIn(prefix, projected["text"])
        self.assertEqual(projected["blocks"], blocks[:1])
        self.assertLessEqual(size(projected["blocks"]), 256 << 10)

    def test_redact_mixed_local_paths(self):
        source = (
            r"[win](C:\data\sample.txt#L10-L20)" "\n"
            "![unix](</srv/image.png>)\n"
            "[uri](file:///C:/work/report.html)\n"
            r"[network](\\share\folder\report.txt)" "\n"
            "[ref]: </var/local/output.txt>\n"
            "[safe](https://example.org/output.txt)"
        )
        result = redact_markdown(source)
        self.assertEqual(result.count("[local-path]"), 5)
        self.assertNotIn("sample.txt", result)
        self.assertNotIn("/srv/", result)
        self.assertIn("[safe](https://example.org/output.txt)", result)

    def test_repeated_links_share_capability_without_evicting_the_projection(self):
        store = ArtifactStore([self.root], capacity=2)
        first, repeated = self.write("first.png"), self.write("repeated.png")
        text = f"![first](<{first.as_uri()}>)\n![again](<{repeated.as_uri()}>)"
        projected = store.project_thread({"messages": [
            {"role": "assistant", "text": text}, {"role": "assistant", "text": text.splitlines()[1]},
        ]})
        lines = projected["messages"][0]["text"].splitlines()
        self.assertEqual(lines[1], projected["messages"][1]["text"])
        for line in lines:
            kind, token = line.removesuffix(">)").rsplit("/", 2)[-2:]
            self.assertEqual(store.read(kind, token)[0], b"evidence")
        self.assertIn(store.mint(repeated)[1], lines[1])
        context = store.rewrite_markdown(text.splitlines()[1], extra_roots=[self.root])
        self.assertNotEqual(context, lines[1])

    def test_lru_ttl_custom_prefix_and_wrong_token(self):
        now = [0]
        store = ArtifactStore([self.root], node_id="laptop-2", url_prefix="/api/artifacts/",
                              capacity=2, ttl=5, clock=lambda: now[0])
        a = store.mint(self.write("a.png"))
        b = store.mint(self.write("b.png"))
        self.assertEqual(a[1], "/api/artifacts/img/" + a[2])
        self.assertEqual(store.read(a[0], a[2])[0], b"evidence")
        c = store.mint(self.write("c.png"))
        for kind, token in ((b[0], b[2]), ("html", a[2]), (a[0], a[2].replace("laptop-2_", "local_"))):
            with self.assertRaises(ArtifactMissing):
                store.read(kind, token)
        now[0] = 4
        self.assertEqual(store.mint(self.root / "c.png"), c)
        self.assertEqual(store.read(c[0], c[2])[0], b"evidence")
        now[0] = 5
        with self.assertRaises(ArtifactMissing):
            store.read(c[0], c[2])

    def test_dynamic_and_explicit_roots(self):
        roots = [self.root]
        store = ArtifactStore([], dynamic_roots=lambda: roots)
        path = self.write("photo.png")
        kind, _, token = store.mint(path)
        roots.clear()
        with self.assertRaises(ArtifactMissing):
            store.read(kind, token)
        raw = f"![photo](<{path.as_uri()}>)"
        projected = store.rewrite_markdown(raw, extra_roots=[self.root])
        self.assertRegex(projected, r"^!\[photo\]\(</api/nodes/local/artifacts/img/local_[a-f0-9]{32}>\)$")


if __name__ == "__main__":
    unittest.main()
