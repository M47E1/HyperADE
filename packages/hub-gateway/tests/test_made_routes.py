"""Real loopback HTTP and SQLite with an isolated embedded workspace catalog."""

from contextlib import ExitStack
from hashlib import sha256
from ipaddress import ip_address
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

from hyperade_adapter_base import EventHub
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_artifact_sandbox._fs import checked_read
from hyperade_drop import is_plain_local
from hyperade_hub_gateway import made_service
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode, create_local_node
from hyperade_hub_gateway.remote import reply
from hyperade_hub_gateway.server import GatewayServer, Handler
from hyperade_state_store import inbox, tasks
from test_hub_gateway import TOKEN, directory_link, request, running

DIGEST = "/api/tasks/digest"
LIMIT = 2 * 1024 * 1024


class MadePathTests(unittest.TestCase):
    def test_backslash_is_only_a_separator_for_local_windows_workspaces(self):
        with patch.object(os, "name", "nt"):
            self.assertEqual(made_service._relative(r"reports\result.txt"), "reports/result.txt")
        with patch.object(os, "name", "posix"):
            with self.assertRaises(ValueError):
                made_service._relative(r"reports\result.txt")
            self.assertEqual(made_service._relative("reports/result.txt"), "reports/result.txt")

    def test_private_paths_rejected_before_fingerprinting(self):
        with (TemporaryDirectory() as folder, patch.object(made_service, "checked_read") as read,
              patch.object(made_service, "is_plain_local", return_value=True) as plain):
            root = Path(folder).resolve()
            for name in (".credentials.json", "CREDENTIALS.JSON", "oauth_creds.json", "Auth.json",
                         "bridge.json", "Tracker.json", "channels.json", "notify.json",
                         *(f".{agent}{suffix}" for agent in ("codex", "claude") for suffix in (".json", "/a.txt"))):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    made_service._read(root, name)
            plain.assert_not_called()
            private = root / ".credentials.json"
            private.touch()
            with patch.object(made_service, "normalize_path", return_value=private), self.assertRaises(OSError):
                made_service._read(root, "alias.json")
            with (patch.object(made_service, "normalize_path", side_effect=lambda path, **kw: path),
                  patch.object(Path, "resolve", return_value=private), self.assertRaises(OSError)):
                made_service._read(root, "result.json")
            read.assert_not_called()


class TaskRoutes(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory())).resolve()
        local = self.node()
        self.hub = Gateway(data_dir=self.root, local_node=local)
        self.server = self.stack.enter_context(running(GatewayServer(("127.0.0.1", 0), self.hub, token=TOKEN)))
        with patch.object(local, "request", return_value=reply({"thread_id": "thread", "turn_id": "turn"})):
            self.api("POST", "/api/nodes/local/agents/codex/turns", {"workspace_id": "ws", "prompt": "test"})
        task, = self.api("GET", "/api/tasks")["tasks"]
        self.assertEqual(task["workspace_id"], "ws")
        self.task_id = task["id"]
        self.route = f"/api/tasks/{self.task_id}/made"

    def api(self, method, path, body=None, status=200, *, server=None, **kwargs):
        actual, _, raw = request((server or self.server).server_port, method, path, body, **kwargs)
        self.assertEqual(actual, status, raw[:240])
        return json.loads(raw)

    def register(self, *paths, status=200):
        return self.api("POST", self.route, {"paths": paths}, status)


