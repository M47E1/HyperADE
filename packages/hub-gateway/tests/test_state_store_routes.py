"""Authenticated Hub HTTP, actual SQLite, and synthetic node/notification transports."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread, current_thread
from time import monotonic, time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.remote import CursorReset, PREFIX, RemoteNode, reply
from hyperade_hub_gateway.server import GatewayServer
from hyperade_loopback_auth.fs import write_private
from hyperade_notify import normalize_agent_event
from hyperade_protocol import encode_json
from hyperade_state_store import StateStore, artifacts, db as store_db, events, inbox, search, tasks
from test_hub_gateway import TOKEN, read_events, request, running


AGENT = "/api/nodes/local/agents/codex"
CLIPS = "/api/drop/clips"
CHANNEL = {"type": "webhook", "url": "https://example.test"}


def frame(kind, thread_id="thread", *, adapter_id="codex", **payload):
    return dict(type=kind, ts=utc_now(), node_id="local", adapter_id=adapter_id,
                thread_id=thread_id, payload=payload)


def turn(kind, thread_id="thread", **payload):
    return frame("turn." + kind, thread_id, **payload)


class StateRoutes(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @contextmanager
    def hub(self, handler=None, *, adapters=None, **kwargs):
        node = UnavailableNode()
        if handler:
            node.request = handler
        if adapters is not None:
            node.adapters = adapters
            node.events = lambda since: ()
        # No paired peer or on-disk identity in this fixture, including demo switches.
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            gateway = Gateway(data_dir=self.root, local_node=node, **kwargs)
            with running(GatewayServer(("127.0.0.1", 0), gateway, token=TOKEN)) as server:
                self.port = server.server_port
                yield gateway

    def api(self, method, path, body=None, status=200, **kwargs):
        actual, _, raw = request(self.port, method, path, body, **kwargs)
        self.assertEqual(actual, status, raw[:256])
        return json.loads(raw)

    def tasks(self, query=""):
        return self.api("GET", "/api/tasks" + query)["tasks"]

    def search(self, q, **filters):
        return self.api("GET", "/api/search?" + urlencode(dict(q=q, **filters)))["results"]

    def test_global_search_http_reads_filters_and_literal_queries(self):
        row = dict(id="chat", title="Beacon", workspace_id="ws")
        node = Mock(return_value=reply({"threads": [row]}))
        with self.hub(node):
            self.api("GET", "/api/search?q=secret", status=401, auth=False)
            self.api("POST", "/api/search", {}, 404)
            for query in ("q=" + "a" * 257, "q=x&q=y", "node_id=../x", "adapter_id=a/b", "limit=oops", "extra=x"):
                self.api("GET", "/api/search?" + query, status=400)
            self.assertEqual(self.api("GET", "/api/search"), {"results": []})
            self.api("GET", AGENT + "/threads?cursor=0")
            self.assertEqual(self.search("Beacon")[0]["thread_id"], "chat")
            node.return_value = reply([{"id": "ws", "name": "Harbor"}])
            self.api("GET", AGENT + "/workspaces")
            self.assertEqual(self.search("Harbor")[0]["title"], "Beacon")
            node.return_value = reply(dict(row, messages=[dict(role="user", text=f"detail {i}") for i in range(110)]))
            self.api("GET", AGENT + "/threads/chat")
            for q in ('"foo OR * (', "NEAR/", "NOT", '"', "(", ")", "col:val", "title:*", "x\0y", "   "):
                self.assertEqual(self.search(q), [])
            self.assertEqual(len(self.search("detail")), 30)
            self.assertEqual(len(self.search("detail", limit=999)), 100)
            self.assertEqual(len(self.search("detail", limit=-1)), 1)
            self.assertEqual(len(self.search("detail", node_id="local", adapter_id="codex", limit=2)), 2)
            self.assertFalse(self.search("detail", adapter_id="other"))
            self.assertFalse(self.search("detail", node_id="peer"))
            self.assertEqual(node.call_count, 3)

    def test_search_live_turn_and_index_failure_do_not_interrupt_dispatch(self):
        node = Mock(return_value=reply({"thread_id": "thread", "turn_id": "one"}))
        with self.hub(node) as hub:
            self.api("POST", AGENT + "/turns", {"prompt": "locate the archive"})
            hub._publish(turn("delta", turn_id="one", delta="identified"), demo=False)
            self.assertEqual(self.search("archive")[0]["thread_id"], "thread")
            self.assertEqual(self.search("identified")[0]["adapter_id"], "codex")
            cursor = hub.log.cursor()
            with (patch("hyperade_state_store.search.index_event", side_effect=sqlite3.OperationalError("busy")),
                  self.assertLogs("hyperade_state_store.search", "WARNING")):
                hub._publish(turn("completed", turn_id="one", text="done"), demo=False)
                self.assertEqual(self.api("POST", AGENT + "/turns", {"prompt": "again"})["thread_id"], "thread")
            self.assertEqual(read_events(self.port, f"/api/events?since={cursor}", 1)[0]["type"], "turn.completed")
            with (patch("hyperade_state_store.search.index_thread", side_effect=sqlite3.OperationalError("busy")),
                  self.assertLogs("hyperade_state_store.search", "WARNING")):
                node.return_value = reply({"id": "thread", "messages": []})
                self.assertEqual(self.api("GET", AGENT + "/threads/thread")["id"], "thread")
            hub.toggle_demo(True)
            self.assertFalse(self.search("archive"))
            hub.toggle_demo(False)
            self.assertTrue(self.search("archive"))

    def test_out_of_order_reads_at_same_cursor_and_large_passthrough(self):
        path = AGENT + "/threads/chat"
        newer = reply(dict(id="chat", messages=[dict(role="assistant", text="newest")]))
        older = reply(dict(id="chat", messages=[dict(role="assistant", text="stale")]))

        def delayed(*args):
            node.side_effect = None
            node.return_value = newer
            hub.read_agent("local", hub.local, PREFIX + "/agents/codex/threads/chat")
            return older

        node = Mock(side_effect=delayed)
        with self.hub(node) as hub:
            self.assertEqual(json.loads(request(self.port, "GET", path)[2]), {
                **json.loads(older[2]),
                "usage_summary": {
                    "turns_with_metrics": 0, "has_tokens": False,
                    "has_input_tokens": False, "has_output_tokens": False,
                    "total_input_tokens": 0, "total_output_tokens": 0,
                    "total_duration_ms": 0.0, "total_files_changed": 0,
                    "last_model": None, "last_effort": None,
                },
                "quota_hint": {"is_quota_error": False, "suggested_adapters": [], "reason": None},
            })
            self.assertFalse(self.search("stale"))
            self.assertTrue(self.search("newest"))
            for raw in (b"not json", b'{"messages":[],"text":"' + b"x" * (4 << 20) + b'"}'):
                node.return_value = (200, newer[1], raw)
                status, _, data = request(self.port, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(data, raw)
                self.api("POST", path + "/export", {"format": "html"}, 502)
            self.assertTrue(self.search("newest"))

    def test_malformed_reads_do_not_replace_the_index_or_kill_reconciliation(self):
        path = AGENT + "/threads/thread"
        node = Mock(return_value=reply(dict(messages=[dict(role="user", text="original")])))
        with self.hub(node) as hub:
            self.api("GET", path)
            for data in ([], None, {"messages": {}}, {"messages": [None]}, {"messages": [{"blocks": [1]}]}):
                node.return_value = reply(data)
                self.assertEqual(self.api("GET", path), data)
                self.api("POST", path + "/export", {"format": "html"}, 502)
            self.assertTrue(self.search("original"))
            hub.log.add(turn("started"))
            with hub.store.transaction() as db:
                pending = tasks.pending(db)
            retry, done = Event(), Event()
            reconcile = hub._reconcile_task

            def observe(task):
                result = reconcile(task)
                (done if result else retry).set()
                return result

            with patch.object(hub, "_reconcile_task", observe):
                hub._start_reconciliation(pending)
                self.assertTrue(retry.wait(2))
                node.return_value = reply(dict(messages=[], running=False))
                with (patch.object(search, "index_thread", side_effect=TypeError("invalid row")),
                      self.assertLogs("hyperade_state_store.search", "WARNING")):
                    hub._reconcile_wake.set()
                    self.assertTrue(done.wait(2))
                self.assertTrue(hub._reconciler.is_alive())
                self.assertEqual(self.tasks()[0]["state"], "DONE")

    def test_receipt_wins_over_a_detail_read_started_before_submission_at_same_cursor(self):
        def handle(method, *_):
            if method == "POST":
                return reply(dict(thread_id="thread", turn_id="new"))
            self.api("POST", AGENT + "/turns", {"prompt": "newprompt"})
            return reply(dict(id="thread", messages=[]))

        with self.hub(handle) as hub:
            hub.read_agent("local", hub.local, PREFIX + "/agents/codex/threads/thread")
            self.assertEqual(hub.log.cursor(), 0)
            self.assertEqual(len(self.search("newprompt")), 1)

    def test_list_and_workspace_http_reads_have_independent_ordering(self):
        node = Mock()
        with self.hub(node) as hub:
            for resource, old, new in (
                    ("threads", {"threads": [{"id": "t", "title": "oldtitle"}]},
                     {"threads": [{"id": "t", "title": "newtitle", "workspace_id": "ws"}]}),
                    ("workspaces", [{"id": "ws", "name": "oldname"}], [{"id": "ws", "name": "newname"}])):
                def delayed(*args):
                    node.side_effect = None
                    node.return_value = reply(new)
                    self.api("GET", AGENT + "/" + resource)
                    return reply(old)

                node.side_effect = delayed
                hub.read_agent("local", hub.local, PREFIX + "/agents/codex/" + resource)
            self.assertFalse(self.search("oldtitle"))
            self.assertFalse(self.search("oldname"))
            self.assertEqual(self.search("newtitle")[0]["workspace_name"], "newname")

    def test_remote_adapter_policy_applies_before_limit_even_while_offline(self):
        with self.hub() as hub:
            hub.remote["desk"] = Mock(allowlist={"codex"}, adapters={})
            hub.registry["nodes"].append(dict(id="offline", adapters=["claude-code"]))
            with hub.store.transaction() as db:
                for node, adapter in (("local", "custom"), ("desk", "codex"), ("offline", "claude-code"),
                                      ("desk", "claude-code"), ("offline", "codex")):
                    search.index_thread(db, node, adapter, dict(id="t", title="needle"))
            self.assertEqual([(r["node_id"], r["adapter_id"]) for r in self.search("needle", limit=3)],
                             [("offline", "claude-code"), ("desk", "codex"), ("local", "custom")])
            self.assertFalse(self.search("needle", node_id="offline", adapter_id="codex"))
            hub.remote["desk"].allowlist = set()
            self.assertFalse(self.search("needle", node_id="desk"))

    def test_stream_batches_and_turn_end_flush_off_the_publish_thread(self):
        flushed, writers = Event(), []
        flush = search.flush

        def observe(db):
            flush(db)
            writers.append(current_thread())
            flushed.set()

        with self.hub() as hub, patch.object(search, "flush", observe):
            for _ in range(128):
                hub._publish(turn("delta", delta="word "), demo=False)
            self.assertTrue(flushed.wait(2))
            flushed.clear()
            hub._publish(turn("delta", delta="before "), demo=False)
            hub._publish(turn("checkpoint"), demo=False)
            self.assertTrue(flushed.wait(2))
            flushed.clear()
            hub._publish(turn("delta", delta="tail"), demo=False)
            hub._publish(turn("completed"), demo=False)
            self.assertTrue(flushed.wait(2))
            self.assertNotIn(current_thread(), writers)
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT body FROM messages_index").fetchone()[0], "word " * 128 + "before tail")
                self.assertFalse(db.execute("SELECT * FROM search_fragments").fetchall())

    def _v7_mesh_history(self):
        with closing(sqlite3.connect(self.root / "state.db")) as db, db:
            db.create_function("strip_artifacts", 1, search.strip_artifacts)
            db.create_function("strip_event", 1, artifacts.strip_event)
            db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
            for version, statements in enumerate(store_db._MIGRATIONS[:7], 1):
                for sql in statements:
                    db.execute(sql)
                db.execute("INSERT INTO schema_version VALUES (?)", (version,))
            event = dict(turn("completed"), node_id="desk")
            db.execute("""INSERT INTO events(ts,node_id,adapter_id,thread_id,type,payload_json)
                          VALUES (?, 'desk','codex','thread','turn.completed',?)""", (time(), json.dumps(event)))
            db.execute("""INSERT INTO tasks(node_id,adapter_id,thread_id,state,created_at,updated_at)
                          VALUES ('worker','codex','thread','DONE',?,?)""", (time(), time()))
            db.execute("""INSERT INTO search_threads(node_id,adapter_id,thread_id,title)
                          VALUES ('ephemeral-a','codex','thread','preserved')""")
            db.execute("INSERT INTO messages_index(thread,slot,body) SELECT id,'meta',title FROM search_threads")
        return event

    def test_missing_registry_after_v7_upgrade_reserves_history_without_generations(self):
        event = self._v7_mesh_history()
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING") as logs, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"desk", "worker", "ephemeral-a"})
            self.assertFalse(hub._pending_mesh_cleanup)
            self.assertIn(hub.registry_warning, "\n".join(logs.output))
            self.assertEqual(hub.pair_node({})[0], 503)
            with patch.object(hub.ssh_nodes, "_start") as start, patch.object(hub.ssh_nodes, "_result"):
                for node in hub._recovering_mesh_ids:
                    with self.assertRaises(AdapterError) as blocked:
                        hub.ssh_nodes.connect(dict(id=node, name="SSH", host="example.test"))
                    self.assertEqual(blocked.exception.code, "node_id_already_registered")
                start.assert_not_called()
            hello = dict(initiator="ephemeral-a", responder="local", timestamp=0, nonce="", ephemeral="", signature="")
            with patch.object(hub.ephemeral, "_find_invite"), self.assertRaises(AdapterError) as blocked:
                hub.ephemeral.connect(json.dumps(dict(invite_token="", public_key="", client_hello=hello)).encode(), "peer")
            self.assertEqual(blocked.exception.code, "node_id_in_use")
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT * FROM node_generations").fetchall())
                self.assertEqual(json.loads(events.replay(db, 0)[0]["payload_json"]), event)
                self.assertEqual(tasks.list_tasks(db, node_id="worker")[0]["state"], "DONE")
                self.assertEqual(search.query(db, "preserved")[0]["node_id"], "ephemeral-a")

    def test_missing_registry_never_assigns_v7_history_to_same_named_ssh_entries(self):
        event = self._v7_mesh_history()
        pending = dict(id="desk", name="SSH", host="example.test", registration_id="a" * 32, pending_removal=True)
        active = dict(id="worker", name="Worker", host="worker.test", registration_id="b" * 32)
        other = dict(active, id="newbox", host="new.test")
        del other["registration_id"]  # Backfill on another entry must preserve the quarantined records.
        path = self.root / "ssh-nodes.json"
        write_private(path, json.dumps(dict(schema=1, nodes=[pending, active, other])).encode())
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._purge_revoked") as purge, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"desk", "worker", "ephemeral-a"})
            purge.assert_not_called()
            self.assertTrue(hub.ssh_nodes.is_blocked("desk"))
            self.assertTrue(hub.ssh_nodes.is_blocked("worker"))
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0].spec["id"], "newbox")
            saved = json.loads(path.read_bytes())["nodes"]
            self.assertIn(pending, saved)
            self.assertIn(active, saved)
            self.assertEqual(len(saved), 3)
            with hub.store.transaction() as db:
                self.assertEqual(json.loads(events.replay(db, 0)[0]["payload_json"]), event)
                self.assertEqual(db.execute("SELECT node_generation FROM tasks WHERE node_id='worker'").fetchone()[0], "")
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            with self.assertRaises(AdapterError):
                hub.ssh_nodes._purge_revoked("desk", pending["registration_id"])
            with hub.store.transaction() as db:
                self.assertEqual(json.loads(events.replay(db, 0)[0]["payload_json"]), event)
                self.assertEqual(tasks.list_tasks(db, node_id="worker")[0]["state"], "DONE")

    def test_missing_registry_excludes_local_system_and_known_ssh_history(self):
        spec = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        write_private(self.root / "ssh-nodes.json", json.dumps(dict(schema=1, nodes=[spec])).encode())
        # Register against the empty store before the first read; a later event alone is not proof.
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._node_generation("sshbox"), spec["registration_id"])
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            for node in ("local", "hub", "system"):
                events.append(db, dict(frame("mesh.updated", adapter_id="system"), node_id=node))
            events.append(db, dict(frame("approval.external", adapter_id="mcp"), node_id="hub"))
            events.append(db, dict(turn("started", turn_id="one"), node_id="sshbox"),
                          node_generation=spec["registration_id"])
            search.index_thread(db, "sshbox", "codex", dict(id="thread", title="ssh history"))
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_called_once()
            self.assertTrue(hub._registry_authoritative)
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertIsNone(hub.registry_warning)
            self.assertEqual(hub._node_generation("sshbox"), spec["registration_id"])

    def test_ssh_search_only_restart_allows_first_mesh_pair(self):
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            manager, client = hub.ssh_nodes, Mock()

            def register(link, accept):
                link.agent = SimpleNamespace(digest="f" * 64, rolled_back=False)
                with patch.object(manager, "_authenticate"), patch.object(link.stop, "wait", return_value=True):
                    manager._monitor(link, client, Mock())

            with patch.object(manager, "_start", side_effect=register), patch.object(hub, "_pump"), \
                    patch.object(hub, "_mesh_changed"):
                spec = manager.connect(dict(id="sshbox", name="SSH", host="example.test"))
            client.request.side_effect = [reply({"threads": [dict(id="thread", title="SSH reading")]}),
                                          reply([dict(id="w", name="Library")])]
            for resource in ("threads", "workspaces"):
                hub.read_agent("sshbox", client, PREFIX + "/agents/codex/" + resource)
        self.assertFalse((self.root / "nodes.json").exists())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_called_once()
            self.assertEqual(hub._node_generation("sshbox"), spec["registration_id"])
            self.assertFalse(hub.ssh_nodes._deferred)
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertIsNone(hub.registry_warning)
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT 1 FROM events").fetchone())
                self.assertFalse(db.execute("SELECT 1 FROM tasks").fetchone())
                self.assertEqual(search.query(db, "reading")[0]["node_id"], "sshbox")
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "Library")
            peer = dict(id="desk", name="Desk", tailscale_ip="100.64.0.9", port=18090,
                        public_key="ed25519:" + "A" * 43)
            with patch.object(hub, "discover_nodes", return_value={"self": {"tailscale_ip": "100.64.0.1"}}), \
                    patch.object(hub, "pair", return_value=peer), patch.object(hub, "_connect"):
                self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 201)

    def _v100_ssh_search(self):
        # Build the shipped v15 schema directly, before any additive search tables exist.
        database = self.root / "state.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.row_factory = sqlite3.Row
            db.create_function("strip_artifacts", 1, artifacts.strip_artifacts)
            db.create_function("strip_event", 1, artifacts.strip_event)
            db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
            for version, statements in enumerate(store_db._MIGRATIONS[:15], 1):
                for sql in statements:
                    db.execute(sql)
                db.execute("INSERT INTO schema_version VALUES (?)", (version,))
            search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Original"))
            search.index_workspaces(db, "sshbox", "codex", [dict(id="w", name="Library")])
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='ssh_search_owners'").fetchone())
        info = database.stat()
        spec = dict(id="sshbox", name="SSH", host="example.test", port=22, registration_id="a" * 32)
        identity = [info.st_dev, info.st_ino, "sshbox", spec["registration_id"], "example.test", 22, None]
        path = self.root / "ssh-nodes.json"
        write_private(path, encode_json(dict(schema=1, nodes=[spec],
                                            search_owners={"sshbox": sha256(encode_json(identity)).hexdigest()})))
        return path

    def test_v100_ssh_only_upgrade_preserves_owner_search_and_removal(self):
        path = self._v100_ssh_search()
        original = path.read_bytes()
        self.assertFalse((self.root / "nodes.json").exists())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_called_once()
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertIsNone(hub.registry_warning)
            self.assertNotIn("sshbox", hub._unowned_search_ids)
            self.assertEqual(path.read_bytes(), original)
            with hub.store.transaction() as db:
                self.assertEqual(search.ssh_owner(db, "sshbox")[0], "a" * 32)
                self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "Library")
        self._assert_owned_ssh_search_and_removal()

    def test_v100_upgrade_waits_for_a_complete_registry(self):
        path = self._v100_ssh_search()
        original = path.read_bytes()
        write_private(self.root / "nodes.json", encode_json(dict(
            schema=1, hub={"ingress_mode": "tailscale-direct"}, nodes=[])))
        path.unlink()
        for damaged in (False, True):
            if damaged:
                write_private(path, b"{")
            with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
                self.assertIn("sshbox", hub._unowned_search_ids)
                self.assertIsNone(search.ssh_owner(db, "sshbox"))
                self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())
        write_private(path, original)
        self._assert_owned_ssh_search_and_removal()

    def _owned_ssh_search(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test")
        write_private(path, json.dumps(dict(schema=1, nodes=[spec])).encode())
        write_private(self.root / "nodes.json", json.dumps(dict(
            schema=1, hub={"ingress_mode": "tailscale-direct"}, nodes=[])).encode())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn("sshbox", json.loads(path.read_bytes())["search_owners"])
            with hub.store.transaction() as db:
                search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Original"))
                search.index_workspaces(db, "sshbox", "codex", [dict(id="w", name="Library")])
        return path

    def test_first_ssh_claim_rolls_back_the_batch_on_registry_write_failure(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        original = encode_json(dict(schema=1, nodes=[spec, dict(id="new", name="New", host="new.test")]))
        write_private(path, original)
        with patch("hyperade_hub_gateway.ssh_nodes.write_private", side_effect=OSError("full")), \
                patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_not_called()
            self.assertTrue(hub.ssh_nodes.load_error)
            self.assertEqual(path.read_bytes(), original)
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT 1 FROM ssh_search_owners").fetchone())
        for _ in range(2):
            with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start", side_effect=lambda link: link.ready.set()) as start, \
                    closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
                self.assertEqual(start.call_count, 2)
                self.assertEqual(hub.ssh_nodes.generation("sshbox"), spec["registration_id"])
                self.assertEqual(hub.ssh_nodes.snapshot_ownership()[1], {"sshbox", "new"})
                self.assertEqual(hub.ssh_nodes.reconnect("sshbox")["registration_id"], spec["registration_id"])

    def test_db_bound_ssh_repairs_only_an_absent_stamp_for_the_exact_live_registration(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test", port=22, registration_id="a" * 32)
        original = encode_json(dict(schema=1, nodes=[spec]))
        write_private(path, original)
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            stamp = hub.ssh_nodes._search_stamp(spec)
        for row, owners in ((dict(spec, host="other.test"), {}), (dict(spec, registration_id="b" * 32), {}),
                            (spec, {"sshbox": "0" * 64})):
            invalid = encode_json(dict(schema=1, nodes=[row], search_owners=owners))
            write_private(path, invalid)
            with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                    closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
                start.assert_not_called()
                self.assertIsNone(hub.ssh_nodes.generation("sshbox"))
                self.assertEqual(path.read_bytes(), invalid)
        # Reproduce a prior release's DB-only commit, both before and after indexing.
        for _ in range(2):
            write_private(path, original)
            with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                    closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
                start.assert_called_once()
                self.assertEqual(json.loads(path.read_bytes())["search_owners"], {"sshbox": stamp})
                self.assertEqual(hub.ssh_nodes.generation("sshbox"), spec["registration_id"])
                self.assertNotIn("sshbox", hub._unowned_search_ids)
                with hub.store.transaction() as db:
                    search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Original"))
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            tasks.revoke_node(db, "sshbox", spec["registration_id"])
        write_private(path, original)
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_not_called()
            self.assertIn("sshbox", hub._unowned_search_ids)
            self.assertEqual(path.read_bytes(), original)

    def test_ssh_search_recovers_after_damaged_registry_is_repaired(self):
        path = self._owned_ssh_search()
        original = path.read_bytes()
        write_private(path, b"{")
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertTrue(hub.ssh_nodes.load_error)
            self.assertIn("sshbox", hub._unowned_search_ids)
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())
                self.assertTrue(search.query(db, "Original"))

        write_private(path, original)
        self._assert_owned_ssh_search_and_removal()

    def test_ssh_search_recovers_after_registry_missing_for_one_boot(self):
        path = self._owned_ssh_search()
        saved = path.rename(self.root / "ssh-nodes.saved")
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertFalse(path.exists())
            self.assertFalse(hub.ssh_nodes.load_error)
            self.assertIn("sshbox", hub._unowned_search_ids)
            with hub.store.transaction() as db:
                self.assertTrue(search.query(db, "Original"))
                with self.subTest(phase="missing"):
                    self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())

        saved.rename(path)
        self._assert_owned_ssh_search_and_removal()

    def _assert_owned_ssh_search_and_removal(self):
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub.ssh_nodes.snapshot_ownership()[1], {"sshbox"})
            client = hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertTrue(hub.search({"q": "Original"})["results"])
            client.request.return_value = reply({"threads": [dict(id="new", title="Fresh")]})
            hub.read_agent("sshbox", client, PREFIX + "/agents/codex/threads")
            self.assertTrue(hub.search({"q": "Fresh"})["results"])
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            with hub.store.transaction() as db:
                for table in ("search_threads", "search_workspaces", "messages_index", "search_quarantine"):
                    self.assertFalse(db.execute(f"SELECT 1 FROM {table}").fetchone(), table)

    def test_ssh_search_missing_first_read_rechecks_even_a_previously_quarantined_owner(self):
        path = self._owned_ssh_search()
        # Earlier Hubs persisted quarantine when the file was missing for one boot.
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            db.execute("INSERT INTO search_quarantine(node_id) VALUES ('sshbox')")
        with patch("hyperade_hub_gateway.ssh_nodes.read_private", side_effect=[FileNotFoundError(), path.read_bytes()]), \
                patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertTrue(hub.search({"q": "Original"})["results"])
            self.assertNotIn("sshbox", hub.log._unowned_search_ids)
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())

    def test_ssh_search_missing_registry_reuse_and_retirement_override_restored_stamp(self):
        path = self._owned_ssh_search()
        original = path.read_bytes()
        path.unlink()
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            def register(link, accept):
                hub.ssh_nodes._save(adding=link)
                link.saved = True
                link.ready.set()

            with patch.object(hub.ssh_nodes, "_start", side_effect=register):
                hub.ssh_nodes.connect(dict(id="sshbox", name="Other", host="other.test"))
            self.assertNotIn("sshbox", json.loads(path.read_bytes()).get("search_owners", {}))
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            with hub.store.transaction() as db:
                self.assertTrue(db.execute("SELECT 1 FROM ssh_search_retirements WHERE node_id='sshbox'").fetchone())

        # Restoring a backup cannot reverse an explicit retirement of the isolated index.
        write_private(path, original)
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertFalse(hub.search({"q": "Original"})["results"])
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            with hub.store.transaction() as db:
                self.assertTrue(search.query(db, "Original"))
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "Library")

    def test_ssh_search_revoked_registration_cannot_release_quarantine(self):
        path = self._owned_ssh_search()
        reg = json.loads(path.read_bytes())["nodes"][0]["registration_id"]
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            tasks.revoke_node(db, "sshbox", reg)
            db.execute("INSERT INTO search_quarantine(node_id) VALUES ('sshbox')")
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn("sshbox", hub._unowned_search_ids)
            with hub.store.transaction() as db:
                self.assertTrue(db.execute("SELECT 1 FROM search_quarantine WHERE node_id='sshbox'").fetchone())

    def test_revoked_backup_cannot_take_over_new_live_ssh_index(self):
        path = self._owned_ssh_search()
        backup = path.read_bytes()
        old = json.loads(backup)["nodes"][0]["registration_id"]
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
        path = self._owned_ssh_search()
        current = path.read_bytes()
        self.assertNotEqual(json.loads(current)["nodes"][0]["registration_id"], old)
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM revoked_generations WHERE node_id=? AND node_generation=?",
                                       ("sshbox", old)).fetchone())
        write_private(path, backup)
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub.ssh_nodes.snapshot_for_recovery()[1], set())
            self.assertIn("sshbox", hub._unowned_search_ids)
            client = hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertFalse(hub.search({"q": "Original"})["results"])
            client.request.side_effect = [reply({"threads": [dict(id="thread", title="Overwrite")]}),
                                          reply([dict(id="w", name="Overwrite")])]
            for resource in ("threads", "workspaces"):
                hub.read_agent("sshbox", client, PREFIX + "/agents/codex/" + resource)
            hub.log.add(dict(frame("thread.updated", title="Overwrite"), node_id="sshbox"), node_generation=old)
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            with hub.store.transaction() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT body FROM messages_index")], ["Original"])
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "Library")
        write_private(path, current)
        self._assert_owned_ssh_search_and_removal()

    def test_revoked_backup_cannot_write_the_first_row_of_a_live_reservation(self):
        path = self._owned_ssh_search()
        backup = path.read_bytes()
        old = json.loads(backup)["nodes"][0]["registration_id"]
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            hub.ssh_nodes.remove("sshbox")
        write_private(path, encode_json(dict(schema=1, nodes=[dict(id="sshbox", name="B", host="b.test")])))
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            current = path.read_bytes()
            owner = search.ssh_owner(db, "sshbox")
            self.assertNotEqual(owner[0], old)
            self.assertFalse(search.has_index(db, "sshbox"))

        write_private(path, backup)
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_not_called()
            self.assertIn("sshbox", hub.log._unowned_search_ids)
            client = hub.remote["sshbox"] = Mock(allowlist={"codex"})
            client.request.side_effect = [reply({"threads": [dict(id="t", title="Unwanted")]}),
                                          reply([dict(id="w", name="Unwanted")])]
            for resource in ("threads", "workspaces"):
                hub.read_agent("sshbox", client, PREFIX + "/agents/codex/" + resource)
            hub.log.add(dict(frame("thread.updated", title="Unwanted"), node_id="sshbox"), node_generation=old)
            self.assertFalse(hub.search({"q": "Unwanted"})["results"])
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            with hub.store.transaction() as db:
                self.assertFalse(search.has_index(db, "sshbox"))
                self.assertEqual(search.ssh_owner(db, "sshbox"), owner)
        write_private(path, current)
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            client = hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertFalse(hub.search({"q": "Unwanted"})["results"])
            client.request.return_value = reply({"threads": [dict(id="t", title="Fresh")]})
            hub.read_agent("sshbox", client, PREFIX + "/agents/codex/threads")
            self.assertTrue(hub.search({"q": "Fresh"})["results"])

    def test_removing_revoked_empty_ssh_allows_clean_same_boot_reuse(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        write_private(path, encode_json(dict(schema=1, nodes=[spec])))
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            tasks.revoke_node(db, "sshbox", spec["registration_id"])
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn("sshbox", hub._unowned_search_ids)
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            self.assertNotIn("sshbox", hub._unowned_search_ids)
            write_private(path, encode_json(dict(schema=1, nodes=[dict(spec, registration_id="b" * 32)])))
            hub.ssh_nodes.restore()
            self.assertEqual(hub.ssh_nodes.snapshot_ownership()[1], {"sshbox"})

    def test_removing_stale_ssh_preserves_other_owners_events_and_approvals(self):
        path = self._owned_ssh_search()
        current = path.read_bytes()
        spec = dict(json.loads(current)["nodes"][0], registration_id="a" * 32, host="old.test")
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            owner = search.ssh_owner(db, "sshbox")
            stamp = hub.ssh_nodes._search_stamp(spec)
            tasks.revoke_node(db, "sshbox", spec["registration_id"])
            events.append(db, dict(frame("thread.updated"), node_id="sshbox"), node_generation=owner[0])
            inbox.upsert_pending(db, source="adapter", kind="approval", request_id="keep",
                                 node_id="sshbox", adapter_id="codex", thread_id="thread")
        for owners in ({"sshbox": stamp}, {}):
            if not owners:
                (self.root / "nodes.json").unlink()  # Pure SSH: B's events are not missing Mesh history.
            write_private(path, encode_json(dict(schema=1, nodes=[spec], search_owners=owners)))
            with self.subTest(stamped=bool(owners)), patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                    closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, \
                    patch.object(hub, "_scrub_node_memory", wraps=hub._scrub_node_memory) as scrub:
                self.assertFalse(hub._recovering_mesh_ids)
                self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
                scrub.assert_not_called()
                with hub.store.transaction() as db:
                    self.assertTrue(db.execute("SELECT 1 FROM events WHERE node_id='sshbox' AND node_generation=?",
                                               (owner[0],)).fetchone())
                    self.assertEqual(inbox.pending_count(db), 1)
                    self.assertFalse(db.execute("SELECT 1 FROM ssh_search_retirements").fetchone())
                    self.assertEqual(search.ssh_owner(db, "sshbox"), owner)
        write_private(path, current)
        self._assert_owned_ssh_search_and_removal()

    def test_recomputed_stamp_cannot_release_foreign_or_unbound_quarantine(self):
        path = self._owned_ssh_search()
        registry = json.loads(path.read_bytes())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            # One previously owned index and one pre-upgrade orphan; neither is retired.
            registry["nodes"].append(dict(registry["nodes"][0], id="orphan"))
            for row in registry["nodes"]:
                row["registration_id"] = "f" * 32
                registry["search_owners"][row["id"]] = hub.ssh_nodes._search_stamp(row)
            with hub.store.transaction() as db:
                search.index_thread(db, "orphan", "codex", dict(id="thread", title="Original"))
                search.quarantine_nodes(db, ("orphan", "sshbox"))
                self.assertFalse(db.execute("SELECT 1 FROM ssh_search_retirements").fetchone())
                self.assertFalse(db.execute("SELECT 1 FROM revoked_generations").fetchone())
        write_private(path, json.dumps(registry).encode())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub.ssh_nodes.snapshot_ownership()[1], set())
            for node in ("orphan", "sshbox"):
                hub.remote[node] = Mock(allowlist={"codex"})
            self.assertFalse(hub.search({"q": "Original"})["results"])
            with hub.store.transaction() as db:
                self.assertEqual({r[0] for r in db.execute("SELECT node_id FROM search_quarantine")},
                                 {"orphan", "sshbox"})
                self.assertEqual(len(search.query(db, "Original")), 2)

    def test_ssh_search_pending_removal_resumes_after_registry_missing_for_one_boot(self):
        path = self._owned_ssh_search()
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, \
                patch.object(tasks, "revoke_node", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                hub.ssh_nodes.remove("sshbox")
        self.assertTrue(json.loads(path.read_bytes())["nodes"][0]["pending_removal"])
        saved = path.rename(self.root / "ssh-nodes.saved")
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn("sshbox", hub._unowned_search_ids)
        saved.rename(path)
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            self.assertFalse(json.loads(path.read_bytes())["nodes"])
            for table in ("search_threads", "search_workspaces", "messages_index", "search_quarantine"):
                self.assertFalse(db.execute(f"SELECT 1 FROM {table}").fetchone(), table)

    def test_pure_ssh_committed_removal_retries_after_final_registry_write_fails(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        write_private(path, encode_json(dict(schema=1, nodes=[spec])))
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Preserved"))
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            save = hub.ssh_nodes._save

            def fail_final(**kwargs):
                if kwargs.get("removing"):
                    raise OSError("disk full")
                save(**kwargs)

            with patch.object(hub.ssh_nodes, "_save", side_effect=fail_final), self.assertRaises(OSError):
                hub.ssh_nodes.remove("sshbox")
            self.assertTrue(json.loads(path.read_bytes())["nodes"][0]["pending_removal"])
            with hub.store.transaction() as db:
                self.assertTrue(search.ssh_revoked(db, "sshbox", spec["registration_id"]))
                self.assertTrue(db.execute("SELECT 1 FROM ssh_search_retirements").fetchone())
        self.assertFalse((self.root / "nodes.json").exists())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._save", side_effect=OSError("still full")):
            hub = Gateway(data_dir=self.root, local_node=UnavailableNode())
        with closing(hub):
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertIsNone(hub.registry_warning)
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            self.assertFalse(json.loads(path.read_bytes())["nodes"])
            peer = dict(id="desk", name="Desk", tailscale_ip="100.64.0.9", port=18090,
                        public_key="ed25519:" + "A" * 43)
            with patch.object(hub, "discover_nodes", return_value={"self": {"tailscale_ip": "100.64.0.1"}}), \
                    patch.object(hub, "pair", return_value=peer), patch.object(hub, "_connect"):
                self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 201)
            with hub.store.transaction() as db:
                self.assertTrue(search.query(db, "Preserved"))

    def test_v100_revoked_ssh_only_backup_is_removable_but_not_migrated(self):
        self._v100_ssh_search()
        with closing(sqlite3.connect(self.root / "state.db")) as db, db:
            db.execute("INSERT INTO revoked_generations VALUES ('sshbox',?)", ("a" * 32,))
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_not_called()
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertIn("sshbox", hub._unowned_search_ids)
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            self.assertIsNone(hub.registry_warning)
            self.assertFalse(db.execute("SELECT 1 FROM ssh_search_owners").fetchone())
            self.assertTrue(search.query(db, "Original"))

    def test_ssh_search_rechecks_ownership_on_same_boot_after_first_read_fails(self):
        path = self._owned_ssh_search()
        with patch("hyperade_hub_gateway.ssh_nodes.read_private", side_effect=[OSError(), path.read_bytes()]), \
                patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_called_once()
            hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertTrue(hub.search({"q": "Original"})["results"])
            self.assertNotIn("sshbox", hub.log._unowned_search_ids)
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT 1 FROM search_quarantine").fetchone())

    def test_legacy_ssh_search_only_allows_restore_and_pair_but_not_index_cleanup(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        write_private(path, json.dumps(dict(schema=1, nodes=[spec])).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Preserved"))
            search.index_workspaces(db, "sshbox", "codex", [dict(id="w", name="Library")])
            for table in ("events", "tasks", "node_generations"):
                self.assertFalse(db.execute(f"SELECT 1 FROM {table}").fetchone())
        self.assertFalse((self.root / "nodes.json").exists())
        self.assertNotIn("search_owners", json.loads(path.read_bytes()))
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_called_once()
            self.assertEqual(hub._node_generation("sshbox"), spec["registration_id"])
            self.assertIsNone(hub.registry_warning)
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertFalse(hub.ssh_nodes._deferred)
            self.assertIn("sshbox", hub._unowned_search_ids)
            self.assertNotIn("sshbox", json.loads(path.read_bytes()).get("search_owners", {}))
            peer = dict(id="desk", name="Desk", tailscale_ip="100.64.0.9", port=18090,
                        public_key="ed25519:" + "A" * 43)
            with patch.object(hub, "discover_nodes", return_value={"self": {"tailscale_ip": "100.64.0.1"}}), \
                    patch.object(hub, "pair", side_effect=[dict(peer, id="sshbox"), peer]), patch.object(hub, "_connect"):
                self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 409)
                self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 201)
            client = hub.remote["sshbox"] = Mock()
            client.request.return_value = reply({"threads": [dict(id="thread", title="Replacement")]})
            hub.read_agent("sshbox", client, PREFIX + "/agents/codex/threads")
            hub.log.add(dict(frame("thread.updated", title="Replacement"), node_id="sshbox"),
                        node_generation=spec["registration_id"])

        # First pairing created nodes.json; that still does not establish ownership on a later removal.
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), patch.object(Gateway, "_connect"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            self.assertFalse(json.loads(path.read_bytes())["nodes"])
            with hub.store.transaction() as db:
                self.assertEqual(search.query(db, "Preserved")[0]["node_id"], "sshbox")
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "Library")

    def test_removed_legacy_ssh_quarantine_survives_restart_reuse_and_mesh_cleanup(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test")
        write_private(path, json.dumps(dict(schema=1, nodes=[spec])).encode())
        write_private(self.root / "nodes.json", json.dumps(dict(
            schema=1, hub={"ingress_mode": "tailscale-direct"}, nodes=[])).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Preserved"))
            search.index_workspaces(db, "sshbox", "codex", [dict(id="w", name="Library")])
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            self.assertEqual(json.loads(path.read_bytes())["nodes"], [])
            with hub.store.transaction() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT node_id FROM search_quarantine")], ["sshbox"])

        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn("sshbox", hub._unowned_search_ids)
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertFalse(hub._mesh_generations)

            def register(link, accept):
                hub.ssh_nodes._save(adding=link)
                link.saved = True
                link.ready.set()

            with patch.object(hub.ssh_nodes, "_start", side_effect=register):
                gen = hub.ssh_nodes.connect(dict(spec, host="replacement.test"))["registration_id"]
            self.assertNotIn("sshbox", json.loads(path.read_bytes()).get("search_owners", {}))
            client = hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertFalse(hub.search({"q": "Preserved"})["results"])
            client.request.side_effect = [reply({"threads": [dict(id="thread", title="Newlist")]}),
                                          reply(dict(id="thread", title="Newdetail", messages=[])),
                                          reply([dict(id="w", name="Newworkspace")])]
            for resource in ("threads", "threads/thread", "workspaces"):
                hub.read_agent("sshbox", client, PREFIX + "/agents/codex/" + resource)
            hub.log.add(dict(frame("thread.updated", title="Newtitle"), node_id="sshbox"), node_generation=gen)
            prompt = dict(turn("started", prompt="Newprompt"), node_id="sshbox")
            hub.log.project(lambda db: (prompt, 1), node_id="sshbox", node_generation=gen)
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            hub._ensure_mesh_generation("sshbox")
            hub._purge_mesh_db({"sshbox"})
            hub._ensure_mesh_generation("sshbox")  # Orphan cleanup on the next boot.

        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            self.assertFalse(db.execute("SELECT 1 FROM node_generations").fetchone())
            self.assertIn("sshbox", hub._unowned_search_ids)
            self.assertEqual(dict(db.execute("SELECT node_id, name FROM search_workspaces")), {"sshbox": "Library"})
            self.assertEqual([r[0] for r in db.execute("SELECT body FROM messages_index")], ["Preserved"])

    def _remove_legacy_ssh_without_mesh(self, *ids):
        path = self.root / "ssh-nodes.json"
        nodes = [dict(id=node, name="SSH", host="example.test") for node in ids]
        write_private(path, json.dumps(dict(schema=1, nodes=nodes)).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            for node in ids:
                search.index_thread(db, node, "codex", dict(id="thread", title="Preserved"))
                search.index_workspaces(db, node, "codex", [dict(id="w", name="Library")])
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            for node in ids:
                self.assertTrue(hub.ssh_nodes.remove(node)["removed"])
            self.assertFalse(json.loads(path.read_bytes())["nodes"])
        self.assertFalse((self.root / "nodes.json").exists())
        return path

    def test_ssh_search_removal_without_mesh_allows_reuse_and_first_pair(self):
        path = self._remove_legacy_ssh_without_mesh("sshbox")
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertFalse(hub._recovering_mesh_ids)
            self.assertIsNone(hub.registry_warning)

            def register(link, accept):
                hub.ssh_nodes._save(adding=link)
                link.saved = True
                link.ready.set()

            with patch.object(hub.ssh_nodes, "_start", side_effect=register):
                hub.ssh_nodes.connect(dict(id="sshbox", name="New", host="replacement.test"))
            self.assertNotIn("sshbox", json.loads(path.read_bytes()).get("search_owners", {}))
            client = hub.remote["sshbox"] = Mock(allowlist={"codex"})
            self.assertFalse(hub.search({"q": "Preserved"})["results"])
            client.request.return_value = reply({"threads": [dict(id="thread", title="Replacement")]})
            hub.read_agent("sshbox", client, PREFIX + "/agents/codex/threads")
            peer = dict(id="desk", name="Desk", tailscale_ip="100.64.0.9", port=18090,
                        public_key="ed25519:" + "A" * 43)
            with patch.object(hub, "discover_nodes", return_value={"self": {"tailscale_ip": "100.64.0.1"}}), \
                    patch.object(hub, "pair", return_value=peer), patch.object(hub, "_connect"):
                self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 201)
            self.assertTrue(hub.ssh_nodes.remove("sshbox")["removed"])
            with hub.store.transaction() as db:
                self.assertEqual([r[0] for r in db.execute("SELECT body FROM messages_index")], ["Preserved"])
                self.assertEqual(dict(db.execute("SELECT node_id, name FROM search_workspaces")), {"sshbox": "Library"})

    def test_ssh_search_removal_never_discounts_other_missing_mesh_history(self):
        path = self._remove_legacy_ssh_without_mesh("generation", "event", "task", "retired")
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            db.execute("INSERT INTO node_generations VALUES ('generation','mesh-generation')")
            events.append(db, dict(frame("thread.updated"), node_id="event"))
            tasks.start(db, ("task", "codex", "task"), {"turn_id": "one"})
            # A plain quarantine, without a completed SSH removal, is still ambiguous.
            search.index_workspaces(db, "unknown", "codex", [dict(id="w", name="Library")])
            db.execute("INSERT INTO search_quarantine(node_id) VALUES ('unknown')")
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                patch("hyperade_hub_gateway.ssh_nodes.read_private", side_effect=[OSError(), path.read_bytes()]), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"generation", "event", "task", "unknown"})
            self.assertEqual(hub.pair_node({})[0], 503)
            self.assertIn("retired", hub._unowned_search_ids)

    def test_pre_upgrade_leftover_index_never_becomes_mesh_property(self):
        write_private(self.root / "nodes.json", json.dumps(dict(
            schema=1, hub={"ingress_mode": "tailscale-direct"}, nodes=[])).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            # Old Hub already removed the last SSH entry without leaving a marker.
            search.index_workspaces(db, "old", "codex", [dict(id="w", name="Library")])
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._unowned_search_ids, {"old"})
            peer = dict(id="old", name="New", tailscale_ip="100.64.0.9", port=18090,
                        public_key="ed25519:" + "A" * 43)
            with patch.object(hub, "discover_nodes", return_value={"self": {"tailscale_ip": "100.64.0.1"}}), \
                    patch.object(hub, "pair", return_value=peer), patch.object(hub, "_connect"):
                self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 201)
        with patch.object(Gateway, "_connect"), closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn("old", hub._mesh_generations)
            self.assertIn("old", hub._unowned_search_ids)
            hub._remove_mesh_nodes({"old"})
            with hub.store.transaction() as db:
                self.assertEqual(dict(db.execute("SELECT node_id, name FROM search_workspaces")), {"old": "Library"})

    def test_empty_ssh_claim_cannot_follow_a_new_mesh_index(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test")
        write_private(path, json.dumps(dict(schema=1, nodes=[spec])).encode())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub.ssh_nodes.snapshot_ownership()[1], {"sshbox"})
        saved = path.rename(self.root / "ssh-nodes.saved")
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            hub._ensure_mesh_generation("sshbox")
            with hub.store.transaction() as db:
                search.index_thread(db, "sshbox", "codex", dict(id="thread", title="Mesh"))
            saved.rename(path)
            self.assertFalse(hub.ssh_nodes.snapshot_ownership()[1])
            hub._purge_mesh_db({"sshbox"})
            with hub.store.transaction() as db:
                self.assertFalse(search.query(db, "Mesh"))

    def test_matching_ssh_event_does_not_authorize_purging_v7_search(self):
        self._v7_mesh_history()
        node = "ephemeral-a"
        spec = dict(id=node, name="SSH", host="example.test", registration_id="a" * 32, pending_removal=True)
        write_private(self.root / "ssh-nodes.json", json.dumps(dict(schema=1, nodes=[spec])).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            events.append(db, dict(turn("delta", delta="new"), node_id=node),
                          node_generation=spec["registration_id"])
            self.assertFalse(db.execute("SELECT 1 FROM node_generations").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM tasks WHERE node_id=?", (node,)).fetchone())
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertIn(node, hub._recovering_mesh_ids)
            self.assertEqual(hub.ssh_nodes._deferred, [spec])
            with self.assertRaises(AdapterError):
                hub.ssh_nodes._purge_revoked(node, spec["registration_id"])
            with hub.store.transaction() as db:
                self.assertEqual(search.query(db, "preserved")[0]["node_id"], node)
                self.assertEqual(db.execute("SELECT count(*) FROM events WHERE node_id=?", (node,)).fetchone()[0], 1)

    def test_ssh_search_ownership_does_not_transfer_to_a_replaced_registration(self):
        path = self.root / "ssh-nodes.json"
        spec = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        write_private(path, json.dumps(dict(schema=1, nodes=[spec])).encode())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            with hub.store.transaction() as db:
                search.index_workspaces(db, "sshbox", "codex", [dict(id="w", name="Library")])
        registry = json.loads(path.read_bytes())
        self.assertRegex(registry["search_owners"]["sshbox"], r"^[0-9a-f]{64}$")
        registry["nodes"][0].update(registration_id="b" * 32, pending_removal=True)
        write_private(path, json.dumps(registry).encode())
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"sshbox"})
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "Library")

    def test_missing_registry_preserves_system_named_peers_and_workspace_only_history(self):
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            db.execute("INSERT INTO node_generations VALUES ('hub','mesh-generation')")
            events.append(db, dict(frame("mesh.updated", adapter_id="system"), node_id="hub"))
            events.append(db, dict(turn("delta", delta="remote"), node_id="system"))
            search.index_workspaces(db, "workspace-only", "codex", [dict(id="w", name="preserved")])
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"hub", "system", "workspace-only"})
            self.assertEqual(hub.pair_node({})[0], 503)
            with hub.store.transaction() as db:
                self.assertEqual(dict(db.execute("SELECT * FROM node_generations")), {"hub": "mesh-generation"})
                self.assertEqual(db.execute("SELECT name FROM search_workspaces").fetchone()[0], "preserved")

    def test_missing_registry_protects_remote_hub_events_and_system_tasks(self):
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            events.append(db, dict(turn("delta", delta="remote"), node_id="hub"))
            tasks.start(db, ("system", "codex", "task"), {"turn_id": "one"})
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"hub", "system"})

    def test_unreadable_ssh_entry_defers_mesh_orphan_cleanup_until_next_boot(self):
        config = dict(schema=1, hub={"ingress_mode": "tailscale-direct"}, nodes=[])
        (self.root / "nodes.json").write_text(json.dumps(config), encoding="utf-8")
        ssh = self.root / "ssh-nodes.json"
        valid = dict(id="sshbox", name="SSH", host="example.test", registration_id="a" * 32)
        write_private(ssh, json.dumps(dict(schema=1, nodes=[{"id": "broken"}, valid])).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            db.execute("INSERT INTO node_generations VALUES ('desk','original')")
            events.append(db, dict(turn("started", turn_id="one"), node_id="desk"), node_generation="original")
            search.index_thread(db, "desk", "codex", dict(id="thread", title="recoverable"))
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            known, error = hub.ssh_nodes.snapshot_registrations()
            self.assertTrue(error)
            self.assertEqual(known["sshbox"], valid["registration_id"])
            self.assertIn("desk", hub._pending_mesh_cleanup)
            self.assertEqual(hub.unpair_node("desk")[0], 503)
            with hub.store.transaction() as db:
                self.assertEqual(dict(db.execute("SELECT * FROM node_generations")), {"desk": "original"})
                self.assertEqual(events.replay(db, 0)[0]["type"], "turn.started")
                self.assertEqual(tasks.list_tasks(db, node_id="desk")[0]["state"], "RUNNING")
                self.assertTrue(search.query(db, "recoverable"))
        write_private(ssh, json.dumps(dict(schema=1, nodes=[valid])).encode())
        with patch("hyperade_hub_gateway.ssh_nodes.SshNodeManager._start") as start, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            start.assert_called_once()
            self.assertFalse(hub._pending_mesh_cleanup)
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT * FROM node_generations").fetchall())
                self.assertEqual(events.replay(db, 0)[0]["type"], events.PURGED_TYPE)
                self.assertFalse(tasks.list_tasks(db, node_id="desk"))
                self.assertFalse(search.query(db, "recoverable"))

    def test_missing_registry_rejects_pending_ssh_cleanup_from_another_generation(self):
        spec = dict(id="desk", name="SSH", host="example.test", registration_id="a" * 32, pending_removal=True)
        write_private(self.root / "ssh-nodes.json", json.dumps(dict(schema=1, nodes=[spec])).encode())
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            events.append(db, dict(turn("started", turn_id="one"), node_id="desk"), node_generation="b" * 32)
        with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"), \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            self.assertEqual(hub._recovering_mesh_ids, {"desk"})
            self.assertTrue(hub.ssh_nodes.load_error)
            with self.assertRaises(AdapterError):
                hub.ssh_nodes.remove("desk")
            with hub.store.transaction() as db:
                self.assertEqual(events.replay(db, 0)[0]["type"], "turn.started")
                self.assertEqual(tasks.list_tasks(db, node_id="desk")[0]["state"], "RUNNING")

    def test_missing_registry_preserves_history_until_restored_or_explicitly_removed(self):
        peer = dict(id="desk", name="Desk", tailscale_ip="100.64.0.9", port=18090,
                    public_key="ed25519:" + "A" * 43, adapters=["codex"], drop_enabled=False)
        registry = dict(schema=1, hub={"ingress_mode": "tailscale-direct"}, nodes=[peer])
        config = self.root / "nodes.json"
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            db.execute("INSERT INTO node_generations VALUES ('desk','original')")
            events.append(db, dict(turn("started", turn_id="one"), node_id="desk"), node_generation="original")
            search.index_thread(db, "desk", "codex", dict(id="thread", title="preserved"))

        def check_history(hub):
            with hub.store.transaction() as db:
                self.assertEqual(dict(db.execute("SELECT * FROM node_generations")), {"desk": "original"})
                self.assertEqual(tasks.list_tasks(db, node_id="desk")[0]["state"], "RUNNING")
                self.assertEqual(search.query(db, "preserved")[0]["node_id"], "desk")
                self.assertEqual(events.replay(db, 0)[0]["type"], "turn.started")
            self.assertIn(b'"node_id":"desk"', next(hub.log.read(0, Event())))

        for path in (config, self.root / "alternate" / "nodes.json"):
            with self.subTest(path=path), self.assertLogs("hyperade_hub_gateway.gateway", "WARNING") as logs:
                with closing(Gateway(data_dir=self.root, config=path, local_node=UnavailableNode())) as hub:
                    self.assertIn("nodes.json", hub.registry_warning)
                    self.assertIn(hub.registry_warning, "\n".join(logs.output))
                    self.assertEqual(hub.pair_node(dict(peer=peer, code="123456"))[0], 503)
                    with self.assertRaises(AdapterError) as blocked:
                        hub._install_mesh_row(peer, registry)
                    self.assertEqual(blocked.exception.code, "mesh_registry_unavailable")
                    self.assertFalse(path.exists())
                    self.assertFalse(hub.remote)
                    self.assertEqual(hub._recovering_mesh_ids, {"desk"})
                    with self.assertRaises(AdapterError):
                        hub.ssh_nodes._purge_revoked("desk", "other-generation")
                    check_history(hub)

        config.write_text(json.dumps(registry), encoding="utf-8")
        with patch("hyperade_hub_gateway.gateway.current", return_value="11" * 32), \
                patch.object(Gateway, "_connect") as connect, \
                closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub:
            connect.assert_called_once_with(peer)
            self.assertIsNone(hub.registry_warning)
            self.assertEqual(hub._node_generation("desk"), "original")
            check_history(hub)

        config.write_text(json.dumps(dict(registry, nodes=[])), encoding="utf-8")
        with closing(Gateway(data_dir=self.root, local_node=UnavailableNode())) as hub, hub.store.transaction() as db:
            self.assertIsNone(hub.registry_warning)
            self.assertFalse(db.execute("SELECT * FROM node_generations").fetchall())
            self.assertEqual(events.replay(db, 0)[0]["type"], events.PURGED_TYPE)
            self.assertFalse(tasks.list_tasks(db, node_id="desk"))
            self.assertEqual(dict(db.execute("SELECT * FROM revoked_generations")), {"desk": "original"})
            self.assertFalse(search.query(db, "preserved"))

    def test_only_paired_nodes_searchable_before_limit_and_removal_purges_index(self):
        from hyperade_hub_gateway.local import EmbeddedNode

        with self.hub() as hub, patch.object(hub, "_save_registry"):
            for node in ("desk", "offline"):
                peer = {"id": node, "reverse_peer_id": "paired-" + node}
                hub.registry["nodes"].append(peer)
                if node == "desk":
                    hub.remote[node] = Mock(peer=peer, allowlist=None)
                    hub.remote[node].revoke.return_value = True
            with hub.store.transaction() as db:
                for node in ("local", "desk", "offline", "removed"):
                    search.index_workspaces(db, node, "codex", [dict(id="ws", name="shared")])
                    search.index_thread(db, node, "codex", dict(id="chat", workspace_id="ws",
                                                                messages=[dict(role="user", text="needle")]))
            self.assertEqual({r["node_id"] for r in self.search("needle", limit=3)}, {"local", "desk", "offline"})
            self.assertFalse(self.search("shared", node_id="removed"))
            for node in ("desk", "offline"):
                hub.log.add(dict(turn("delta", "chat", delta="buffered"), node_id=node))
            hub.local = EmbeddedNode(Mock(node_id="local"))
            self.api("POST", "/api/mesh/unpair", {"node_id": "desk"})
            hub.local.app.revoke_peer.assert_called_once_with("paired-desk", notify=False)
            hub.on_peer_revoked("paired-offline")
            with hub.store.transaction() as db:
                self.assertFalse(db.execute("SELECT * FROM search_fragments").fetchall())
                self.assertFalse(search.query(db, "needle", node_id="desk"))
                self.assertFalse(search.query(db, "needle", node_id="offline"))
                self.assertEqual({r[0] for r in db.execute("SELECT node_id FROM search_workspaces")}, {"local", "removed"})
            self.assertEqual([r["node_id"] for r in self.search("needle")], ["local"])

    def test_same_thread_id_on_paired_node_and_other_adapter(self):
        detail = dict(id="chat", messages=[{"role": "assistant", "text": "shared term"}])
        with self.hub(Mock(return_value=reply(detail))) as hub:
            remote = Mock(spec=RemoteNode, adapters={"claude-code": {"online": True}})
            remote.request.return_value = reply(detail)
            hub.remote["desk"] = remote
            path = "/api/nodes/desk/agents/claude-code/threads/chat"
            self.api("GET", AGENT + "/threads/chat")
            self.api("GET", path)
            self.assertEqual({(r["node_id"], r["adapter_id"]) for r in self.search("shared")},
                             {("local", "codex"), ("desk", "claude-code")})
            self.assertEqual(len(self.search("shared", node_id="desk", adapter_id="claude-code")), 1)
            self.assertFalse(self.search("shared", node_id="desk", adapter_id="codex"))
            self.api("POST", path.replace("claude-code", "codex") + "/export", {"format": "html"}, 404)
            self.assertEqual(remote.request.call_count, 1)
            self.assertEqual(request(self.port, "POST", path + "/export", {"format": "html"})[0], 200)
            remote.request.assert_called_with("GET", PREFIX + "/agents/claude-code/threads/chat", {}, None)

    def test_export_uses_authorized_thread_read_and_safe_attachment(self):
        path = AGENT + "/threads/nested%2Fthread/export"
        node = Mock(return_value=reply({"id": "nested/thread", "title": "Title",
                                       "messages": [{"role": "user", "text": "sk-test123456"}]}))
        with self.hub(node):
            self.api("POST", path, {"format": "html"}, status=401, auth=False)
            self.api("GET", path, status=404)
            self.api("POST", path.replace("/local/", "/missing/"), {"format": "html"}, 404)
            for body in ({}, {"format": "pdf"}, {"format": "html", "redact": 0}, {"format": "html", "extra": 1}):
                self.api("POST", path, body, 400)
            node.assert_not_called()
            status, headers, data = request(self.port, "POST", path, {"format": "markdown"})
            self.assertEqual(status, 200)
            node.assert_called_once_with("GET", PREFIX + "/agents/codex/threads/nested%2Fthread", {}, None)
            self.assertEqual(headers["Content-Disposition"], 'attachment; filename="thread.md"')
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn(b"[REDACTED]", data)
            self.assertNotIn(b"sk-test123456", data)
            status, headers, data = request(self.port, "POST", path, {"format": "html", "redact": False})
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers["Content-Type"])
            self.assertIn(b"sk-test123456", data)
            node.return_value = reply({"error": "not_found"}, 404)
            self.api("POST", path, {"format": "markdown"}, 404)

    def test_demo_export_and_search_do_not_create_real_database(self):
        path = "/api/nodes/workstation-1/agents/codex/threads/"
        with self.hub(demo=True):
            status, _, data = request(self.port, "POST", path + "release-notes/export", {"format": "html"})
            self.assertEqual(status, 200)
            self.assertIn(b"Prepare release notes", data)
            self.api("POST", path + "missing/export", {"format": "html"}, 404)
            self.api("POST", AGENT + "/threads/real/export", {"format": "html"}, 404)
            self.assertFalse(self.search("release"))
            self.assertFalse((self.root / "state.db").exists())

    def notifications(self, hub, **settings):
        with patch("hyperade_hub_gateway.notify._save"):
            hub.notify_store.update({"enabled": True, "channels": [CHANNEL], **settings})
        return hub.notify_store._state[1]

    def test_unpair_revokes_and_closes_even_when_mesh_broadcast_fails(self):
        from hyperade_hub_gateway.local import EmbeddedNode

        with self.hub() as hub:
            hub.local = EmbeddedNode(Mock(node_id="local"))
            peer = {"id": "desk", "reverse_peer_id": "paired"}
            client = Mock(peer=peer)
            client.revoke.return_value = True
            hub.remote["desk"] = client
            hub.registry["nodes"].append(peer)
            with (patch.object(hub.log, "add", side_effect=sqlite3.OperationalError("busy")),
                  self.assertLogs("hyperade_hub_gateway.gateway", "WARNING")):
                result = self.api("POST", "/api/mesh/unpair", {"node_id": "desk"})
            hub.local.app.revoke_peer.assert_called_once_with("paired", notify=False)
            self.assertTrue(result["remote_revoked"])
            client.revoke.assert_called_once_with()
            client.close.assert_called_once_with()
            client.pump.join.assert_called_once()
            self.assertNotIn("desk", hub.remote)

    def test_projection_filters_and_explicit_commands(self):
        node = Mock(return_value=reply({"thread_id": "thread", "turn_id": "first"}))
        with self.hub(node) as hub:
            self.api("GET", "/api/tasks", status=401, auth=False)
            self.api("POST", "/api/tasks", {}, 404)
            for query in ("?state=OPEN", "?other=1", "?node_id=x&node_id=y", "?adapter_id=../x"):
                self.api("GET", "/api/tasks" + query, status=400)
            self.assertEqual(self.tasks(), [])
            self.api("POST", AGENT + "/turns", {"prompt": "do not use as title", "workspace_id": "ws"})
            hub._publish(turn("started", turn_id="first"), demo=False)
            hub._publish(turn("approval_required", request_id="p"), demo=False)
            task, = self.tasks("?node_id=local&adapter_id=codex&state=WAITING_APPROVAL")
            self.assertEqual((task["thread_id"], task["turn_count"], task["workspace_id"]), ("thread", 1, "ws"))
            for key in ("title", "worktree_branch", "last_error", "finished_at", "duration_ms"):
                self.assertEqual(task[key], "N/A")
            for query in ("?node_id=peer", "?adapter_id=other", "?state=DONE"):
                self.assertEqual(self.tasks(query), [])
            # Only a definite pre-apply rejection is retryable; 404 ends the prompt.
            node.return_value = reply({"error": "thread_busy"}, 409)
            answer = dict(request_id="p", decision="accept")
            self.api("POST", AGENT + "/threads/thread/approve", answer, 409)
            self.assertEqual(self.tasks()[0]["state"], "WAITING_APPROVAL")
            node.return_value = reply({"ok": True})
            self.api("POST", AGENT + "/threads/thread/approve", answer)
            self.assertEqual(self.tasks()[0]["state"], "RUNNING")
            hub._publish(turn("completed", turn_id="first"), demo=False)
            hub._publish(turn("started", turn_id="echo"), demo=False)
            self.assertEqual(self.tasks()[0]["state"], "DONE")
            node.return_value = reply({"thread_id": "thread", "turn_id": "second"})
            self.api("POST", AGENT + "/turns", {"prompt": "again", "thread_id": "thread"})
            task, = self.tasks()
            self.assertEqual((task["turn_count"], task["state"]), (2, "RUNNING"))
            hub.toggle_demo(True)
            self.assertEqual(self.tasks(), [])

    def test_extension_status_window_reaches_sql_without_limiting_the_regular_board(self):
        from hyperade_hub_gateway.extensions import HubExtensionContext

        with self.hub() as hub:
            ctx = SimpleNamespace(_hub=hub, _require=Mock())
            sql = []
            with hub.store.transaction() as db:
                for i in range(4):
                    task = tasks.create(db, "local", "codex", str(i))
                    if i in (0, 3):
                        tasks.transition(db, task, "RUNNING")
                db.execute("UPDATE tasks SET updated_at=100")
                db.set_trace_callback(sql.append)
            try:
                result = HubExtensionContext.status_counts(ctx, limit=2)
            finally:
                with hub.store.transaction() as db:
                    db.set_trace_callback(None)
            self.assertEqual((result["tasks"], result["running"]), (2, 1))
            self.assertTrue(any("ORDER BY updated_at DESC, id DESC LIMIT 2" in stmt for stmt in sql))
            self.assertEqual(len(hub.list_tasks({})["tasks"]), 4)

    def test_replay_across_restart_and_beyond_hot_cache_keeps_local_scope(self):
        with self.hub() as hub:
            hub.log.add(turn("started"))
            cursor = hub.log.cursor()
            hub.log.add(dict(type="system.update_available", ts=utc_now(), node_id="hub",
                             adapter_id="system", payload={}), local_only=True)
            for i in range(516):
                hub.log.add(turn("delta", index=i))
            hub.log.add(turn("completed"))
            self.assertEqual(read_events(self.port, f"/api/events?since={cursor}", 2)[1]["payload"]["index"], 0)
        with self.hub() as hub:
            stream = hub.log.read(cursor, hub.closed)
            self.assertEqual(json.loads(next(stream).partition(b"data: ")[2])["seq"], cursor + 2)
            first, second = read_events(self.port, f"/api/events?since={cursor}", 2)
            self.assertEqual((first["type"], second["payload"]), ("system.update_available", {"index": 0}))
            last = hub.log.cursor()
            hub.log.add(dict(type="mesh.updated", ts=utc_now(), node_id="hub", adapter_id="system", payload={}))
            self.assertEqual(read_events(self.port, f"/api/events?since={last}", 1)[0]["seq"], last + 1)
            with hub.store.transaction() as db:
                events.prune(db, now=10**11)
            self.api("GET", "/api/events?since=0", status=409)

    def test_fast_second_turn_can_finish_before_the_start_receipt(self):
        def start(*args):
            hub.log.add(turn("started", turn_id="two"))
            hub.log.add(turn("completed", turn_id="two"))
            return reply({"thread_id": "thread", "turn_id": "two"})

        with self.hub(start) as hub:
            hub.log.add(turn("started", turn_id="one"))
            hub.log.add(turn("completed", turn_id="one"))
            self.api("POST", AGENT + "/turns", {"prompt": "again", "thread_id": "thread"})
            row, = self.tasks()
            self.assertEqual((row["state"], row["turn_count"]), ("DONE", 2))

    def test_minimal_receipts_bind_sse_and_retry_by_submission_id(self):
        receipt = {"status": "started", "thread_id": "thread"}
        node = Mock(return_value=reply(receipt))
        with self.hub(node) as hub:
            path = AGENT + "/turns"
            first = {"prompt": "first", "request_id": "a"}
            self.api("POST", path, first)
            hub.log.add(turn("started", turn_id="one"))
            hub.log.add(turn("completed", turn_id="one"))
            node.return_value = reply(dict(id="thread", messages=[dict(role="user", text="first")]))
            self.api("GET", AGENT + "/threads/thread")
            node.return_value = reply(receipt)
            self.api("POST", path, first)
            self.assertEqual(len(self.search("first")), 1)
            self.assertEqual(self.tasks()[0]["state"], "DONE")
            second = dict(first, thread_id="thread", request_id="b")
            self.api("POST", path, second)
            hub.log.add(turn("completed", turn_id="one"))
            self.api("POST", path, first)
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT active_turn FROM search_threads").fetchone()[0], "b")
            self.api("POST", path, second)
            self.assertEqual(len(self.search("first")), 2)  # Same prompt, two distinct submissions.
            row, = self.tasks()
            self.assertEqual((row["state"], row["turn_count"]), ("RUNNING", 2))
            hub.log.add(turn("completed", turn_id="two"))
            self.api("POST", path, {"thread_id": "thread", "prompt": "no id"})
            row, = self.tasks()
            self.assertEqual((row["state"], row["turn_count"]), ("RUNNING", 3))

    def test_late_terminal_and_unbound_update_cannot_overwrite_new_turn(self):
        node = Mock(return_value=reply({"thread_id": "thread", "turn_id": "b"}))
        with self.hub(node) as hub:
            hub.log.add(turn("started", turn_id="a"))
            self.api("POST", AGENT + "/turns", {"thread_id": "thread", "prompt": "new"})
            hub.log.add(turn("completed", turn_id="a"))
            hub.log.add(frame("thread.updated", running=False))
            row, = self.tasks()
            self.assertEqual((row["state"], row["turn_count"]), ("RUNNING", 2))
            hub.log.add(turn("completed", turn_id="b"))
            self.assertEqual(self.tasks()[0]["state"], "DONE")

    def test_restart_steer_projects_policy_without_changing_wire_receipt(self):
        node = Mock()
        adapters = {aid: {"policy_support": {"default": "enforced", "read_only": "enforced"}}
                    for aid in ("claude-code", "agy-acp")}
        with self.hub(node, adapters=adapters):
            for aid, policy in (("claude-code", "default"), ("agy-acp", "read_only")):
                base = f"/api/nodes/local/agents/{aid}"
                fields = {} if policy == "default" else {"execution_policy": policy}
                node.return_value = reply(dict(thread_id="thread", turn_id="a"))
                self.api("POST", base + "/turns", dict(prompt="review", **fields))
                before, = self.tasks("?adapter_id=" + aid)
                restart = dict(ok=True, mode="restart", thread_id="thread", turn_id="b", **fields)
                node.return_value = reply(restart)
                self.assertEqual(self.api("POST", base + "/threads/thread/steer", {"text": "again"}), restart)
                after, = self.tasks("?adapter_id=" + aid)
                self.assertEqual((before["turn_count"], after["turn_count"]), (1, 2))
                for row in (before, after):
                    self.assertEqual((row["execution_policy"], row["policy_enforcement"]), (policy, "enforced"))

    def test_only_restart_steer_counts_as_a_new_turn(self):
        node = Mock(return_value=reply({"ok": True, "mode": "native"}))
        with self.hub(node) as hub:
            hub.log.add(turn("started", turn_id="a"))
            path = AGENT + "/threads/thread/steer"
            self.api("POST", path, {"text": "edit"})
            self.assertEqual(self.tasks()[0]["turn_count"], 1)
            node.return_value = reply({"ok": True, "mode": "restart", "thread_id": "thread", "turn_id": "b"})
            self.api("POST", path, {"text": "restart"})
            hub.log.add(turn("completed", turn_id="a", status="cancelled"))
            hub.log.add(turn("started", turn_id="b"))
            hub.log.add(turn("completed", turn_id="b"))
            row, = self.tasks()
            self.assertEqual((row["state"], row["turn_count"]), ("DONE", 2))

    def test_initial_thread_alias_can_change_before_receipt(self):
        def start(*args):
            hub.log.add(turn("started", "temp", adapter_id="claude-code", turn_id="a"))
            hub.log.add(frame("thread.updated", "canonical", adapter_id="claude-code",
                              initial_thread_id="temp", turn_id="a"))
            return reply({"thread_id": "temp", "turn_id": "a"})

        with self.hub(start) as hub:
            self.api("POST", "/api/nodes/local/agents/claude-code/turns", {"prompt": "first"})
            hub.log.add(turn("completed", "canonical", adapter_id="claude-code", turn_id="a"))
            self.assertEqual([r["thread_id"] for r in self.search("first")], ["canonical"])
            row, = self.tasks()
            self.assertEqual((row["thread_id"], row["turn_count"], row["state"]), ("canonical", 1, "DONE"))

    def test_completion_during_approval_requires_successful_receipt(self):
        def answer(*args):
            hub.log.add(turn("completed", tid, turn_id=tid))
            return reply({"ok": status == 200}, status)

        with self.hub(answer) as hub:
            for tid, status, expected in (("ok", 200, "DONE"), ("timeout", 504, "WAITING_APPROVAL")):
                hub.log.add(turn("approval_required", tid, turn_id=tid, request_id="p"))
                self.api("POST", AGENT + f"/threads/{tid}/approve", {"request_id": "p", "decision": "accept"}, status)
                self.assertEqual({row["thread_id"]: row["state"] for row in self.tasks()}[tid], expected)

    def test_early_approval_receipts_are_thread_scoped_and_require_success(self):
        node = Mock()
        with self.hub(node) as hub:
            for tid, status in (("answered", 200), ("failed", 404), ("timeout", 504)):
                node.side_effect = [reply({"id": tid}), reply({"ok": status == 200}, status)]
                self.api("POST", AGENT + f"/threads/{tid}/approve", {"request_id": "p", "decision": "decline"}, status)
                self.assertEqual(node.call_args.args[0], "POST")
                hub.log.add(turn("approval_required", tid, request_id="p"))
            self.assertEqual({row["thread_id"]: row["state"] for row in self.tasks()},
                             {"answered": "RUNNING", "failed": "WAITING_APPROVAL", "timeout": "WAITING_APPROVAL"})
            hub.log.add(turn("completed", "answered"))
            self.assertEqual(self.tasks("?state=DONE")[0]["thread_id"], "answered")

    def test_projection_failures_preserve_successful_node_results(self):
        receipt = {"ok": True, "thread_id": "thread", "mode": "restart", "turn_id": "t"}
        node = Mock(return_value=reply(receipt, 202))
        with self.hub(node) as hub:
            for path, body, projection in (
                    ("/turns", {"prompt": "first"}, "start"),
                    ("/threads/thread/steer", {"text": "again"}, "start"),
                    ("/threads/thread/approve", {"request_id": "p", "decision": "accept"}, "answer")):
                if projection == "answer":
                    hub.log.add(turn("approval_required", request_id="p"))
                with (self.subTest(path=path), self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"),
                      patch.object(tasks, projection, side_effect=sqlite3.OperationalError)):
                    self.assertEqual(self.api("POST", AGENT + path, body, 202), receipt)
            self.assertEqual(node.call_count, 3)

    def test_projection_recovery_retries_only_the_local_transaction(self):
        node = Mock()
        with self.hub(node) as hub:
            for path, body, receipt, operation, count in (
                    ("/turns", {"prompt": "start"}, {"thread_id": "thread", "turn_id": "a"}, "start", 1),
                    ("/threads/thread/approve", {"request_id": "p", "decision": "accept"}, {"ok": True}, "answer", 1),
                    ("/threads/thread/steer", {"text": "restart"}, {"mode": "restart", "turn_id": "b"}, "start", 2)):
                if operation == "answer":
                    hub.log.add(turn("approval_required", request_id="p"))
                node.return_value = reply(receipt)
                original = getattr(tasks, operation)
                retried = Event()

                def fail_once(*args, **kwargs):
                    original(*args, **kwargs)
                    if write.call_count == 1:
                        raise sqlite3.OperationalError("busy")
                    retried.set()

                with (self.subTest(path=path), self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"),
                      patch.object(tasks, operation, side_effect=fail_once) as write):
                    self.assertEqual(self.api("POST", AGENT + path, body), receipt)
                    self.assertTrue(retried.wait(2))
                    row, = self.tasks()
                    self.assertEqual((row["state"], row["turn_count"]), ("RUNNING", count))
                    self.assertEqual(write.call_count, 2)
            self.assertEqual(node.call_count, 3)
            hub.log.add(turn("completed", turn_id="b"))
            self.assertEqual(self.tasks()[0]["state"], "DONE")

    def test_pump_retries_from_committed_cursor(self):
        frames = [dict(turn("started"), seq=1), dict(turn("completed"), seq=2)]
        cursors = []

        def source(since):
            cursors.append(since)
            yield from frames[since:]
            hub.closed.set()

        append = events.append

        def fail_once(db, event, **kwargs):
            seq = append(db, event, **kwargs)
            if seq == 2 and len(cursors) == 1:
                raise sqlite3.OperationalError("busy")
            return seq

        with self.hub() as hub, patch.object(events, "append", fail_once):
            with self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"):
                hub._pump("local", source)
            self.assertEqual(cursors, [0, 1])
            self.assertEqual(hub.log.cursor(), 2)
            self.assertEqual(hub.list_tasks({})["tasks"][0]["state"], "DONE")

    def test_first_live_frame_is_retried_after_gap_and_sqlite_error(self):
        cursors = []
        frame = dict(turn("started"), seq=20)

        def source(since):
            cursors.append(since)
            if since == 0:
                raise CursorReset()
            if len(cursors) == 2 or since == 19:
                yield frame
            hub.closed.set()

        with self.hub() as hub:
            publish = hub._publish

            def fail_once(event, *, demo):
                if len(cursors) == 2:
                    raise sqlite3.OperationalError("busy")
                publish(event, demo=demo)

            with patch.object(hub, "_publish", fail_once), self.assertLogs("hyperade_hub_gateway.gateway", "WARNING"):
                hub._pump("local", source)
            self.assertEqual(cursors, [0, None, 19])
            self.assertEqual(hub.log.cursor(), 1)

    def test_gap_reconciles_only_the_affected_node(self):
        subscribed, checked = Event(), Event()
        cursors = []
        node = Mock(side_effect=lambda *_: reply({"running": not subscribed.is_set(), "pending_approvals": []}))
        original = tasks.reconcile

        def reconcile(*args):
            original(*args)
            checked.set()

        def source(since):
            cursors.append(since)
            if since == 0:
                raise CursorReset()
            if len(cursors) == 2:
                raise OSError("resubscription failed")
            # The turn finishes while disconnected. A lazy source isn't live
            # until iteration starts, even though source(since) returned.
            subscribed.set()
            yield {"type": "heartbeat", "seq": 0}
            checked.wait(2)
            hub.closed.set()

        with self.hub(node) as hub, patch.object(tasks, "reconcile", reconcile):
            hub.log.add(turn("started"))
            hub.log.add(dict(turn("started"), node_id="other"))
            hub._pump("local", source)
            self.assertTrue(checked.is_set())
            self.assertEqual(cursors, [0, None, None])
            node.assert_called_once_with("GET", PREFIX + "/agents/codex/threads/thread", {}, None)
            self.assertEqual({r["node_id"]: r["state"] for r in hub.list_tasks({})["tasks"]},
                             {"local": "DONE", "other": "RUNNING"})

    def test_demo_reset_never_replays_simulated_events(self):
        with self.hub(demo=True) as hub:
            hub.log.add(turn("started", "simulated"))
            cursor = hub.log.cursor()
            self.assertFalse((self.root / "state.db").exists())
            hub.toggle_demo(False)
            self.api("GET", f"/api/events?since={cursor}", status=409)
            live = hub.log.cursor()
            hub.log.add(turn("started"))
            hub.log.add(turn("completed"))
        with self.hub():
            self.api("GET", f"/api/events?since={cursor}", status=409)
            self.assertEqual(read_events(self.port, f"/api/events?since={live}", 1)[0]["thread_id"], "thread")
            self.assertEqual([r["thread_id"] for r in self.tasks()], ["thread"])

    def test_entering_demo_persists_cursor_boundary_before_restart(self):
        with self.hub() as hub:
            hub.log.add(turn("delta"))
            cursor = hub.log.cursor()
            hub.toggle_demo(True)
            hub.log.add(turn("delta", "simulated"))
        with self.hub() as hub:
            self.api("GET", f"/api/events?since={cursor}", status=409)
            self.assertEqual(hub.log.cursor(), cursor + 1)

    def test_startup_rechecks_thread_details_without_answering_approvals(self):
        with self.hub() as hub:
            for tid in ("done", "gone", "pending", "still/waiting", "offline"):
                hub.log.add(turn("started", tid))
            hub.log.add(turn("approval_required", "still/waiting"))
            hub.log.add(turn("approval_required", "offline"))

        offline = Event()

        def get_detail(method, target, headers, body):
            if target.endswith("/gone"):
                return reply({"error": "not_found"}, 404)
            if target.endswith("/offline"):
                offline.set()
                raise TimeoutError()
            pending = [{"request_id": "new"}] if target.endswith("/pending") else []
            return reply({"running": not target.endswith("/done"), "pending_approvals": pending})

        node = Mock(side_effect=get_detail)
        with self.hub(node, adapters={"codex": {"online": True}}) as hub:
            self.assertTrue(offline.wait(2))
            self.assertEqual({r["thread_id"]: r["state"] for r in self.tasks()}, {
                "done": "DONE", "gone": "ABORTED", "pending": "WAITING_APPROVAL",
                "still/waiting": "WAITING_APPROVAL", "offline": "WAITING_APPROVAL"})
            for call in node.call_args_list:
                self.assertEqual(call.args[0], "GET")
                self.assertTrue(call.args[1].startswith(PREFIX + "/agents/codex/threads/"))
            self.assertTrue(any(c.args[1].endswith("still%2Fwaiting") for c in node.call_args_list))
        self.assertFalse(hub._reconciler.is_alive())

    def test_missing_adapter_404_is_retried_before_declaring_thread_gone(self):
        with self.hub() as hub:
            hub.log.add(turn("approval_required", request_id="p"))
        adapters = {}
        unavailable, finished = Event(), Event()
        original = Gateway._reconcile_task

        def check(hub, task):
            done = original(hub, task)
            (finished if done else unavailable).set()
            return done

        node = Mock(return_value=reply({"error": "not_found"}, 404))
        with patch.object(Gateway, "_reconcile_task", check), self.hub(node, adapters=adapters) as hub:
            self.assertTrue(unavailable.wait(2))
            self.assertEqual(self.tasks()[0]["state"], "WAITING_APPROVAL")
            adapters["codex"] = {"online": True}
            hub._reconcile_wake.set()
            self.assertTrue(finished.wait(2))
            self.assertEqual(node.call_count, 2)
            row, = self.tasks()
            self.assertEqual((row["state"], row["last_error"]), ("ABORTED", "thread_not_found"))

    def test_remote_thread_404_checks_fresh_adapter_health_not_cached_snapshot(self):
        with self.hub() as hub:
            remote = Mock(spec=RemoteNode, adapters={"codex": {"online": True}})
            hub.remote["desk"] = remote
            hub.log.add(dict(turn("started"), node_id="desk"))
            with hub.store.transaction() as db:
                task, = tasks.pending(db)
            missing = reply({"error": "not_found"}, 404)
            remote.request.side_effect = [missing, reply({"online": False}), missing, reply({"online": True})]
            self.assertFalse(hub._reconcile_task(task))
            remote.request.assert_called_with("GET", PREFIX + "/agents/codex/health", {}, None)
            self.assertEqual(self.tasks()[0]["state"], "RUNNING")
            self.assertTrue(hub._reconcile_task(task))
            self.assertEqual(self.tasks()[0]["state"], "ABORTED")

    def test_clips_survive_restart_but_event_has_no_text(self):
        with self.hub():
            clip = self.api("POST", CLIPS, {"text": "private clip", "target_node": "local"}, 201)
        with self.hub():
            self.assertEqual(self.api("GET", CLIPS), {"items": [clip]})
            added, = read_events(self.port, "/api/events?since=0", 1)
            self.assertNotIn("text", added["payload"])
            self.api("DELETE", CLIPS + "/" + clip["id"])
        with self.hub():
            self.assertEqual(self.api("GET", CLIPS), {"items": []})

    def test_notification_worker_observes_commit_and_does_not_hold_database(self):
        entered, release = Event(), Event()

        def send(*args, **kwargs):
            entered.set()
            release.wait(5)

        with self.hub(notify_transport=send) as hub:
            dispatcher = self.notifications(hub)
            try:
                hub._publish(turn("started"), demo=False)
                completed = turn("completed", turn_id="id", title="Result", text="x" * 64000, trace="private")
                hub._publish(completed, demo=False)
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.tasks()[0]["state"], "DONE")
                with hub.store.transaction() as db:
                    row = db.execute("SELECT * FROM outbox").fetchone()
                    compact = json.loads(row["payload_json"])
                    self.assertEqual(compact["seq"], events.cursor(db))
                    self.assertEqual(normalize_agent_event(compact),
                                     normalize_agent_event(dict(completed, seq=events.cursor(db))))
                    self.assertNotIn("private", row["payload_json"])
                    self.assertEqual(row["status"], "pending")
                hub.log.add(turn("started", "other"))
            finally:
                release.set()
            self.assertTrue(dispatcher.flush())
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        self.assertFalse(dispatcher._worker.is_alive())

    def test_failed_channel_retries_without_resending_successes(self):
        transport = Mock(side_effect=[None, TimeoutError, None])
        other = dict(CHANNEL, url="https://other.test")
        with self.hub(notify_transport=transport) as hub:
            dispatcher = self.notifications(hub, channels=[CHANNEL, other], min_interval=0)
            hub._publish(turn("completed", turn_id="t"), demo=False)
            self.assertTrue(dispatcher.flush())
            with hub.store.transaction() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT attempts FROM outbox")], [1])
                db.execute("UPDATE outbox SET next_retry_at=0")
            self.assertTrue(dispatcher.flush())
            self.assertEqual([call.args[0].url for call in transport.call_args_list],
                             [CHANNEL["url"], other["url"], other["url"]])
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_notification_discard_failure_keeps_the_previous_worker_and_config(self):
        transport = Mock()
        with self.hub(notify_transport=transport) as hub:
            old = self.notifications(hub)
            store = hub.notify_store
            candidate = store._dispatcher(store._state[0])
            self.addCleanup(candidate.close)
            with (patch.object(store, "_dispatcher", return_value=candidate),
                  patch.object(old.outbox, "discard", side_effect=sqlite3.OperationalError("busy")),
                  patch("hyperade_hub_gateway.notify._save") as save):
                self.api("POST", "/api/notify/config", {"events": ["node.online"]}, 503)
                save.assert_not_called()
            self.assertFalse(candidate._worker.is_alive())
            self.assertIs(store._state[1], old)
            hub._publish(turn("completed"), demo=False)
            self.assertTrue(old.flush())
            transport.assert_called_once()

    def test_failed_config_save_rolls_back_the_outbox_discard(self):
        with self.hub(notify_transport=Mock(side_effect=TimeoutError)) as hub:
            old = self.notifications(hub)
            hub._publish(turn("failed"), demo=False)
            self.assertTrue(old.flush())
            with patch("hyperade_hub_gateway.notify._save", side_effect=OSError), self.assertRaises(OSError):
                hub.notify_store.update({"enabled": False})
            self.assertIs(hub.notify_store._state[1], old)
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE status='pending'").fetchone()[0], 1)

    def test_node_and_ephemeral_notifications_survive_delivery_failure(self):
        kinds = ["node.online", "node.offline", "ephemeral.expiring"]
        with self.hub(notify_transport=Mock(side_effect=TimeoutError)) as hub:
            dispatcher = self.notifications(hub, events=kinds, min_interval=0)
            remote = Mock(peer={"id": "remote", "name": "Remote"}, stopped=Event())
            hub.remote["remote"] = remote
            hub._remote_connection_changed(remote, True)
            hub._remote_connection_changed(remote, False)
            node = SimpleNamespace(node_id="worker", name="Worker", expires_at=time() + 60)
            hub.ephemeral._notify(node, "ephemeral.expiring", time())
            self.assertTrue(dispatcher.flush())
            with hub.store.transaction() as db:
                rows = db.execute("SELECT payload_json FROM outbox WHERE attempts=1 ORDER BY id")
                self.assertEqual([json.loads(row[0])["type"] for row in rows], kinds)

    def test_unsubscribe_serializes_with_event_commit(self):
        saving, release = Event(), Event()
        transport = Mock()

        def save(*args):
            saving.set()
            release.wait(3)

        with self.hub(notify_transport=transport) as hub:
            self.notifications(hub)
            with patch("hyperade_hub_gateway.notify._save", save):
                rotate = Thread(target=hub.notify_store.update, args=({"events": []},))
                rotate.start()
                self.assertTrue(saving.wait(2))
                publish = Thread(target=hub._publish, args=(turn("completed"),), kwargs={"demo": False})
                publish.start()
                try:
                    publish.join(0.1)
                    self.assertTrue(publish.is_alive())
                finally:
                    release.set()
                    rotate.join(3)
                    publish.join(3)
            self.assertEqual(hub.log.cursor(), 1)
            self.assertTrue(hub.notify_store._state[1].flush())
            transport.assert_not_called()
            with hub.store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_bounded_close_leaves_unconfirmed_delivery_for_restart(self):
        entered, release = Event(), Event()

        def slow(*args, **kwargs):
            entered.set()
            release.wait(6)

        with self.hub(notify_transport=slow) as hub:
            dispatcher = self.notifications(hub)
            with patch.object(dispatcher.outbox, "finish") as finish:
                hub._publish(turn("failed"), demo=False)
                try:
                    self.assertTrue(entered.wait(2))
                    start = monotonic()
                    hub.close()
                    self.assertLess(monotonic() - start, 4)
                finally:
                    release.set()
                    dispatcher._worker.join(2)
                self.assertFalse(dispatcher._worker.is_alive())
                finish.assert_not_called()
        with closing(StateStore(self.root)) as store, store.transaction() as db:
            self.assertEqual(tuple(db.execute("SELECT status, attempts FROM outbox").fetchone()), ("pending", 0))

    def test_failed_webhook_retries_on_restart_without_renotifying_on_replay(self):
        channel = dict(id="ch-0123456789ab", label="", config=dict(type="webhook", url="https://example.test"))
        config = json.dumps(dict(enabled=True, channels=[channel])).encode()
        (self.root / "notify.json").write_bytes(config)
        transport = Mock(side_effect=TimeoutError)
        with patch("hyperade_hub_gateway.notify.safe_read", return_value=config):
            with self.hub(notify_transport=transport) as hub:
                hub._publish(turn("failed"), demo=False)
                self.assertTrue(hub.notify_store._state[1].flush())
            with closing(StateStore(self.root)) as store, store.transaction() as db:
                self.assertEqual(db.execute("SELECT attempts FROM outbox").fetchone()[0], 1)
                db.execute("UPDATE outbox SET next_retry_at=0")
            transport.side_effect = None
            with self.hub(notify_transport=transport) as hub:
                read_events(self.port, "/api/events?since=0", 1)
                self.assertTrue(hub.notify_store._state[1].flush())
                self.assertEqual(transport.call_count, 2)
                with hub.store.transaction() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_demo_toggle_during_body_read_blocks_real_write(self):
        from hyperade_hub_gateway.server import Handler

        node = Mock(return_value=reply({"thread_id": "thread", "turn_id": "a"}))
        with self.hub(node) as hub:
            for path, payload in (
                (AGENT + "/turns", {"prompt": "hi"}),
                (AGENT + "/worktrees", {"workspace_id": "ws"}),
            ):
                with self.subTest(path=path):
                    if hub.demo_mode:
                        hub.toggle_demo(False)
                    entered, release = Event(), Event()
                    orig_body = Handler._body

                    def paused_body(handler, limit):
                        entered.set()
                        self.assertTrue(release.wait(5))
                        return orig_body(handler, limit)

                    holder = {}

                    def send():
                        holder["res"] = request(self.port, "POST", path, payload)

                    with patch.object(Handler, "_body", paused_body):
                        worker = Thread(target=send)
                        worker.start()
                        self.assertTrue(entered.wait(5))
                        hub.toggle_demo(True)
                        release.set()
                        worker.join(5)
                    self.assertEqual(holder["res"][0], 409, holder["res"])
                    self.assertEqual(json.loads(holder["res"][2])["error"], "demo_mode_changed")
                    node.assert_not_called()

    def test_close_blocks_late_toggle_demo_false(self):
        from hyperade_adapter_base import AdapterError
        from hyperade_hub_gateway import cloudflare_tunnel as cf_mod, onboarding as onb_mod

        hub = Gateway(data_dir=self.root / "demo-close", demo=True)
        hub.close()
        with patch.object(onb_mod, "start_listener", side_effect=AssertionError("listener started")), \
                patch.object(cf_mod.CloudflareTunnel, "start", side_effect=AssertionError("watchdog started")):
            with self.assertRaises(AdapterError) as ctx:
                hub.toggle_demo(False)
            self.assertEqual((ctx.exception.status, ctx.exception.code), (503, "hub_closing"))
            with self.assertRaises(AdapterError) as ctx2:
                hub.attach_primary(Mock())
            self.assertEqual((ctx2.exception.status, ctx2.exception.code), (503, "hub_closing"))
        self.assertTrue(hub.demo_mode)
        self.assertIsNone(hub.store)
        with self.assertRaises(RuntimeError):
            hub._cloudflare.start()

    def test_out_of_order_receipts_preserve_newer_turn_and_install_extension_contract(self):
        from hyperade_ops_dx import ext_cli

        entered, release = Event(), Event()

        def dispatch(method, target, headers, body):
            data = json.loads(body)
            if data["prompt"] == "A":
                entered.set()
                self.assertTrue(release.wait(5))
                return reply({"thread_id": "thread", "turn_id": "a", "turn_seq": 2, "node_instance_id": "inst1"})
            return reply({"thread_id": "thread", "turn_id": "b", "turn_seq": 3, "node_instance_id": "inst1"})

        with self.hub(dispatch) as hub:
            t_a = Thread(target=lambda: self.api("POST", AGENT + "/turns", {"prompt": "A", "thread_id": "thread"}))
            t_a.start()
            self.assertTrue(entered.wait(5))
            self.api("POST", AGENT + "/turns", {"prompt": "B", "thread_id": "thread"})
            hub.log.add(turn("approval_required", turn_id="b", request_id="r1"))
            release.set()
            t_a.join(5)
            row, = self.tasks()
            self.assertEqual((row["state"], row["turn_count"]), ("WAITING_APPROVAL", 1))

            # Frozen onboarding.install_extension keyword contract with Track A.
            captured = {}

            def fake_install(ext_id, **kwargs):
                captured["ext_id"] = ext_id
                captured["kwargs"] = kwargs
                with kwargs["commit_lock"]():
                    kwargs["on_commit"]()
                return {"id": ext_id, "installed": True}

            with patch.object(ext_cli, "install_extension", fake_install):
                res = hub.install_extension("sample-ext", release_tag="v1.0.0", expected_version="1.0.0",
                                            expected_sha256="a" * 64, trust=True, accept_warnings=True)
            self.assertTrue(res["reloaded"])
            for k, v in dict(release_tag="v1.0.0", expected_version="1.0.0", expected_sha256="a" * 64,
                             trust=True, accept_warnings=True, notify_hub=False).items():
                self.assertEqual(captured["kwargs"][k], v)
            with self.assertRaises(TypeError):
                hub.install_extension("sample-ext", version="1.0.0")

    def test_revb_write_scope_reentrancy_routes_close_recovery_and_instance(self):
        import time
        from types import SimpleNamespace
        from hyperade_adapter_base import AdapterError
        from hyperade_hub_gateway.remote import RemoteNode
        from hyperade_hub_gateway.server import Handler
        from hyperade_state_store import tasks

        node = Mock(return_value=reply({"thread_id": "thread", "turn_id": "a"}))
        with self.hub(node) as hub:
            # #1: delayed projection with stale generation is dropped instead of resurrecting a task.
            hub.ssh_nodes._links["box"] = SimpleNamespace(spec={"id": "box", "registration_id": "2" * 32})
            ran = []
            try:
                hub.log._projections.append((lambda db: ran.append(True), "box", "1" * 32))
                hub.log.project()
                self.assertEqual(ran, [])
            finally:
                hub.ssh_nodes._links.pop("box", None)

            # #4: /api/drop/clips and /api/mesh/unpair reject demo toggle during body read with 409.
            for path, payload in (("/api/drop/clips", {"text": "hi"}), ("/api/mesh/unpair", {"node_id": "peer"})):
                if hub.demo_mode:
                    hub.toggle_demo(False)
                entered, release = Event(), Event()
                orig_body = Handler._body

                def paused_body(handler, limit):
                    entered.set()
                    self.assertTrue(release.wait(5))
                    return orig_body(handler, limit)

                holder = {}
                with patch.object(Handler, "_body", paused_body):
                    worker = Thread(target=lambda: holder.setdefault("res", request(self.port, "POST", path, payload)))
                    worker.start()
                    self.assertTrue(entered.wait(5))
                    hub.toggle_demo(True)
                    release.set()
                    worker.join(5)
                self.assertEqual(holder["res"][0], 409, holder["res"])
                self.assertEqual(json.loads(holder["res"][2])["error"], "demo_mode_changed")
            hub.toggle_demo(False)

            # #4 & #5: re-entrant write_scope on same thread succeeds while toggle_demo waits; drain timeout returns 503.
            hub._drain_timeout = 0.15
            entered, toggled = Event(), Event()
            err = {}

            def switch():
                try:
                    hub.toggle_demo(True)
                except AdapterError as exc:
                    err["code"] = (exc.status, exc.code)
                finally:
                    toggled.set()

            with hub.write_scope(allow_demo=False):
                t = Thread(target=switch)
                t.start()
                deadline = time.monotonic() + 2
                while not hub._mode_switching and time.monotonic() < deadline:
                    time.sleep(0.01)
                with hub.write_scope(allow_demo=False):
                    entered.set()
                self.assertTrue(toggled.wait(2))
                t.join(2)
            self.assertTrue(entered.is_set())
            self.assertEqual(err.get("code"), (503, "hub_busy"))
            self.assertFalse(hub._mode_switching)
            self.assertFalse(hub.demo_mode)
            hub._drain_timeout = 10.0

            # #8: _track_instance never promotes an unconfirmed receipt over a confirmed instance.
            remote = Mock(spec=RemoteNode)
            hub._node_instances[("peer", "")] = "i1"
            self.assertEqual(hub._track_instance("peer", "", remote, "i2"), "i1")
            remote.request.return_value = reply({"ok": True, "instance_id": "i2"})
            hub.remote["peer"] = remote
            with patch.object(hub, "_node", return_value=remote):
                remote.request.side_effect = [
                    reply({"thread_id": "rt", "turn_id": "t2", "turn_seq": 1, "node_instance_id": "i2"}),
                    reply({"ok": True, "instance_id": "i1"}),  # /status rejects i2
                ]
                with hub.store.transaction() as db:
                    tasks.start(db, ("peer", "codex", "rt"), {"turn_id": "t1", "turn_seq": 5, "node_instance_id": "i1"},
                                explicit=True, live_instance="i1")
                hub.task_request("peer", remote, "/node/v1/agents/codex/turns", {},
                                 json.dumps({"prompt": "stale", "thread_id": "rt"}).encode())
                with hub.store.transaction() as db:
                    self.assertEqual(tasks.list_tasks(db, node_id="peer")[0]["node_instance_id"], "i1")
                remote.request.side_effect = [
                    reply({"thread_id": "rt", "turn_id": "t3", "turn_seq": 1, "node_instance_id": "i3"}),
                    reply({"ok": True, "instance_id": "i3"}),  # /status confirms i3
                ]
                hub.task_request("peer", remote, "/node/v1/agents/codex/turns", {},
                                 json.dumps({"prompt": "fresh", "thread_id": "rt"}).encode())
                with hub.store.transaction() as db:
                    self.assertEqual(tasks.list_tasks(db, node_id="peer")[0]["node_instance_id"], "i3")
            del hub.remote["peer"]

            # #6: exit-demo partial failure in _reload_extensions rolls back to demo and succeeds on retry.
            hub.toggle_demo(True)
            orig_reload = hub._reload_extensions
            calls = [0]

            def flaky_reload():
                calls[0] += 1
                if calls[0] == 1:
                    raise AdapterError(503, "state_lock_timeout", "locked")
                return orig_reload()

            with patch.object(hub, "_reload_extensions", side_effect=flaky_reload):
                with self.assertRaises(AdapterError) as ctx:
                    hub.toggle_demo(False)
                self.assertEqual(ctx.exception.code, "state_lock_timeout")
                self.assertTrue(hub.demo_mode)
                hub.toggle_demo(False)
                self.assertFalse(hub.demo_mode)
                self.assertFalse(hub._recovery_pending)

            # #6: partial failure after _reload_extensions marks _recovery_pending so retry completes recovery.
            hub.toggle_demo(True)
            with patch.object(hub, "_restore_cloudflare", side_effect=RuntimeError("cf boom")):
                with self.assertRaisesRegex(RuntimeError, "cf boom"):
                    hub.toggle_demo(False)
            self.assertTrue(hub._recovery_pending)
            hub.toggle_demo(False)
            self.assertFalse(hub._recovery_pending)

        # #5: close() sets closed immediately and returns promptly even when _setup_lock is held.
        hub2 = Gateway(data_dir=self.root / "close-fast", demo=True)
        hub2._close_lock_timeout = 0.15
        held, release = Event(), Event()

        def hold():
            with hub2._setup_lock:
                held.set()
                release.wait(5)

        holder_thread = Thread(target=hold)
        holder_thread.start()
        self.assertTrue(held.wait(2))
        try:
            t0 = time.monotonic()
            hub2.close()
            elapsed = time.monotonic() - t0
            self.assertTrue(hub2.closed.is_set())
            self.assertLess(elapsed, 2.0)
        finally:
            release.set()
            holder_thread.join(2)

    def test_rev_r1_deadlock_mesh_cleanup_cold_replay_probe_and_close(self):
        import sqlite3
        import time
        from hyperade_adapter_base import AdapterError
        from hyperade_hub_gateway.gateway import EventLog
        from hyperade_hub_gateway.remote import RemoteNode
        from hyperade_state_store import events, tasks

        with self.hub(Mock(return_value=reply({"thread_id": "t", "turn_id": "a"}))) as hub:
            # Rev-A R1 #1: write_scope called on the same thread during toggle_demo reload raises 409 (no deadlock).
            caught = {}
            orig_reload = hub._reload_extensions

            def bad_reload():
                try:
                    with hub.write_scope(allow_demo=False):
                        pass
                except AdapterError as exc:
                    caught["err"] = (exc.status, exc.code)
                return orig_reload()

            with patch.object(hub, "_reload_extensions", side_effect=bad_reload):
                hub.toggle_demo(True)
            self.assertEqual(caught.get("err"), (409, "demo_mode_changed"))
            hub.toggle_demo(False)

            # #8: enter-demo timeout replaces _agent_setup_cancel with a fresh unset Event (old ref stays set).
            hub._drain_timeout = 0.1
            old_cancel = hub._agent_setup_cancel
            with hub.write_scope(allow_demo=False):
                with self.assertRaises(AdapterError) as ctx:
                    hub.toggle_demo(True)
                self.assertEqual(ctx.exception.code, "hub_busy")
            self.assertTrue(old_cancel.is_set())
            self.assertIsNot(hub._agent_setup_cancel, old_cancel)
            self.assertFalse(hub._agent_setup_cancel.is_set())
            hub._drain_timeout = 10.0

            # #9: exit-demo rollback restores demo_mode=True and demotes published extensions even on broken DB.
            hub.toggle_demo(True)
            published_ext = Mock()
            orig_ext = hub.extensions

            def failing_reload_after_publish():
                hub.extensions = published_ext
                raise RuntimeError("reload boom")

            orig_reset = hub.log.reset
            orig_bind = hub.notify_store.bind_store
            with patch.object(hub, "_reload_extensions", side_effect=failing_reload_after_publish), \
                    patch.object(hub, "_reload_extensions_locked", side_effect=RuntimeError("swap fail")), \
                    patch.object(hub.log, "reset", side_effect=lambda s=None: (_ for _ in ()).throw(sqlite3.DatabaseError("corrupt")) if s is None else orig_reset(s)), \
                    patch.object(hub.notify_store, "bind_store", side_effect=lambda s=None: (_ for _ in ()).throw(sqlite3.DatabaseError("corrupt")) if s is None else orig_bind(s)):
                with self.assertRaisesRegex(RuntimeError, "reload boom"):
                    hub.toggle_demo(False)
            self.assertTrue(hub.demo_mode)
            self.assertIs(hub.extensions, orig_ext)
            published_ext.close.assert_called_once()
            self.assertIsNone(hub.log.store)
            hub.toggle_demo(False)

            # #1 & #3: mesh unpair failure still detaches, revokes, and closes client, blocks reuse, then retries cleanly;
            # same-ID re-pair isolates old tasks via node_generations.
            gen1 = hub._ensure_mesh_generation("peer1")
            with hub.store.transaction() as db:
                tasks.start(db, ("peer1", "codex", "mt"), {"turn_id": "m1"}, explicit=True, node_generation=gen1)
            peer = Mock(peer={"id": "peer1", "public_key": "pk1", "name": "P1", "tailscale_ip": "100.64.0.2", "port": 18090})
            peer.revoke.return_value = True
            hub.remote["peer1"] = peer
            with patch.object(events, "purge_node", side_effect=sqlite3.OperationalError("db locked")):
                with self.assertRaises(sqlite3.OperationalError):
                    hub.unpair_node("peer1")
            self.assertNotIn("peer1", hub.remote)
            self.assertIsNone(hub._node("peer1", False))
            peer.revoke.assert_called_once()
            peer.close.assert_called_once()
            with self.assertRaises(AdapterError) as cctx:
                hub._check_mesh_id(peer.peer, None)
            self.assertEqual((cctx.exception.status, cctx.exception.code), (409, "node_id_already_registered"))
            # Retry cleanup succeeds and revokes old task + allows fresh generation on re-pair.
            st, _, raw = hub.unpair_node("peer1")
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw)["unpaired"])
            gen2 = hub._ensure_mesh_generation("peer1", force_new=True)
            self.assertNotEqual(gen2, gen1)
            with hub.store.transaction() as db:
                self.assertEqual(tasks.list_tasks(db, node_id="peer1"), [])
                self.assertIsNone(tasks.start(db, ("peer1", "codex", "mt"), {"turn_id": "m2"},
                                              explicit=True, node_generation=gen1))
                self.assertIsNotNone(tasks.start(db, ("peer1", "codex", "mt"), {"turn_id": "m3"},
                                                 explicit=True, node_generation=gen2))

            # #2: cold SSE replay across reopened EventLog skips in-place _purged middle seq without stalling.
            base_cursor = hub.log.cursor()
            hub.log.add({"type": "turn.delta", "node_id": "keep", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "10"}})
            hub.log.add({"type": "turn.delta", "node_id": "dropme", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "11"}})
            hub.log.add({"type": "turn.delta", "node_id": "keep", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "12"}})
            with hub.store.transaction() as db:
                events.purge_node(db, "dropme")
            cold = EventLog(hub.store)
            stop = Event()
            stream = cold.read(base_cursor, stop)
            f1 = json.loads(next(stream).decode().split("data: ", 1)[1])
            f2 = json.loads(next(stream).decode().split("data: ", 1)[1])
            self.assertEqual((f1["payload"]["delta"], f2["payload"]["delta"]), ("10", "12"))
            # Tail _purged row advances cursor cleanly and yields a subsequent live event.
            tail_cursor = cold.cursor()
            cold.add({"type": "turn.delta", "node_id": "dropme2", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "gone"}})
            with hub.store.transaction() as db:
                events.purge_node(db, "dropme2")
            cold2 = EventLog(hub.store)
            got_live = []
            def reader():
                s = cold2.read(tail_cursor, stop, deadline=time.time() + 3)
                got_live.append(json.loads(next(s).decode().split("data: ", 1)[1]))
            rt = Thread(target=reader)
            rt.start()
            time.sleep(0.05)
            cold2.add({"type": "turn.delta", "node_id": "keep", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "live"}})
            rt.join(3)
            stop.set()
            self.assertEqual(got_live[0]["payload"]["delta"], "live")

            # #10: concurrent /status probes are serialized per slot; probe 1 (i1) cannot evict probe 2 (i2).
            remote = Mock(spec=RemoteNode)
            p1_in, p1_go, p2_in = Event(), Event(), Event()
            status_calls = [0]

            def remote_req(method, target, headers, body):
                if target.endswith("/status"):
                    status_calls[0] += 1
                    n = status_calls[0]
                    if n == 1:
                        p1_in.set()
                        self.assertTrue(p1_go.wait(5))
                        return reply({"ok": True, "instance_id": "i1"})
                    p2_in.set()
                    return reply({"ok": True, "instance_id": "i2"})
                prompt = json.loads(body)["prompt"]
                inst = "i1" if prompt == "p1" else "i2"
                return reply({"thread_id": "pt", "turn_id": prompt, "turn_seq": 1, "node_instance_id": inst})

            remote.request.side_effect = remote_req
            hub.remote["pnode"] = remote
            t1 = Thread(target=hub.task_request, args=("pnode", remote, "/node/v1/agents/codex/turns", {}, b'{"prompt":"p1","thread_id":"pt"}'))
            t2 = Thread(target=hub.task_request, args=("pnode", remote, "/node/v1/agents/codex/turns", {}, b'{"prompt":"p2","thread_id":"pt"}'))
            t1.start()
            self.assertTrue(p1_in.wait(3))
            t2.start()
            time.sleep(0.05)
            self.assertFalse(p2_in.is_set())  # Serialized behind probe 1.
            p1_go.set()
            t1.join(3)
            t2.join(3)
            self.assertTrue(p2_in.is_set())
            self.assertEqual(hub._node_instances[("pnode", "")], "i2")
            del hub.remote["pnode"]

        # #7: close(timeout=0.1) returns promptly even when hub.lock is held (bounding ssh_nodes.close).
        hub3 = Gateway(data_dir=self.root / "close-lock", demo=True)
        held, release = Event(), Event()
        def hold_lock():
            with hub3.lock:
                held.set()
                release.wait(5)
        th = Thread(target=hold_lock)
        th.start()
        self.assertTrue(held.wait(2))
        try:
            t0 = time.monotonic()
            hub3.close(timeout=0.1)
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertTrue(hub3.closed.is_set())
            self.assertTrue(hub3.ssh_nodes._closed)
        finally:
            release.set()
            th.join(2)

    def test_revb_r1b_reverse_revoke_retry_orphan_rollback_and_purge_seq(self):
        from hyperade_adapter_base import AdapterError
        from hyperade_hub_gateway.local import EmbeddedNode
        from hyperade_node_agent import NodeApp
        from hyperade_state_store import events, tasks

        app = NodeApp("local", data_dir=self.root / "r1b-local", drop_enabled=False, adapters={}, auto_probe=False)
        self.addCleanup(app.close)
        with self.hub() as hub:
            hub.local = EmbeddedNode(app)
            # #1: reverse peer revocation failure stays pending across retry even after client is detached.
            hub.registry["nodes"].append({
                "id": "mp1", "name": "MP1", "tailscale_ip": "100.64.0.9", "port": 18090,
                "public_key": "ed25519:" + "A" * 43, "reverse_peer_id": "rev-peer-1",
            })
            mp = Mock(peer={"id": "mp1", "public_key": "ed25519:" + "A" * 43, "reverse_peer_id": "rev-peer-1"})
            mp.revoke.return_value = True
            hub.remote["mp1"] = mp
            calls = []
            def flaky_revoke(pid, *, notify=True):
                calls.append(pid)
                if len(calls) == 1:
                    raise OSError("disk full")
            with patch.object(app, "revoke_peer", side_effect=flaky_revoke):
                with self.assertRaises(OSError):
                    hub.unpair_node("mp1")
                self.assertNotIn("mp1", hub.remote)
                mp.close.assert_called_once()
                # Registry row and pending reverse revoke are preserved until retry succeeds.
                self.assertTrue(any(n["id"] == "mp1" for n in hub.registry["nodes"]))
                self.assertIn("rev-peer-1", hub._pending_reverse_revokes["mp1"])
                st, _, raw = hub.unpair_node("mp1")
                self.assertEqual((st, json.loads(raw)["unpaired"]), (200, True))
            self.assertEqual(calls, ["rev-peer-1", "rev-peer-1"])
            self.assertNotIn("mp1", hub._pending_reverse_revokes)
            self.assertNotIn("mp1", hub._pending_mesh_cleanup)
            self.assertFalse(any(n["id"] == "mp1" for n in hub.registry["nodes"]))

            # #3: first-time _install_mesh_row failure rolls back newly created node_generations row.
            row = {"id": "newp", "name": "NewP", "tailscale_ip": "100.64.0.10", "port": 18090,
                   "public_key": "ed25519:" + "B" * 43, "adapters": ["codex"], "drop_enabled": False,
                   "kind": "host", "transport": "tailscale"}
            with patch.object(hub, "_connect", side_effect=RuntimeError("connect fail")):
                with self.assertRaisesRegex(RuntimeError, "connect fail"):
                    hub._install_mesh_row(row, dict(hub.registry, nodes=[row]))
            with hub.store.transaction() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM node_generations WHERE node_id='newp'").fetchone())
            # Defense-in-depth: orphan node_generations row matching an SSH node never wipes SSH events or legacy tasks.
            hub.ssh_nodes._links["sshbox"] = Mock()
            hub.ssh_nodes._links["sshbox"].spec = {"id": "sshbox", "registration_id": "c" * 32}
            try:
                with hub.store.transaction() as db:
                    db.execute("INSERT INTO node_generations(node_id, generation) VALUES ('sshbox', 'stale-mesh')")
                    tasks.start(db, ("sshbox", "codex", "t-ssh"), {"turn_id": "s1"}, explicit=True, node_generation="c" * 32)
                    events.append(db, dict(node_id="sshbox", adapter_id="codex", thread_id="t-ssh",
                                           type="turn.delta", payload={"delta": "keep-ssh"}), node_generation="c" * 32)
                hub._load_mesh_generations()
                with hub.store.transaction() as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM node_generations WHERE node_id='sshbox'").fetchone())
                    self.assertEqual(db.execute("SELECT count(*) FROM events WHERE node_id='sshbox'").fetchone()[0], 1)
                    self.assertEqual(tasks.list_tasks(db, node_id="sshbox")[0]["state"], "RUNNING")
            finally:
                hub.ssh_nodes._links.pop("sshbox", None)

            # S2: purge_node increments _purge_seq so an already-fetched SSE batch skips the just-purged frame.
            from hyperade_hub_gateway.gateway import EventLog
            log = EventLog(hub.store)
            c0 = log.cursor()
            log.add({"type": "turn.delta", "node_id": "keep", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "k1"}})
            log.add({"type": "turn.delta", "node_id": "vict", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "secret"}})
            log.add({"type": "turn.delta", "node_id": "keep", "adapter_id": "codex", "thread_id": "t", "payload": {"delta": "k2"}})
            stop = Event()
            stream = log.read(c0, stop)
            first = json.loads(next(stream).decode().split("data: ", 1)[1])
            self.assertEqual(first["payload"]["delta"], "k1")
            log.purge_node("vict")
            second = json.loads(next(stream).decode().split("data: ", 1)[1])
            self.assertEqual(second["payload"]["delta"], "k2")
            stop.set()
