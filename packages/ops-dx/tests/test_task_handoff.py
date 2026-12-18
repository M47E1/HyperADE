"""Task handoff contract, isolated Git checkouts and real loopback transports."""

from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from hyperade_adapter_base import EventHub
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode
from hyperade_hub_gateway.remote import RemoteNode
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_ops_dx.task_handoff import (
    HandoffError, MAX_HANDOFF_PATCH_BYTES, MAX_HANDOFF_REQUEST_BYTES, build_relay_prompt,
    inspect_patch_paths, redact_handoff, sanitize_repo_remote, verify_patch,
)
from hyperade_protocol import encode_json, validate_handoff

ORIGIN = "https://code.example.invalid/org/project.git"
HOME = "/".join(("/home", "RemoteName", "work"))
WIN_HOME = "\\".join(("C:", "Users", "RemoteName", "project"))
LINK = "/api/nodes/desk/artifacts/file/private-link"
PREPARE = dict(adapter_id="source", thread_id="one", done_items=["wrote tests"], next_step="review",
               open_questions=["why?"], constraints=["offline"], include_patch=True)
TARGET = dict(adapter_id="target", workspace_id="dst")


def record():
    return dict(schema_version=1, handoff_id="v1_A-b", created_at="2026-11-30T13:45:00Z",
                repo_ref=dict(remote=ORIGIN, branch="main", base_commit="a" * 40),
                patch_sha256=None, patch_bytes=0, done_items=[], next_step="test", open_questions=[],
                constraints=[], source_summary=dict(adapter_id="source", turn_count=2))