class MadeRoutesTests(TaskRoutes):
    def node(self):
        self.project = self.root / "project"
        self.project.mkdir()
        self.file = self.project / "result.txt"
        self.file.write_bytes(b"data")
        self.catalog = WorkspaceCatalog(lambda p: dict(id="ws", name="Workspace", path=p))
        self.catalog.register(self.project, is_plain_local)
        events = EventHub("local", "codex")
        adapter = Mock(id="codex", display_name="Codex", capabilities={"workspaces": True})
        adapter.health.return_value = {"online": True}
        adapter.stream_events, adapter.close = events.stream, events.close
        adapter.list_workspaces.side_effect = self.catalog.list
        return create_local_node(self.root, adapters={"codex": adapter})

    def download(self, name="result.txt"):
        item, = self.register(name)["items"]
        return self.route + "/" + item["artifact_id"] + "/download"

    def test_registered_metadata_and_safe_download(self):
        self.assertEqual(self.api("GET", self.route), {"items": []})
        name = "reports/result #1 + test.txt"
        (self.project / "reports").mkdir()
        (self.project / name).write_bytes(b"content not metadata")
        encoded = "/api/tasks/" + "".join(f"%{ord(ch):02X}" for ch in str(self.task_id)) + "/made"
        alternate = name.replace("/", "\\")
        if os.name != "nt":
            (self.project / alternate).write_bytes(b"different file")
            self.register(alternate, status=400)
            self.assertEqual(self.api("GET", self.route), {"items": []})
        registered = self.api("POST", encoded, {"paths": [alternate if os.name == "nt" else name, name]})
        item, = registered["items"]
        self.assertRegex(item["artifact_id"], r"^art-[0-9a-f]{32}$")
        self.assertEqual(item, dict(artifact_id=item["artifact_id"], scope="task", task_id=str(self.task_id),
                                    node_id="local", adapter_id="codex", rel_path=name, size_bytes=20,
                                    sha256=sha256(b"content not metadata").hexdigest(), created_at=item["created_at"]))
        self.assertEqual(self.api("GET", self.route), registered)
        self.assertNotIn(str(self.root), str(registered))
        self.assertEqual(self.register(name), registered)
        url = encoded + "/" + item["artifact_id"] + "/download"
        status, headers, data = request(self.server.server_port, "GET", url)
        self.assertEqual((status, data), (200, b"content not metadata"))
        self.assertEqual(headers["Content-Disposition"], "attachment; filename*=UTF-8''" + quote(Path(name).name))
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.api("GET", self.route + "/result.txt/download", status=404)
        self.api("GET", self.route + "/art-" + "0" * 32 + "/download", status=404)
        with self.hub.store.transaction() as db:
            other = tasks.start(db, ("local", "codex", "other"), {"workspace_id": "ws"})
        self.api("GET", f"/api/tasks/{other}/made/{item['artifact_id']}/download", status=404)

    def test_size_limit_binary_attachment_and_content_changes(self):
        path = self.project / "page.html"
        path.write_bytes(b"x" * LIMIT)
        url = self.download(path.name)
        status, headers, data = request(self.server.server_port, "GET", url)
        self.assertEqual((status, len(data)), (200, LIMIT))
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertTrue(headers["Content-Disposition"].startswith("attachment;"))
        path.write_bytes(b"x" * (LIMIT + 1))
        self.api("GET", url, status=409)
        self.assertEqual(self.register(path.name, status=413)["error"], "artifact_too_large")
        url = self.download()
        self.file.write_bytes(b"edit")
        self.assertEqual(self.api("GET", url, status=409)["error"], "artifact_changed")
        self.assertEqual(self.download(), url)
        self.assertEqual(request(self.server.server_port, "GET", url)[2], b"edit")
        self.file.unlink()
        self.api("GET", url, status=409)

    def test_reject_invalid_paths_atomically(self):
        for name in (".env", ".env.local", "auth.json", ".credentials.json", "channels.json", "a.pem"):
            (self.project / name).write_bytes(b"private")
        (self.project / ".ssh").mkdir()
        (self.project / ".ssh" / "data").write_bytes(b"private")
        (self.project / "folder").mkdir()
        for name in ("", "..", ".", "folder//result.txt", "../result.txt", r"folder\..\result.txt",
                     str(self.file), "/result.txt", "Z:result.txt", "result.txt:stream", "folder", ".env",
                     ".env.local", "auth.json", ".credentials.json", "channels.json", ".ssh/data",
                     "a.pem", "missing.txt", "NUL.txt"):
            with self.subTest(path=name):
                self.register("result.txt", name, status=400)
        self.assertEqual(self.api("GET", self.route)["items"], [])

    def test_quota_rejects_whole_batch_and_keeps_prior_id(self):
        names = [f"{i}.txt" for i in range(13)]
        for name in names:
            (self.project / name).touch()
        first = self.register(*names[:12])
        self.assertEqual(self.register(*names[:12]), first)
        self.assertEqual(self.register(names[0], names[12], status=409)["error"], "artifact_limit_reached")
        self.assertEqual(len(self.api("GET", self.route)["items"]), 12)

    def test_hard_link_and_directory_link_before_and_after_registration(self):
        url = self.download()
        os.link(self.file, self.root / "alias")
        self.register(self.file.name, status=400)
        self.api("GET", url, status=409)
        nested = self.project / "nested"
        nested.mkdir()
        (nested / "out").write_bytes(b"safe")
        url = self.download("nested/out")
        outside = self.root / "outside"
        nested.rename(outside)
        with directory_link(nested, outside):
            self.register("nested/out", status=400)
            self.api("GET", url, status=409)

    def test_file_symlink(self):
        url = self.download()
        other = self.root / "other"
        self.file.rename(other)
        try:
            self.file.symlink_to(other)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Creating file symlinks requires a Windows privilege")
            raise
        self.register(self.file.name, status=400)
        self.api("GET", url, status=409)

    def test_replaced_between_handle_checks(self):
        url = self.download()

        def swap(path, cap, expected=None):
            if expected is not None:
                replacement = self.project / "replacement"
                replacement.write_bytes(b"data")
                replacement.replace(path)
            return checked_read(path, cap, expected=expected)

        with patch("hyperade_hub_gateway.made_service.checked_read", side_effect=swap):
            self.register(self.file.name, status=400)
            self.api("GET", url, status=409)

    def test_catalog_revoke_rebind_and_invalid_root(self):
        url = self.download()
        self.catalog.unregister(self.project)
        self.api("GET", url, status=403)
        self.api("GET", self.route, status=403)
        self.register(self.file.name, status=403)
        other = self.root / "other"
        other.mkdir()
        (other / self.file.name).write_bytes(b"data")
        self.catalog.register(other, is_plain_local)
        self.api("GET", url, status=403)
        self.api("GET", self.route, status=403)
        self.register(self.file.name, status=403)
        self.catalog.unregister(other)
        self.catalog.register(self.project, is_plain_local)
        self.project.rename(self.root / "moved")
        self.api("GET", url, status=403)
        with directory_link(self.project, other):
            self.api("GET", url, status=403)
            self.register(self.file.name, status=403)

    def test_catalog_rechecked_after_read_and_task_change_rolls_back(self):
        url = self.download()

        def revoke(path, cap, expected=None):
            data = checked_read(path, cap, expected)
            if expected:
                self.catalog.unregister(self.project)
            return data

        with patch("hyperade_hub_gateway.made_service.checked_read", side_effect=revoke):
            self.api("GET", url, status=403)
        self.catalog.register(self.project, is_plain_local)

        def move(path, cap, expected=None):
            if expected:
                with self.hub.store.transaction() as db:
                    db.execute("UPDATE tasks SET workspace_id='new'")
            return checked_read(path, cap, expected)

        (self.project / "second").touch()
        with patch("hyperade_hub_gateway.made_service.checked_read", side_effect=move):
            self.register("second", status=403)
        with self.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_artifacts").fetchone()[0], 1)

    def test_missing_binding_remote_and_revoked_task(self):
        with self.hub.store.transaction() as db:
            unknown = tasks.create(db, "local", "codex", "no-workspace")
            remote = tasks.start(db, ("peer", "codex", "thread"), {"workspace_id": "ws"})
            retired = tasks.start(db, ("local", "other", "thread"), {"workspace_id": "ws"})
        for tid in (remote, unknown, retired):
            route = f"/api/tasks/{tid}/made"
            self.api("GET", route, status=403)
            self.api("POST", route, {"paths": [self.file.name]}, 403)
        oversized = {"paths": ["x" * 16384]}
        self.api("POST", f"/api/tasks/{remote}/made", oversized, 403)
        for body in ({}, {"paths": []}, {"paths": ["x"] * 13}, {"paths": "x"}, {"paths": [None]},
                     {"paths": ["result.txt"], "workspace_id": "ws"}):
            self.api("POST", self.route, body, 400)
        self.api("POST", self.route, b"{}", 415)
        self.api("POST", self.route, oversized, 413)
        url = self.download()
        with self.hub.store.transaction() as db:
            tasks.revoke_node(db, "local")
        self.api("GET", url, status=404)
        self.api("GET", self.route, status=404)
        self.register(self.file.name, status=404)
        self.api("POST", self.route, oversized, 404)


