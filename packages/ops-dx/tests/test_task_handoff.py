"""Task handoff contract, isolated Git checkouts and real loopback transports."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError, EventHub, utc_now
from hyperade_adapter_base.workspaces import WorkspaceCatalog
from hyperade_git_ops.runner import Git
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
from hyperade_hub_gateway.remote import RemoteNode, reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth import HEADER_TOKEN
from hyperade_node_agent import NodeApp, NodeServer
from hyperade_ops_dx.task_handoff import (
    HandoffError, MAX_HANDOFF_PATCH_BYTES, MAX_HANDOFF_REQUEST_BYTES,
    _patch_checkout, build_relay_prompt, inspect_patch_paths, redact_handoff, sanitize_repo_remote, verify_patch,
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
    schema = json.loads((Path(__file__).resolve().parents[2] / "protocol/schemas/handoff.schema.json").read_bytes())

    def test_strict_closed_schema(self):
        row = record()
        self.assertEqual(set(self.schema["required"]), row.keys())
        self.assertEqual(self.schema["properties"]["patch_bytes"]["maximum"], MAX_HANDOFF_PATCH_BYTES)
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

    def test_attached_paths_are_scrubbed_in_all_relay_fields_but_not_patch_bytes(self):
        safe = "cc -I./include --config=src/app.toml --verbose /api/users/42 https://example.test/a/b"
        row = record() | dict(done_items=["cc -I/clientX --config=/api/clientX", safe],
                              open_questions=[r'cl /FoD:\clientX\build /OUT:"C:\clientX dir\app.exe"'],
                              constraints=[r"cc -isystem/clientX\ data/header -L/clientX\;more/lib --dir=~/clientX"],
                              next_step='keep "-I/clientX folder/x" --config=\'/clientX dir/a\' --check')
        diff = "--- a/build\n+++ b/build\n@@ -1 +1 @@\n-before\n+cc -I/clientX\n"
        clean, saved, warnings = redact_handoff(row, diff)
        self.assertEqual(saved, diff)
        self.assertEqual(clean["done_items"], ["cc -I<path> --config=<path>", safe])
        self.assertEqual(clean["next_step"], 'keep "-I<path>" --config=\'<path>\' --check')
        self.assertNotRegex(str((build_relay_prompt(clean), warnings)), "clientX|folder|header|more/lib|app.exe")
        self.assertTrue(any("Patch is unchanged" in w for w in warnings))
        self.assertEqual(redact_handoff(clean)[0], clean)

    def test_remote_allowlist_matches_schema(self):
        pattern = self.schema["properties"]["repo_ref"]["properties"]["remote"]["pattern"]
        row = record()
        for remote in ("", "redacted:" + "a" * 64, ORIGIN, "http://host:80", "git://host/repo",
                       "ssh://host:2222/path", "code.test:org/repo"):
            row["repo_ref"]["remote"] = remote
            self.assertEqual(sanitize_repo_remote(remote), remote)
            self.assertRegex(validate_handoff(row)["repo_ref"]["remote"], pattern)
        for remote in ("../internal/project.git", "./repo", "repo", "dir/repo", "dir/repo:path", "C:repo",
                       "helper::../internal/project.git", "user@helper::repo",
                       "C:/repo", WIN_HOME, "file:///repo", "ftp://host/repo", "ssh:///repo", "https://",
                       "redacted:bad", ".host:r", "-host:r", "~host:r", "two hosts:r", r"dir\host:r"):
            with self.subTest(remote=remote):
                row["repo_ref"]["remote"] = remote
                self.assertNotRegex(remote, pattern)
                with self.assertRaises(ValueError):
                    validate_handoff(row)
                self.assertRegex(sanitize_repo_remote(remote), r"^redacted:[0-9a-f]{64}$")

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

    def test_only_regular_text_file_changes(self):
        for header in ('+++ "b/\\056env"', "rename old a", "rename new b", "rename from a", "rename to b",
                       "copy from a", "copy to b", "similarity index 100%", "dissimilarity index 80%"):
            with self.subTest(header=header), self.assertRaises(HandoffError) as error:
                inspect_patch_paths(header)
            self.assertEqual(error.exception.code, "sensitive_patch_file")
        self.assertEqual(inspect_patch_paths("index abc..def"), [])
        for field in ("new file mode", "deleted file mode", "old mode", "new mode", "index abc..def"):
            for mode in ("100644", "100755"):
                self.assertEqual(inspect_patch_paths(f"{field} {mode}"), [])
            for mode in ("120777", "120000", "160000", "0100644", "100600"):
                with self.subTest(field=field, mode=mode), self.assertRaises(HandoffError):
                    inspect_patch_paths(f"{field} {mode}")
        for header in ("Binary files a/a and b/a differ", "Files a/a and b/a differ", "GIT binary patch"):
            with self.subTest(header=header), self.assertRaises(HandoffError) as error:
                inspect_patch_paths(header)
            self.assertEqual(error.exception.code, "invalid_request")

    def test_binary_numstat_is_rejected_before_checkout(self):
        git = Mock()
        for counts in (b"-\t-", b"1\t-", b"-\t1"):
            git._write.return_value = counts + b"\tfile\0"
            with self.assertRaises(HandoffError) as error, _patch_checkout(git, b"diff", ["file"]):
                self.fail("unexpected checkout")
            self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_request"))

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


class HubHTTP:
    def serve(self, server):
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def http(self, action, payload, status, *, headers=None, length=None, port=None, max_bytes=None):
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
                if max_bytes is not None:
                    self.assertEqual(response.getheader("Content-Length"), str(len(raw)))
                    self.assertLessEqual(len(raw), max_bytes)
                return json.loads(raw)
        finally:
            conn.close()


class HandoffProjection(HubHTTP, unittest.TestCase):
    """Real Hub HTTP and durable event log, with a v1-only source Node."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            self.hub = Gateway(data_dir=temp.name, local_node=UnavailableNode())
        self.peer = Mock(spec=RemoteNode, peer={"public_key": "peer-key"}, adapters={"source": {}})
        self.hub.remote["desk"] = self.peer
        self.hub._mesh_generations["desk"] = "live"
        self.token = os.urandom(32).hex()
        self.port = self.serve(GatewayServer(("127.0.0.1", 0), self.hub, token=self.token))

    def prepare(self, status=200, **fields):
        self.peer.request.return_value = reply(dict(handoff=record(), patch=None, warnings=[]) | fields)
        return self.http("handoff/prepare", PREPARE | dict(node_id="desk", include_patch=False), status)

    def emit(self, block=None, *, generation="live", turn="a", **fields):
        payload = dict(turn_id=turn)
        if block:
            payload.update(block=block, op="upsert" if block["kind"] == "tool_call" else "append")
        event = dict(type="turn.block", ts=utc_now(), node_id="desk", adapter_id="source",
                     thread_id="one", payload=payload) | fields
        self.assertTrue(self.hub.log.add(event, node_generation=generation))
        return self.hub.log.cursor()

    def test_v1_envelope_empty_projection_and_strict_apply(self):
        data = self.prepare()
        self.assertEqual(set(data), {"handoff", "patch", "warnings", "provenance"})
        self.assertEqual(data["provenance"], dict(from_seq=None, to_seq=None, files=[], verifications=[]))
        handoff = data["handoff"]
        self.assertEqual(validate_handoff(handoff), record())
        for key in (None, "repo_ref", "source_summary"):
            schema = Contract.schema["properties"][key] if key else Contract.schema
            obj = handoff[key] if key else handoff
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["properties"]), obj.keys())
        # The v1 client forwards just handoff/patch. A projection in the closed body is never legal.
        self.hub.local.request = Mock(return_value=reply(dict(thread_id="new")))
        args = TARGET | dict(target_node_id="local", handoff=handoff, patch=data["patch"])
        self.http("handoff/apply", args, 200)
        forwarded = json.loads(self.hub.local.request.call_args.args[3])
        self.assertNotIn("provenance", forwarded)
        self.assertEqual(forwarded["handoff"], record())
        invalid = handoff | dict(provenance=data["provenance"])
        self.http("handoff/apply", args | dict(handoff=invalid), 400)
        self.hub.local.request.assert_called_once()
        self.prepare(502, handoff=invalid)

    def test_scoped_blocks_redaction_and_latest_status(self):
        changed = dict(kind="file_change", path="src/a.py", status="A")
        tool = dict(kind="tool_call", name="commandExecution", call_id="c1", status="ok")
        foreign = changed | dict(path="foreign.py")
        self.emit(foreign, node_id="other")
        self.emit(foreign, generation="")
        start = self.emit(type="turn.started")
        self.emit(changed)
        self.emit(changed | dict(path=r"src\a.py", status="M", additions=3))
        self.emit(tool | dict(status="running"))
        summary = f'pytest APP_TOKEN=do-not-share "{HOME}/my private/file.key" {WIN_HOME} /srv/private/file'
        self.emit(tool | dict(summary=summary, duration_ms=7, output="raw-output", truncated=True))
        self.emit(tool | dict(call_id="c2", name="Bash", summary="x" * 600))
        self.emit(tool | dict(call_id="c3", name="execute"))
        self.emit(tool | dict(call_id="c4", name="Read", summary="pytest passed; exit_code=0"))
        self.emit(tool | dict(call_id="c5", status="running"))
        self.emit(tool | dict(call_id="c6"))
        self.emit(tool | dict(call_id="c6", status="error"))
        self.emit(tool | dict(call_id="c7", name="test_helper"))
        self.emit(tool | dict(call_id="c8", command="unstructured", exit_code=0))
        self.emit(tool | dict(name="run_command"), turn="b")
        self.emit(dict(kind="text", text="run_command pytest passed"))
        end = self.emit(type="turn.completed")
        self.emit(foreign, thread_id="other")
        self.emit(foreign, adapter_id="other")
        self.emit(tool | dict(call_id="other"), generation="retired")
        evidence = self.prepare(provenance={"forged": True})["provenance"]
        self.assertEqual(evidence, self.prepare()["provenance"])
        self.assertEqual((evidence["from_seq"], evidence["to_seq"]), (start, end))
        self.assertEqual(evidence["files"], [dict(path="src/a.py", status="M")])
        checks = evidence["verifications"]
        self.assertEqual([(c["call_id"], c["name"]) for c in checks],
                         [("c1", "commandExecution"), ("c2", "Bash"), ("c3", "execute"), ("c1", "run_command")])
        for check in checks:
            self.assertEqual(set(check), {"call_id", "name", "status", "summary", "note"})
            self.assertEqual(check["status"], "ok")
            self.assertEqual(check["note"], "tool_call status=ok does not prove test assertions passed")
        self.assertIn("[REDACTED]", checks[0]["summary"])
        self.assertNotRegex(str(evidence), r"do-not-share|RemoteName|my private|file\.key|/srv/private|raw-output|forged")
        self.assertEqual(checks[1]["summary"], "x" * 512)

    def test_local_empty_generation_is_an_exact_key(self):
        names = ["exec_command", "shell", "terminal", "test", "unittest", "run_tests", "command_execution"]
        tool = dict(kind="tool_call", status="ok")
        self.emit(tool | dict(call_id="stale", name="test"), node_id="local", generation="old")
        for name in names:
            self.emit(tool | dict(call_id=name, name=name), node_id="local", generation="")
        self.hub.local.request = Mock(return_value=reply(dict(handoff=record(), patch=None, warnings=[])))
        data = self.http("handoff/prepare", PREPARE | dict(node_id="local", include_patch=False), 200)
        evidence = data["provenance"]
        self.assertEqual(evidence["from_seq"], 2)
        self.assertEqual([v["name"] for v in evidence["verifications"]], names)

    def test_only_safe_relative_or_digest_bound_files(self):
        paths = (".env", "sub/.env.local", r"sub\TLS.KEY", "secrets.json", "Nodes.json", "id_rsa.pub",
                 ".ssh/item", "state.db.old", "../unsafe", "sub/../unsafe", "//server/share/name",
                 "/srv/other/file", HOME + "/.env", HOME + "/my dir/a.py", WIN_HOME + r"\src\b.py")
        for path in paths:
            self.emit(dict(kind="file_change", path=path, status="R"))
        self.assertEqual(self.prepare()["provenance"]["files"], [])
        for root, expected in ((HOME, "my dir/a.py"), (WIN_HOME.lower(), "src/b.py")):
            result = self.prepare(source_workspace_id="opaque", source_root_sha256=sha256(root.encode()).hexdigest())
            self.assertEqual(result["provenance"]["files"], [dict(path=expected, status="R")])
            self.assertNotRegex(str(result), "RemoteName|source_workspace_id|source_root_sha256")

    def test_output_limits_and_scan_window(self):
        for i in range(205):
            self.emit(dict(kind="file_change", path=f"{i}.py", status="D"))
            self.emit(dict(kind="tool_call", call_id=str(i), name="pytest", status="ok"))
        evidence = self.prepare()["provenance"]
        self.assertEqual((evidence["from_seq"], evidence["to_seq"]), (1, 410))
        self.assertEqual([f["path"] for f in evidence["files"]], [f"{i}.py" for i in range(5, 205)])
        self.assertEqual([v["call_id"] for v in evidence["verifications"]], [str(i) for i in range(5, 205)])
        self.emit(type="turn.completed", generation="old")
        with patch("hyperade_ops_dx.task_handoff._SCAN_ROWS", 2):
            recent = self.prepare()["provenance"]
        self.assertEqual((recent["from_seq"], recent["to_seq"]), (409, 410))
        self.assertEqual(recent["files"], evidence["files"][-1:])
        self.assertEqual(recent["verifications"], evidence["verifications"][-1:])
        end = self.emit(type="turn.completed")
        with patch("hyperade_ops_dx.task_handoff._SCAN_BYTES", 1):
            self.assertEqual(self.prepare()["provenance"],
                             dict(from_seq=end, to_seq=end, files=[], verifications=[]))

    def test_generation_replaced_during_prepare(self):
        def replace(*_):
            self.hub._ensure_mesh_generation("desk", force_new=True)
            return reply(dict(handoff=record(), patch=None, warnings=[]))

        self.peer.request.side_effect = replace
        self.assertEqual(self.prepare(409)["error"], "node_changed")

    def test_prepare_rechecks_source_after_projection_and_failed_requests(self):
        project = self.hub.handoff_provenance

        def replace_after_projection(*args, **kwargs):
            evidence = project(*args, **kwargs)
            self.hub.remote["desk"] = Mock(spec=RemoteNode)
            return evidence

        with patch.object(self.hub, "handoff_provenance", replace_after_projection):
            self.assertEqual(self.prepare(409, source_workspace_id="ws")["error"], "node_changed")
        self.hub.remote["desk"] = self.peer

        def reconnect(*_):
            self.peer._hub_conn_id = 42
            return reply(dict(handoff=record(), patch=None, warnings=[]))

        self.peer.request.side_effect = reconnect
        self.assertEqual(self.prepare(409)["error"], "node_changed")

        for changed in (False, True):
            for interrupted in (False, True):
                def fail(*_):
                    if changed and interrupted:
                        self.hub.remote["desk"] = Mock(spec=RemoteNode)
                    elif changed:
                        self.hub._ensure_mesh_generation("desk", force_new=True)
                    if interrupted:
                        raise OSError("interrupted")
                    return reply({"error": "thread_busy"}, 423)

                with self.subTest(changed=changed, interrupted=interrupted):
                    self.peer.request.side_effect = fail
                    status, error = (502, "request_failed") if interrupted else (423, "thread_busy")
                    result = self.prepare(409 if changed else status)
                    self.assertEqual(result["error"], "node_changed" if changed else error)
        self.assertFalse(self.hub._handoff_origins)

    def test_prepare_redacts_paths_attached_to_options_before_clipping(self):
        tool = dict(kind="tool_call", name="run_command", status="ok")
        command = (r"cc -I/srv/customer/include -L/opt/secret --config=/etc/app -isystem/custom/headers "
                   r"-IC:\private\inc /FoD:\private\obj /Fo\\host\share\private /OUT:C:\secret\a.exe "
                   r"-I/" + WIN_HOME.replace("\\", "/"))
        self.emit(tool | dict(call_id="flags", summary=command))
        self.emit(tool | dict(call_id="quoted", summary='cc "-I/srv/customer data/include"'))
        self.emit(tool | dict(call_id="opt_quoted", summary='cc -I"/srv/customer data/include/"'))
        self.emit(tool | dict(call_id="eq_quoted", summary="cc --include='/srv/customer data/include/'"))
        self.emit(tool | dict(call_id="win_quoted", summary=r'cl /Fo"C:\private data\obj\"'))
        self.emit(tool | dict(call_id="escaped", summary=r"cc -I/srv/customer\ data/include"))
        self.emit(tool | dict(call_id="esc_semi", summary=r"cc -I/srv/customer\;data/include"))
        self.emit(tool | dict(call_id="long", summary="cc " + "x" * 492 + " -I/srv/customer/include"))
        checks = self.prepare()["provenance"]["verifications"]
        self.assertEqual([v["call_id"] for v in checks],
                         ["flags", "quoted", "opt_quoted", "eq_quoted", "win_quoted", "escaped", "esc_semi", "long"])
        self.assertIn("<path>", checks[0]["summary"])
        for check in checks:
            self.assertLessEqual(len(check["summary"]), 512)
            self.assertNotRegex(check["summary"], "srv|customer|include|secret|opt/|etc/|custom|private|RemoteName")

    def test_prepare_caps_utf8_response_without_changing_v1_data(self):
        text = "x" * (MAX_HANDOFF_PATCH_BYTES - 2) + "é"
        raw = text.encode()
        handoff = record() | dict(patch_bytes=len(raw), patch_sha256=sha256(raw).hexdigest())
        warnings = ["keep this warning"]
        paths = [f"src/{i:03}/" + "\u754c" * 3000 for i in range(128)]
        for i, path in enumerate(paths):
            self.emit(dict(kind="file_change", path=path, status="M"))
            self.emit(dict(kind="tool_call", name="pytest", status="ok", call_id=str(i), summary='"' * 512))
        self.peer.request.return_value = reply(dict(handoff=handoff, patch=text, warnings=warnings))

        def fetch():
            data = self.http("handoff/prepare", PREPARE | dict(node_id="desk"), 200, max_bytes=17 << 20)
            self.assertEqual(data["handoff"], handoff)
            self.assertEqual(data["warnings"], warnings)
            self.assertEqual(verify_patch(data["handoff"], data["patch"]), raw)
            return data["provenance"]

        evidence = fetch()
        self.assertEqual(evidence, fetch())
        self.assertEqual((evidence["from_seq"], evidence["to_seq"]), (1, 256))
        files, calls = evidence["files"], evidence["verifications"]
        self.assertTrue(0 < len(files) < len(paths))
        self.assertIn(len(calls), (len(files), len(files) + 1))
        self.assertEqual([row["path"] for row in files], paths[-len(files):])
        self.assertEqual([row["call_id"] for row in calls], [str(i) for i in range(128 - len(calls), 128)])

        empty = dict(from_seq=1, to_seq=256, files=[], verifications=[])
        base = dict(handoff=record(), patch=None, warnings=[], provenance=empty)
        with patch("hyperade_ops_dx.task_handoff.MAX_HANDOFF_RESPONSE_BYTES", len(encode_json(base))):
            self.assertEqual(self.prepare(), base)