class Contract(unittest.TestCase):
    def test_strict_closed_schema(self):
        row = record()
        schema = json.loads((Path(__file__).resolve().parents[2] / "protocol/schemas/handoff.schema.json").read_bytes())
        self.assertEqual(set(schema["required"]), row.keys())
        self.assertEqual(schema["properties"]["patch_bytes"]["maximum"], MAX_HANDOFF_PATCH_BYTES)
        self.assertEqual(validate_handoff(row), row)
        repo, source = row["repo_ref"], row["source_summary"]
        bad = [dict(env={}), dict(logs=[]), dict(unknown=0), dict(handoff_id="../x"), dict(schema_version=True),
               dict(schema_version=2), dict(patch_bytes=True), dict(patch_bytes=-1), dict(patch_sha256="ABC"),
               dict(patch_bytes=MAX_HANDOFF_PATCH_BYTES + 1), dict(created_at="2026-02-30T10:00:00Z"),
               dict(created_at="2026-02-20T10:00:00+00:00"), dict(done_items=["x"] * 65),
               dict(next_step=" "), dict(open_questions=[0]), dict(constraints=["x" * 4097])]
        bad += [dict(repo_ref=repo | change) for change in (
            dict(extra="x"), dict(base_commit="a" * 39), dict(base_commit="B" * 40), dict(branch=WIN_HOME),
            *(dict(remote=remote) for remote in (HOME, WIN_HOME, "file://" + HOME, "https://x:y@code.test/r")))]
        bad += [dict(source_summary=source | change) for change in (
            dict(raw_logs=[]), dict(adapter_id="Not valid"), dict(turn_count=-1), dict(turn_count=True))]
        for change in bad:
            with self.subTest(field=next(iter(change))), self.assertRaises(ValueError):
                validate_handoff(row | change)
        for key in row:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                validate_handoff({k: v for k, v in row.items() if k != key})

    def test_redaction_never_edits_patch_or_reflects_secrets(self):
        row = record()
        row["repo_ref"]["remote"] = ORIGIN.replace("https://", "https://name:opaque@") + "?ticket=single"
        row.update(done_items=[HOME, WIN_HOME], constraints=["Bearer secretvalue"],
                   open_questions=["https://example.test" + LINK], next_step="/node/v1/artifacts/img/private-link")
        diff = "--- a/config\n+++ b/config\n@@ -1 +1 @@\n-x\n+APP_TOKEN=patchvalue\n"
        clean, saved, warnings = redact_handoff(row, diff)
        self.assertEqual(clean["repo_ref"]["remote"], ORIGIN)
        self.assertEqual(saved, diff)
        self.assertEqual(len(warnings), 7)
        self.assertIn("patch", warnings[-1])
        self.assertIn("opaque", row["repo_ref"]["remote"])
        for secret in ("RemoteName", "opaque", "single", "secretvalue", "private-link", "patchvalue"):
            self.assertNotIn(secret, str((clean, warnings, build_relay_prompt(clean))))
        for path in (HOME, WIN_HOME, "file://" + HOME):
            self.assertNotIn("RemoteName", sanitize_repo_remote(path))
        self.assertEqual(sanitize_repo_remote("ssh://git@code.test/team"), "ssh://code.test/team")
        self.assertEqual(sanitize_repo_remote("user@code.test:org/r"), "code.test:org/r")

    def test_patch_headers_and_modes(self):
        self.assertEqual(inspect_patch_paths("diff --git a/a b/a\n--- /dev/null\n+++ b/a\n"), ["a"])
        self.assertEqual(inspect_patch_paths(
            "diff --git a/dir b/name b/dir b/name\n--- a/dir b/name\t\n+++ b/dir b/name\t\n"
            "@@ -1 +1 @@\n--- option\n+++ counter\n"), ["dir b/name"])
        for name in (".env", "sub/.envrc", "a.KEY", "z.pem", "key.pfx", ".ssh/a", "secrets.json",
                     "dir/nodes.json", "setup.json", "Notify.json", "data.sqlite-wal", "state.db.old",
                     "../outside", "x/../target", r"..\outside", "/absolute", "C:/absolute", ".git/config"):
            for header in (f"diff --git {name} b/safe", f"diff --git a/safe {name}", f"--- {name}",
                           f"+++ {name}", f'rename to "{name}"', f"copy from {name}"):
                with self.subTest(header=header), self.assertRaises(HandoffError) as error:
                    inspect_patch_paths(header + "\n")
                self.assertEqual((error.exception.status, error.exception.code), (400, "sensitive_patch_file"))
        for header in ('+++ "b/\\056env"', "new file mode 120000", "index abc..def 160000"):
            with self.assertRaises(HandoffError):
                inspect_patch_paths(header)

    def test_verify_utf8_size_and_absence(self):
        raw = "é\n".encode()
        row = record() | dict(patch_bytes=len(raw), patch_sha256=sha256(raw).hexdigest())
        self.assertIsNone(verify_patch(record(), None))
        self.assertEqual(verify_patch(row, raw.decode()), raw)
        for value, text in ((row, None), (record(), "x"), (row | {"patch_bytes": 2}, raw.decode())):
            with self.assertRaises(HandoffError) as error:
                verify_patch(value, text)
            self.assertEqual(error.exception.code, "patch_sha256_mismatch")
        with self.assertRaises(HandoffError) as error:
            redact_handoff(row, "é" * ((MAX_HANDOFF_PATCH_BYTES >> 1) + 1))
        self.assertEqual(error.exception.status, 413)


class FakeAdapter:
    display_name = "Test"
    capabilities = {"workspaces": True}

    def __init__(self, aid, path):
        self.id, self.path, self.turns = aid, path, []
        catalog = WorkspaceCatalog()
        self.extra, self.register_workspace, self.unregister_workspace = catalog.list, catalog.register, catalog.unregister
        events = EventHub(aid, aid)
        self.stream_events, self.close = events.stream, events.close

    def health(self):
        return {"online": True}

    def list_workspaces(self):
        return [dict(id=self.path.name, name="Project", path=str(self.path)), *self.extra()]

    def get_thread(self, tid):
        return dict(id=tid, workspace_id=self.path.name, running=False,
                    messages=[dict(role=role, text="raw-transcript") for role in ("user", "assistant", "user")])

    def start_turn(self, req):
        self.turns.append(req)
        return dict(thread_id="new", turn_id="turn", accepted=True)