class TaskAccessTests(TaskRoutes):
    def node(self):
        # No paired peers or persisted mesh identity in the projection fixture.
        self.stack.enter_context(patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError))
        return UnavailableNode()

    def test_request_shape_and_url_validation_before_file_access(self):
        self.api("POST", self.route + "?unsafe=1", {"paths": ["result.txt"]}, 400)
        for invalid in ("%2e%2e", "%2F", "%5C", "%252F", "a%00b"):
            self.api("GET", f"/api/tasks/{invalid}/made", status=400)
        self.api("GET", "/api/tasks/1e0/made", status=404)
        self.api("POST", "/api/tasks/1e0/made", {"paths": ["x" * 16384]}, 404)
        self.api("GET", self.route, status=403)
        self.register("result.txt", status=403)
        self.api("POST", self.route, {"paths": ["x" * 16384]}, 403)

    @patch("hyperade_hub_gateway.server.handle_made", side_effect=AssertionError)
    def test_auth_loopback_only_including_tunnel_and_demo(self, handler):
        url = self.route + "/art-" + "0" * 32 + "/download"
        tunnel = self.stack.enter_context(running(self.server.tunnel_listener(0, "phone.example.test", Mock())))
        calls = [("POST", self.route, {"paths": ["result.txt"]}), ("GET", self.route, None), ("GET", url, None)]
        for method, route, body in calls:
            self.api(method, route, body, 401, auth=False)
            self.api(method, route, body, 403, headers={"Authorization": "Bearer scoped"})
            self.api(method, route, body, 403, server=tunnel, auth=False, headers={"Host": tunnel.tunnel_host})
            with patch.object(Handler, "_mobile", return_value=True):
                self.api(method, route, body, 403)
            with patch.object(Handler, "_ingress", return_value=ip_address("100.64.0.2")):
                self.api(method, route, body, 403)
        with patch.object(Handler, "_mobile", return_value=True):
            self.api("POST", self.route, {"paths": ["x" * 16384]}, 403)
        self.hub.toggle_demo(True)
        for method, route, body in calls:
            self.api(method, route, body, 403)
        handler.assert_not_called()

    def test_digest_is_an_authenticated_local_projection_and_demo_is_empty(self):
        self.api("GET", DIGEST, status=401, auth=False)
        self.api("GET", DIGEST + "?query=x", status=400)
        with self.hub.store.transaction() as db:
            tasks.start(db, ("local", "codex", "pending"), {})
            inbox.upsert_pending(db, source="adapter", kind="question", node_id="local",
                                 adapter_id="codex", thread_id="pending", request_id="q")
            failed = tasks.start(db, ("local", "codex", "failed"), {})
            tasks.transition(db, failed, "ABORTED")
        with patch.object(self.hub.local, "request", side_effect=AssertionError) as node:
            result = self.api("GET", DIGEST)
            node.assert_not_called()
        self.assertEqual(set(result), {"progress", "stuck", "waiting", "generated_at"})
        self.assertEqual(result["progress"][0]["id"], self.task_id)
        self.assertEqual(result["progress"][0]["title"], "N/A")
        self.assertEqual(result["waiting"][0]["thread_id"], "pending")
        self.assertEqual(result["stuck"][0]["thread_id"], "failed")
        self.hub.toggle_demo(True)
        empty = self.api("GET", DIGEST)
        self.assertIsInstance(empty.pop("generated_at"), float)
        self.assertEqual(empty, {"progress": [], "stuck": [], "waiting": []})