@unittest.skipUnless(shutil.which("git"), "Git required")
class TaskRelay(HubHTTP, unittest.TestCase):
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
        shutil.copytree(self.src, self.dst, ignore=shutil.ignore_patterns("*.lock"))
        self.git(self.src, "remote", "add", "origin", ORIGIN.replace("https://", "https://alice:opaque@"))
        self.git(self.dst, "remote", "add", "origin", ORIGIN)
        (self.src / self.name).write_bytes("after é\n".encode())
        self.source = self.node("source", self.src)
        self.target = self.node("target", self.dst)

    @staticmethod
    def git(path, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", "maintenance.auto=false", *args],
                              cwd=path, env=env, check=True, capture_output=True, timeout=10).stdout

    def node(self, key, path):
        node = NodeApp(key, data_dir=self.root / key, private_seed=os.urandom(32), drop_enabled=False,
                       adapters={key: FakeAdapter(key, path)}, auto_probe=False, allowed_cidrs=("127.0.0.0/8",))
        self.addCleanup(node.close)
        return node

    def call(self, action, payload, status=200, *, headers=None, in_place=False):
        node = self.source if action == "prepare" else self.target
        hdrs = dict(headers) if headers else {}
        if in_place:
            ho = payload["handoff"]
            node.record_handoff_origin(ho["handoff_id"], self.dst, "local", ho["repo_ref"], ho["patch_sha256"])
            payload = payload | dict(use_worktree=False)
        actual, _, body = node.request("POST", "/node/v1/handoff/" + action, hdrs, encode_json(payload))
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
        expected_branch = "hyperade/ho-" + row["handoff_id"][:12]
        self.assertEqual(result["worktree_branch"], expected_branch)
        self.assertEqual((result["handoff_id"], result["thread_id"], result["turn_id"], result["warnings"]),
                         (row["handoff_id"], "new", "turn", []))
        self.assertEqual((Path(result["workspace_id"]) / self.name).read_bytes(), (self.src / self.name).read_bytes())
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
        turn, = self.target._adapter("target").turns
        self.assertEqual(turn.workspace_id, result["workspace_id"])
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
        self.assertTrue(self.call("apply", args | dict(allow_base_mismatch=True), in_place=True)["warnings"])
        self.assertEqual((self.dst / self.name).read_bytes(), (self.src / self.name).read_bytes())

    def test_relative_origin_is_private_and_relative_to_checkout(self):
        relative = "../internal/project.git"
        for path in (self.src, self.dst):
            self.git(path, "remote", "set-url", "origin", relative)
        args = self.prepare()
        origin = args["handoff"]["repo_ref"]["remote"]
        self.assertEqual(origin, "redacted:" + sha256(str((self.src / relative).resolve()).encode()).hexdigest())
        self.assertNotEqual(origin, sanitize_repo_remote(relative, self.dst / "nested"))
        self.call("apply", args)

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
        result = self.call("apply", args, in_place=True)
        self.assertIn("patch", str(result["warnings"]))
        self.assertIn("next_step", str(result["warnings"]))
        self.assertNotRegex(str(result), "patchvalue|newvalue")
        self.assertNotRegex(self.target._adapter("target").turns[0].prompt, "patchvalue|newvalue")
        self.assertEqual((self.dst / self.name).read_bytes(), raw)

    def test_busy_target_is_not_patched(self):
        args = self.prepare()
        with self.target._exclusive_workspace(self.dst):
            self.assertEqual(self.call("apply", args, 409, in_place=True)["error"], "thread_busy")
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
        self.assertFalse(self.target._adapter("target").turns)

    def test_unbound_starts_and_handoff_preparation_exclude_each_other(self):
        args = self.prepare()
        codex = FakeAdapter("codex", self.dst)
        self.target._attach("codex", codex)

        def unbound(req):
            self.assertEqual(self.call("apply", args, 409, in_place=True)["error"], "thread_busy")
            self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
            return {"accepted": False}

        def prepared(req):
            with self.assertRaises(AdapterError) as error:
                self.target.start_turn("codex", {"prompt": "other"})
            self.assertEqual(error.exception.code, "thread_busy")
            return {"accepted": True, "thread_id": "new"}

        with patch.object(codex, "start_turn", unbound):
            self.target.start_turn("codex", {"prompt": "first"})
        with patch.object(self.target._adapter("target"), "start_turn", prepared):
            self.call("apply", args, in_place=True)
        self.assertFalse(self.target._checkpoint_writes)
        self.assertEqual([run.root for run in self.target._checkpoint_turns], [self.dst])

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

    def test_dirty_worktree_cleanup_does_not_mask_rejected_turn(self):
        args = self.prepare() | dict(use_worktree=True)
        target = self.target._adapter("target")

        def reject(req):
            (Path(req.workspace_id) / "user.txt").write_bytes(b"keep")
            return {"accepted": False}

        with patch.object(target, "start_turn", reject), self.assertLogs("hyperade_ops_dx.task_handoff", "WARNING"):
            self.assertEqual(self.call("apply", args, 409)["error"], "turn_rejected")
        self.assertEqual((Path(target.extra()[0]["path"]) / "user.txt").read_bytes(), b"keep")

    def test_same_workspace_already_applied_skips_write_but_starts_turn(self):
        target = self.target._adapter("target")
        path = self.dst / self.name
        path.write_bytes(b"already here\n")
        prepared = self.target.request("POST", "/node/v1/handoff/prepare", {},
                                       encode_json(PREPARE | dict(adapter_id="target", next_step="review")))
        self.assertEqual(prepared[0], 200)
        data = json.loads(prepared[2])
        args = TARGET | dict(handoff=data["handoff"], patch=data["patch"], use_worktree=False)
        other = self.dst / "unrelated"
        other.write_bytes(b"user edit")
        write = Git._write

        def check_only(git, argv, *a, **kw):
            if argv[0] == "apply":
                self.assertTrue("--numstat" in argv or "--check" in argv)
            return write(git, argv, *a, **kw)

        with patch.object(Git, "_write", check_only):
            result = self.call("apply", args)
        self.assertTrue(any("already applied" in w for w in result["warnings"]))
        self.assertEqual(len(target.turns), 1)
        self.assertEqual((path.read_bytes(), other.read_bytes()), (b"already here\n", b"user edit"))

    def test_skip_never_owns_rollback_or_accepts_a_partial_patch(self):
        args = self.prepare()
        path = self.dst / self.name
        path.write_bytes((self.src / self.name).read_bytes())

        def reject(req):
            path.write_bytes(b"my later edit\n")
            return {"accepted": False}

        with patch.object(self.target._adapter("target"), "start_turn", reject):
            self.assertEqual(self.call("apply", args, 409, in_place=True)["error"], "turn_rejected")
        self.assertEqual(path.read_bytes(), b"my later edit\n")
        path.write_bytes((self.src / self.name).read_bytes())
        text = args["patch"] + "diff --git a/new b/new\nnew file mode 100644\n--- /dev/null\n+++ b/new\n@@ -0,0 +1 @@\n+x\n"
        args["handoff"].update(patch_bytes=len(text.encode()), patch_sha256=sha256(text.encode()).hexdigest())
        self.call("apply", args | dict(patch=text), 409, in_place=True)
        self.assertFalse((self.dst / "new").exists() or self.target._adapter("target").turns)
        self.assertEqual(path.read_bytes(), (self.src / self.name).read_bytes())

    @unittest.skipUnless(os.name == "posix", "Git executable bit")
    def test_reverse_check_alone_cannot_prove_a_mode_change(self):
        source = self.src / self.name
        source.write_bytes(b"before\n")
        source.chmod(0o755)
        diff = self.prepare()["patch"]
        if not diff:
            self.skipTest("Git file mode tracking unavailable")
        git, warnings = Git(self.dst), []
        with _patch_checkout(git, diff.encode(), [self.name], reuse_warnings=warnings):
            self.assertTrue((self.dst / self.name).stat().st_mode & 0o100)
        self.assertEqual(warnings, [])
        with _patch_checkout(git, diff.encode(), [self.name], reuse_warnings=warnings):
            self.assertTrue(any("already applied" in w for w in warnings))

    def test_concurrent_edit_right_after_apply_survives_rollback(self):
        args = self.prepare()
        write = Git._write

        def race(git, argv, *a, **kw):
            res = write(git, argv, *a, **kw)
            if argv[0] == "apply" and "--check" not in argv and "--numstat" not in argv:
                (self.dst / self.name).write_bytes(b"mine-after-apply\n")
            return res

        with patch.object(Git, "_write", race):
            self.assertEqual(self.call("apply", args, 409, in_place=True)["error"], "conflict")
        self.assertEqual((self.dst / self.name).read_bytes(), b"mine-after-apply\n")

    def test_concurrent_edit_between_check_and_apply_survives_git_failure(self):
        args = self.prepare()
        write = Git._write

        def race(git, argv, *a, **kw):
            if argv[0] == "apply" and "--check" not in argv and "--numstat" not in argv:
                (self.dst / self.name).write_bytes(b"mine\n")
            return write(git, argv, *a, **kw)

        with patch.object(Git, "_write", race):
            self.assertEqual(self.call("apply", args, 409, in_place=True)["error"], "conflict")
        self.assertEqual((self.dst / self.name).read_bytes(), b"mine\n")
        self.assertFalse(self.target._adapter("target").turns)

    def test_rollback_preserves_concurrent_edits_and_undoes_other_files(self):
        for name in ("new", "untouched"):
            (self.src / name).write_bytes(b"new\n")
        self.git(self.src, "add", "--", "new", "untouched")
        args = self.prepare()

        def reject(req):
            for name in (self.name, "new"):
                (self.dst / name).write_bytes(b"edited\n")
            return {"accepted": False}

        with patch.object(self.target._adapter("target"), "start_turn", reject):
            self.assertEqual(self.call("apply", args, 409, in_place=True)["error"], "conflict")
        for name in (self.name, "new"):
            self.assertEqual((self.dst / name).read_bytes(), b"edited\n")
        self.assertFalse((self.dst / "untouched").exists())

    def test_conflict_and_rejected_start_preserve_existing_edits(self):
        (self.src / "sub").mkdir()
        (self.src / "sub/new").write_bytes(b"new\n")
        self.git(self.src, "add", "--", "sub/new")
        args = self.prepare()
        (self.dst / self.name).write_bytes(b"conflict\n")
        (self.dst / "local").write_bytes(b"mine")
        self.call("apply", args, 409, in_place=True)
        self.assertEqual((self.dst / self.name).read_bytes(), b"conflict\n")
        self.assertFalse((self.dst / "sub").exists())
        (self.dst / self.name).write_bytes(b"before\n")
        with patch.object(self.target._adapter("target"), "start_turn", return_value={"accepted": False}):
            self.call("apply", args, 409, in_place=True)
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

    def hub(self):
        hub = Gateway(data_dir=self.root / "hub", local_node=EmbeddedNode(self.target))
        self.token = os.urandom(32).hex()
        self.port = self.serve(GatewayServer(("127.0.0.1", 0), hub, token=self.token))
        return hub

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

    def test_patch_over_limit_inside_valid_envelope_returns_413_before_schema(self):
        self.hub()
        size = MAX_HANDOFF_PATCH_BYTES + 1
        row = record() | dict(patch_sha256="a" * 64, patch_bytes=size)
        args = TARGET | dict(handoff=row, patch="é" * (size // 2) + "x")
        request = args | dict(target_node_id="target")
        self.assertLess(len(encode_json(request)), MAX_HANDOFF_REQUEST_BYTES)
        self.assertEqual(self.call("apply", args, 413)["error"], "patch_too_large")
        self.assertEqual(self.http("handoff/apply", request, 413)["error"], "patch_too_large")

    def test_demo_transition_waits_for_dispatch_without_holding_hub_lock(self):
        hub = self.hub()
        args = PREPARE | dict(node_id="target", adapter_id="target", include_patch=False)
        entered, release, toggling, done = Event(), Event(), Event(), Event()
        request = hub.local.request

        def dispatch(*a):
            entered.set()
            self.assertTrue(release.wait(10))
            self.assertFalse(hub.demo_mode)
            return request(*a)

        def toggle():
            toggling.set()
            hub.toggle_demo(True)
            done.set()

        with patch.object(hub.local, "request", dispatch), ThreadPoolExecutor(2) as pool:
            post = pool.submit(self.http, "handoff/prepare", args, 200)
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(hub.lock.acquire(timeout=1))
                hub.lock.release()
                change = pool.submit(toggle)
                self.assertTrue(toggling.wait(5))
                self.assertFalse(done.wait(0.1))
            finally:
                release.set()
            post.result(10)
            change.result(10)
        self.assertTrue(hub.demo_mode)
        self.http("handoff/prepare", args, 403)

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
        self.assertNotIn("source_workspace_id", prepared)
        self.assertGreater(prepared["handoff"]["patch_bytes"], 4 << 20)
        prepared.pop("warnings")
        prepared.pop("provenance")
        local = prepared | TARGET | dict(target_node_id="target")
        self.assertEqual(self.http("handoff/apply", local | dict(use_worktree=False), 409)["error"],
                         "worktree_isolation_required")
        applied = self.http("handoff/apply", local, 200)
        self.assertTrue(applied["worktree_branch"].startswith("hyperade/ho-"))
        self.assertEqual((Path(applied["workspace_id"]) / self.name).read_bytes(), data)
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
        (self.src / self.name).write_bytes(b"before\n")
        back = prepared | dict(target_node_id="source", adapter_id="source", workspace_id="src")
        result = self.http("handoff/apply", back | dict(patch=back["patch"] + "!"), 409)
        self.assertEqual(result["error"], "patch_sha256_mismatch")
        reused = self.http("handoff/apply", back | dict(use_worktree=False), 200)
        self.assertEqual(reused["workspace_id"], "src")
        self.assertNotIn("worktree_branch", reused)
        self.assertEqual((self.src / self.name).read_bytes(), data)

    def test_private_paths_sanitized_on_prepare_and_apply_without_changing_patch(self):
        repo_file = str(self.src / "sub" / "a.py")
        args = self.call("prepare", PREPARE | dict(
            done_items=[
                f"edited {repo_file} in {self.src}",
                r"read D:\example\repo\notes.txt",
                r"share \\server\share\file",
                "unix /srv/example/repo and file:///opt/secret/x",
            ],
            next_step="keep https://example.com/opt/x and /api/nodes/local",
        ), 200)
        ho = args["handoff"]
        self.assertEqual(ho["done_items"][0], "edited sub/a.py in .")
        self.assertEqual(ho["done_items"][1], "read <path>")
        self.assertEqual(ho["done_items"][2], "share <path>")
        self.assertEqual(ho["done_items"][3], "unix <path> and <path>")
        self.assertEqual(ho["next_step"], "keep https://example.com/opt/x and /api/nodes/local")
        self.assertEqual(verify_patch(ho, args["patch"]), args["patch"].encode())
        # Apply also scrubs newly injected private paths before building relay prompt.
        ho["open_questions"] = [r"D:\other\secret.txt", r"\\nas\priv\x", "/srv/private/repo", str(self.dst / "x.py")]
        self.call("apply", TARGET | dict(handoff=ho, patch=args["patch"]), 200)
        prompt = self.target._adapter("target").turns[-1].prompt
        for leaked in ("D:\\\\other", "secret.txt", "nas", "priv", "/srv/private"):
            self.assertNotIn(leaked, prompt)
        self.assertIn("x.py", prompt)
        self.assertIn("https://example.com/opt/x", prompt)
        self.assertIn("/api/nodes/local", prompt)

    def test_worktree_reuse_requires_server_verified_same_origin(self):
        hub = self.hub()
        args = self.prepare()
        # Direct node call with use_worktree=False (even with forged header) is rejected.
        self.assertEqual(self.call("apply", args | dict(use_worktree=False), 409)["error"],
                         "worktree_isolation_required")
        self.assertEqual(self.call("apply", args | dict(use_worktree=False), 409,
                                   headers={"X-HyperADE-Handoff-Same-Workspace": "1"})["error"],
                         "worktree_isolation_required")
        # Omitted use_worktree creates an isolated hyperade/ho-* worktree.
        res = self.call("apply", args, 200)
        self.assertTrue(res["worktree_branch"].startswith("hyperade/ho-"))
        self.assertEqual((self.dst / self.name).read_bytes(), b"before\n")
        # Client cannot pass verified_same_workspace or forge the internal header via Hub.
        unprepared = args | dict(target_node_id="target", use_worktree=False)
        self.assertEqual(self.http("handoff/apply", unprepared | dict(verified_same_workspace=True), 400)["error"],
                         "invalid_request")
        self.assertEqual(self.http("handoff/apply", unprepared, 409,
                                   headers={HEADER_TOKEN: self.token, "X-HyperADE-Handoff-Same-Workspace": "1"})["error"],
                         "worktree_isolation_required")
        # Prepare on target via Hub; wrong workspace or changed identity is rejected, exact match succeeds.
        (self.dst / self.name).write_bytes(b"changed\n")
        prep = self.http("handoff/prepare", dict(node_id="target", adapter_id="target", thread_id="one",
                                                 done_items=["ok"], next_step="go", include_patch=False), 200)
        self.assertNotIn("source_workspace_id", prep)
        self.assertNotIn("source_root_sha256", prep)
        prep.pop("warnings")
        prep.pop("provenance")
        other_ws = prep | dict(target_node_id="target", adapter_id="target", workspace_id="other", use_worktree=False)
        self.assertEqual(self.http("handoff/apply", other_ws, 409)["error"], "worktree_isolation_required")
        same = prep | dict(target_node_id="target", adapter_id="target", workspace_id="dst", use_worktree=False)
        with patch.object(hub, "_node_identity", return_value="local:new-inst"):
            self.assertEqual(self.http("handoff/apply", same, 409)["error"], "worktree_isolation_required")
        ok = self.http("handoff/apply", same, 200)
        self.assertEqual(ok["workspace_id"], "dst")
        self.assertNotIn("worktree_branch", ok)

    def test_revb_path_sanitization_and_origin_binding(self):
        # Rev-B #10: prefixed/general/quoted paths are scrubbed; /api/users/42 and https://.../users/42 survive.
        quoted_repo = str(self.src / "my dir" / "note.txt")
        prep = self.call("prepare", PREPARE | dict(
            done_items=[
                "cwd:/srv/client/private.txt",
                "log=/projects/acme/build.log",
                'see "/my dir/file.txt" and \'/other dir/a.txt\' and "D:\\my dir\\file.txt"',
                f'keep "{quoted_repo}" and ~/work/ok',
            ],
            next_step="keep /api/users/42 https://example.test/users/42 and https://u:p@example.test/users/42",
        ), 200)
        ho = prep["handoff"]
        self.assertEqual(ho["done_items"][0], "cwd:<path>")
        self.assertEqual(ho["done_items"][1], "log=<path>")
        self.assertEqual(ho["done_items"][2], 'see "<path>" and \'<path>\' and "<path>"')
        self.assertEqual(ho["done_items"][3], 'keep "my dir/note.txt" and ~/work/ok')
        self.assertEqual(ho["next_step"],
                         "keep /api/users/42 https://example.test/users/42 and https://example.test/users/42")
        self.assertEqual(verify_patch(ho, prep["patch"]), prep["patch"].encode())

        # Rev-B #12: prepare rejects workspace_id overriding a bound thread workspace.
        other_repo = self.root / "other-repo"
        shutil.copytree(self.src, other_repo)
        src_adapter = self.source._adapter("source")
        src_adapter.workspaces = [*src_adapter.list_workspaces(), {"id": "other", "name": "Other", "path": str(other_repo)}]
        with patch.object(src_adapter, "list_workspaces", return_value=src_adapter.workspaces):
            self.assertEqual(self.call("prepare", PREPARE | dict(workspace_id="other"), 409)["error"],
                             "repo_ref_mismatch")

        # Rev-B #11/#12: two adapters sharing workspace_id pointing to different roots cannot reuse in place.
        hub = self.hub()
        alt = FakeAdapter("alt", other_repo)
        alt.list_workspaces = lambda: [{"id": "dst", "name": "AltDst", "path": str(other_repo)}]
        self.target._attach("alt", alt)
        p2 = self.http("handoff/prepare", dict(node_id="target", adapter_id="target", thread_id="one",
                                               done_items=["ok"], next_step="go", include_patch=False), 200)
        p2.pop("warnings")
        p2.pop("provenance")
        self.assertEqual(self.http("handoff/apply",
                                   p2 | dict(target_node_id="target", adapter_id="alt",
                                             workspace_id="dst", use_worktree=False), 409)["error"],
                         "worktree_isolation_required")

        # Rev-B #12: Hub prepare missing source_workspace_id fails closed (no fallback to client workspace_id).
        fake_resp = encode_json(dict(handoff=p2["handoff"] | dict(handoff_id="no_origin_id_1234"), patch=None, warnings=[]))
        with patch.object(self.target, "request", return_value=(200, {"Content-Type": "application/json"}, fake_resp)):
            self.http("handoff/prepare", dict(node_id="target", adapter_id="target", thread_id="one",
                                              workspace_id="dst", done_items=["ok"], next_step="go",
                                              include_patch=False), 200)
        self.assertEqual(self.http("handoff/apply",
                                   dict(handoff=p2["handoff"] | dict(handoff_id="no_origin_id_1234"), patch=None,
                                        target_node_id="target", adapter_id="target",
                                        workspace_id="dst", use_worktree=False), 409)["error"],
                         "worktree_isolation_required")

        # Rev-B #12: paired mesh unpair clears recorded handoff origins.
        peer_node = Mock(peer={"id": "peer1", "public_key": "pk1", "name": "P1"}, adapters={"target": {}})
        peer_node._hub_conn_id = 1
        peer_node.revoke.return_value = True
        hub.remote["peer1"] = peer_node
        ident = hub._node_identity("peer1", peer_node)
        self.assertTrue(ident.startswith("mesh:peer1:pk1:"))
        hub.record_handoff_origin("mesh_ho_1", "peer1", ident, "ws", peer_node,
                                  repo_ref=p2["handoff"]["repo_ref"], patch_sha256=None)
        self.assertTrue(hub.verify_handoff_origin("mesh_ho_1", "peer1", ident, "ws",
                                                  repo_ref=p2["handoff"]["repo_ref"], patch_sha256=None))
        hub.unpair_node("peer1")
        self.assertFalse(hub.verify_handoff_origin("mesh_ho_1", "peer1", ident, "ws",
                                                   repo_ref=p2["handoff"]["repo_ref"], patch_sha256=None))

        # Rev-B R1 #13: D:/api/... and url|D:\... and query drive paths are scrubbed; /api/users/42 & URLs survive.
        p3 = self.call("prepare", PREPARE | dict(
            done_items=[
                "win D:/api/private/report.txt",
                r"pipe https://example.test/x|D:\secret\a.txt",
                r"q https://example.test/a?p=D:\secret\x",
            ],
            next_step="keep /api/users/42 and https://example.test/users/42",
        ), 200)
        ho3 = p3["handoff"]
        self.assertEqual(ho3["done_items"][0], "win <path>")
        self.assertEqual(ho3["done_items"][1], "pipe https://example.test/x|<path>")
        self.assertEqual(ho3["done_items"][2], "q https://example.test/a?p=<path>")
        self.assertEqual(ho3["next_step"], "keep /api/users/42 and https://example.test/users/42")
        self.assertEqual(verify_patch(ho3, p3["patch"]), p3["patch"].encode())

        # Rev-B R1 #14: unbound thread (_thread_workspace is None) never registers same-workspace origin.
        tgt_adapter = self.target._adapter("target")
        with patch.object(tgt_adapter, "get_thread", return_value=dict(id="unbound", running=False, messages=[])):
            u_prep = self.http("handoff/prepare", dict(node_id="target", adapter_id="target", thread_id="unbound",
                                                       workspace_id="dst", done_items=["ok"], next_step="go",
                                                       include_patch=False), 200)
            # Direct Node prepare with origin header also omits source_workspace_id when unbound.
            raw_st, _, raw_body = self.target.request(
                "POST", "/node/v1/handoff/prepare", {"X-HyperADE-Handoff-Origin": "1"},
                encode_json(dict(adapter_id="target", thread_id="unbound", workspace_id="dst",
                                 done_items=["ok"], next_step="go", include_patch=False)),
            )
            self.assertEqual(raw_st, 200)
            self.assertNotIn("source_workspace_id", json.loads(raw_body))
        u_ho = u_prep["handoff"]
        self.assertNotIn(u_ho["handoff_id"], self.target._handoff_origins)
        self.assertEqual(self.call("apply", dict(adapter_id="target", workspace_id="dst",
                                                 handoff=u_ho, use_worktree=False), 409)["error"],
                         "worktree_isolation_required")
        self.assertEqual(self.http("handoff/apply", dict(target_node_id="target", adapter_id="target",
                                                         workspace_id="dst", handoff=u_ho, use_worktree=False),
                                   409)["error"], "worktree_isolation_required")
        # Isolated worktree handoff from an unbound thread still succeeds.
        iso = self.http("handoff/apply", dict(target_node_id="target", adapter_id="target",
                                              workspace_id="dst", handoff=u_ho, use_worktree=True), 200)
        self.assertTrue(iso["worktree_branch"].startswith("hyperade/ho-"))

        # Rev-B R1b #6: URL query/fragment private paths scrubbed & no nested placeholder on /api/open?url=...
        p4 = self.call("prepare", PREPARE | dict(
            done_items=[
                "https://example.test/open?src=file:///projects/acme/build.log",
                "https://example.test/open?p=/srv/secret/x&ok=1",
                "https://example.test/open?p=%2Fsrv%2Fsecret%2Fx",
                "/api/open?url=https://example.test/x",
                "/api/open?p=/srv/secret/x",
            ],
            next_step="keep https://example.test/users/42",
        ), 200)
        ho4 = p4["handoff"]
        self.assertEqual(ho4["done_items"][0], "https://example.test/open?src=<path>")
        self.assertEqual(ho4["done_items"][1], "https://example.test/open?p=<path>&ok=1")
        self.assertEqual(ho4["done_items"][2], "https://example.test/open?p=<path>")
        self.assertEqual(ho4["done_items"][3], "/api/open?url=https://example.test/x")
        self.assertEqual(ho4["done_items"][4], "/api/open?p=<path>")
        self.assertEqual(ho4["next_step"], "keep https://example.test/users/42")
        self.assertNotIn("HYPMASK", str(ho4))
        self.assertEqual(verify_patch(ho4, p4["patch"]), p4["patch"].encode())