@unittest.skipUnless(shutil.which("git"), "Git required")
class TaskRelay(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.src, self.dst = self.root / "src", self.root / "dst"
        self.src.mkdir()
        self.git(self.src, "init", "--template=", "-b", "main")
        self.name = "note space.md"
        (self.src / self.name).write_bytes(b"before\n")
        self.git(self.src, "add", "--", self.name)
        self.git(self.src, "commit", "-m", "base")
        shutil.copytree(self.src, self.dst)
        self.git(self.src, "remote", "add", "origin", ORIGIN.replace("https://", "https://alice:opaque@"))
        self.git(self.dst, "remote", "add", "origin", ORIGIN)
        (self.src / self.name).write_bytes("after é\n".encode())
        self.source = self.node("source", self.src)
        self.target = self.node("target", self.dst)

    @staticmethod
    def git(path, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                              cwd=path, env=env, check=True, capture_output=True, timeout=10).stdout

    def node(self, key, path):
        node = NodeApp(key, data_dir=self.root / key, private_seed=os.urandom(32), drop_enabled=False,
                       adapters={key: FakeAdapter(key, path)}, auto_probe=False, allowed_cidrs=("127.0.0.0/8",))
        self.addCleanup(node.close)
        return node

    def call(self, action, payload, status=200):
        node = self.source if action == "prepare" else self.target
        actual, _, body = node.request("POST", "/node/v1/handoff/" + action, {}, encode_json(payload))
        self.assertEqual(actual, status, body[:250])
        return json.loads(body)

    def prepare(self, **options):
        result = self.call("prepare", PREPARE | options)
        self.assertNotIn("raw-transcript", str(result))
        self.assertNotIn("opaque", str(result))
        self.assertTrue(result.pop("warnings"))
        return TARGET | result

    def test_real_git_to_separate_node_and_adapter(self):
        args = self.prepare(next_step="test DB_PASSWORD=never")
        row = validate_handoff(args["handoff"])
        self.assertEqual(row["source_summary"], dict(adapter_id="source", turn_count=2))
        self.assertEqual(row["repo_ref"]["remote"], ORIGIN)
        self.assertEqual(verify_patch(row, args["patch"]), args["patch"].encode())
        result = self.call("apply", args)
        self.assertEqual(result, dict(handoff_id=row["handoff_id"], thread_id="new", turn_id="turn",
                                      workspace_id="dst", warnings=[]))
        self.assertEqual((self.dst / self.name).read_bytes(), (self.src / self.name).read_bytes())
        turn, = self.target._adapter("target").turns
        self.assertEqual(turn.workspace_id, "dst")
        self.assertEqual(turn.prompt, build_relay_prompt(row))
        self.assertNotRegex(turn.prompt, "raw-transcript|never|opaque|after")
        for key in ("repo_ref", "done_items", "next_step", "open_questions", "constraints"):
            self.assertIn(key, turn.prompt)

    def test_tamper_before_lookup_or_mutation(self):
        args = self.prepare()
        snapshot = lambda: {p: p.read_bytes() if p.is_file() else None for p in self.dst.rglob("*")}
        before = snapshot()
        changed = args["patch"].replace("after", "After")
        self.assertNotEqual(changed, args["patch"])
        with patch.object(self.target, "_git_workspace", side_effect=AssertionError("lookup before verify")):
            for change in (dict(patch=changed), dict(patch=None)):
                result = self.call("apply", args | change | dict(use_worktree=True), 409)
                self.assertEqual(result["error"], "patch_sha256_mismatch")
            for change in (dict(env={}), dict(handoff=args["handoff"] | {"logs": []}),
                           dict(use_worktree=1), dict(allow_base_mismatch="true")):
                self.assertEqual(self.call("apply", args | change, 400)["error"], "invalid_request")
        self.assertEqual(snapshot(), before)
        self.assertFalse((self.target.data_dir / "worktrees").exists())
        self.assertFalse(self.target._adapter("target").turns)

    def test_mismatch_requires_explicit_override(self):
        args = self.prepare()
        self.git(self.dst, "remote", "set-url", "origin", ORIGIN + "-other")
        self.assertEqual(self.call("apply", args, 409)["error"], "repo_ref_mismatch")
        self.git(self.dst, "remote", "set-url", "origin", ORIGIN)
        self.git(self.dst, "commit", "--allow-empty", "-m", "other")
        self.assertEqual(self.call("apply", args, 409)["error"], "repo_ref_mismatch")
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
        self.assertTrue(self.call("apply", args | dict(allow_base_mismatch=True))["warnings"])
        self.assertEqual((self.dst / self.name).read_bytes(), (self.src / self.name).read_bytes())

    def test_sensitive_on_export_and_on_validly_hashed_import(self):
        args = self.prepare()
        (self.src / ".env.local").write_bytes(b"private")
        self.git(self.src, "add", "--", ".env.local")
        self.assertEqual(self.call("prepare", PREPARE, 400)["error"], "sensitive_patch_file")
        text = args["patch"].replace(self.name, "secrets.json")
        args["handoff"].update(patch_sha256=sha256(text.encode()).hexdigest(), patch_bytes=len(text.encode()))
        self.assertEqual(self.call("apply", args | dict(patch=text), 400)["error"], "sensitive_patch_file")
        self.assertFalse(self.target._adapter("target").turns)

    def test_secrets_warn_without_breaking_patch_and_incoming_summary_is_redacted_again(self):
        raw = b"APP_TOKEN=patchvalue\n"
        (self.src / self.name).write_bytes(raw)
        args = self.prepare()
        args["handoff"]["next_step"] = "test APP_TOKEN=newvalue"
        result = self.call("apply", args)
        self.assertIn("patch", str(result["warnings"]))
        self.assertIn("next_step", str(result["warnings"]))
        self.assertNotRegex(str(result), "patchvalue|newvalue")
        self.assertNotRegex(self.target._adapter("target").turns[0].prompt, "patchvalue|newvalue")
        self.assertEqual((self.dst / self.name).read_bytes(), raw)

    def test_busy_target_is_not_patched(self):
        args = self.prepare()
        with self.target._exclusive_workspace(self.dst):
            self.assertEqual(self.call("apply", args, 409)["error"], "thread_busy")
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
        self.assertFalse(self.target._adapter("target").turns)

    def test_oversized_git_output_is_not_truncated_and_exported(self):
        (self.src / self.name).write_bytes(b"x" * MAX_HANDOFF_PATCH_BYTES)
        self.assertEqual(self.call("prepare", PREPARE, 413)["error"], "git_output_limit")

    def test_managed_worktree_and_clean_rollback(self):
        args = self.prepare() | dict(use_worktree=True)
        target = self.target._adapter("target")
        with patch.object(target, "start_turn", return_value={"accepted": False}):
            self.assertEqual(self.call("apply", args, 409)["error"], "turn_rejected")
        self.assertEqual(target.extra(), [])
        self.assertEqual(self.git(self.dst, "branch", "--list", "hyperade/*"), b"")
        result = self.call("apply", args)
        self.assertEqual(result["worktree_branch"], "hyperade/ho-" + args["handoff"]["handoff_id"][:12])
        self.assertEqual(target.turns[0].workspace_id, result["workspace_id"])
        self.assertEqual((Path(result["workspace_id"]) / self.name).read_bytes(), (self.src / self.name).read_bytes())
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")

    def test_conflict_and_rejected_start_preserve_existing_edits(self):
        (self.src / "sub").mkdir()
        (self.src / "sub/new").write_bytes(b"new\n")
        self.git(self.src, "add", "--", "sub/new")
        args = self.prepare()
        (self.dst / self.name).write_bytes(b"conflict\n")
        (self.dst / "local").write_bytes(b"mine")
        self.call("apply", args, 409)
        self.assertEqual((self.dst / self.name).read_bytes(), b"conflict\n")
        self.assertFalse((self.dst / "sub").exists())
        (self.dst / self.name).write_bytes(b"before\n")
        with patch.object(self.target._adapter("target"), "start_turn", return_value={"accepted": False}):
            self.call("apply", args, 409)
        self.assertFalse((self.dst / "sub").exists())
        self.assertEqual((self.dst / "local").read_bytes(), b"mine")
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")

    def test_no_patch_or_origin(self):
        for path in (self.src, self.dst):
            self.git(path, "remote", "remove", "origin")
        args = self.call("prepare", PREPARE | dict(workspace_id="src", include_patch=False))
        self.assertEqual(args["handoff"]["repo_ref"]["remote"], "")
        self.assertIsNone(args["patch"])
        self.assertIsNone(verify_patch(args["handoff"], None))
        self.call("apply", TARGET | dict(handoff=args["handoff"]))
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")

    def serve(self, server):
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def hub(self):
        hub = Gateway(data_dir=self.root / "hub", local_node=EmbeddedNode(self.target))
        self.token = os.urandom(32).hex()
        self.port = self.serve(GatewayServer(("127.0.0.1", 0), hub, token=self.token))
        return hub

    def http(self, action, payload, status, *, headers=None, length=None, port=None):
        conn = HTTPConnection("127.0.0.1", port or self.port, timeout=45)
        path = ("/node/v1/" if port else "/api/") + action
        values = {"Content-Type": "application/json"} | ({HEADER_TOKEN: self.token} if headers is None else headers)
        if length:
            values["Content-Length"] = str(length)
        try:
            conn.request("POST", path, encode_json(payload), values)
            with conn.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status, raw[:250])
                return json.loads(raw)
        finally:
            conn.close()

    def test_owner_and_route_specific_limits(self):
        hub = self.hub()
        port = self.serve(NodeServer(self.source, port=0))
        for change in (dict(env={}), dict(raw_logs=[]), dict(done_items=[{"env": "no"}]), dict(include_patch=1)):
            self.assertEqual(self.http("handoff/prepare", PREPARE | dict(node_id="source") | change, 400)["error"],
                             "invalid_request")
        for action, cap in (("handoff/apply", MAX_HANDOFF_REQUEST_BYTES), ("handoff/prepare", 256 << 10)):
            self.http(action, {}, 401, headers={})
            self.http(action, {}, 403, headers={"Authorization": "Bearer compute-only"})
            self.http(action, {}, 413, length=cap + 1)
            self.http(action, {}, 413, length=cap + 1, port=port)
            self.http(action, {}, 401, headers={}, port=port)
        self.http("theme", {}, 413, length=(1 << 20) + 1)
        self.http("agents/source/turns", {}, 413, length=(1 << 20) + 1, port=port)
        hub.toggle_demo(True)
        for action in ("handoff/apply", "handoff/prepare"):
            self.http(action, {}, 403)

    def test_signed_remote_prepare_and_large_apply(self):
        hub = self.hub()
        port = self.serve(NodeServer(self.source, port=0))
        self.source.register_peer(hub._self())
        peer = dict(id="source", tailscale_ip="127.0.0.1", port=port, public_key=self.source.public_key,
                    adapters=["source"])
        remote = hub.remote["source"] = RemoteNode(peer, hub.local_id, hub.seed)
        remote.refresh_adapters()
        data = b"x" * (4 << 20) + b"\n"
        (self.src / self.name).write_bytes(data)
        small = self.source.git_diff("source", "src", None, "all", "0")
        self.assertTrue(small["truncated"])
        self.assertLessEqual(len(small["diff"].encode()), 256 << 10)
        prepared = self.http("handoff/prepare", PREPARE | dict(node_id="source"), 200)
        self.assertGreater(prepared["handoff"]["patch_bytes"], 4 << 20)
        prepared.pop("warnings")
        local = prepared | TARGET | dict(target_node_id="target")
        self.http("handoff/apply", local, 200)
        self.assertEqual((self.dst / self.name).read_bytes(), data)
        (self.src / self.name).write_bytes(b"before\n")
        back = prepared | dict(target_node_id="source", adapter_id="source", workspace_id="src")
        result = self.http("handoff/apply", back | dict(patch=back["patch"] + "!"), 409)
        self.assertEqual(result["error"], "patch_sha256_mismatch")
        self.http("handoff/apply", back, 200)
        self.assertEqual((self.src / self.name).read_bytes(), data)
