"""Lock boundary tests. Pause one operation, never infer progress from a sleep."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway import automations, ephemeral, notify
from hyperade_hub_gateway.approvals import ExternalApprovalStore
from hyperade_hub_gateway.gateway import Gateway
from hyperade_hub_gateway.local import UnavailableNode
from hyperade_hub_gateway.remote import PREFIX, CursorReset, _Connection, reply
from hyperade_loopback_auth.fs import read_private
from hyperade_mesh_auth import HEADER_NONCE, HEADER_SESSION_ID, aead, sign_session_request
from hyperade_state_store import StateStore
from test_aead_transport import TransportFixture
from test_automations import AUTO, ITEM, KEY, ROOT, RULE, BODY, custom
from test_external_approvals import PROMPT
from test_ephemeral_compute import TestClock


@contextmanager
def blocked(obj, name, *, after=False):
    """Hold the first call, allowing later calls through for the competing operation."""
    entered, release = Event(), Event()
    original = getattr(obj, name)

    def pause(*args, **kwargs):
        if entered.is_set():
            return original(*args, **kwargs)
        if after:
            value = original(*args, **kwargs)
        entered.set()
        if not release.wait(6):
            raise AssertionError("Competing operation blocked")
        return value if after else original(*args, **kwargs)

    with patch.object(obj, name, pause):
        try:
            yield entered
        finally:
            release.set()


class EphemeralTests(unittest.TestCase):
    def setUp(self):
        self.clock = TestClock()
        hub = SimpleNamespace(closed=Event(), demo_mode=False, notify_store=Mock())
        self.manager = ephemeral.EphemeralManager(hub, clock=self.clock)
        self.manager.task_clock = TestClock()
        self.pool = ThreadPoolExecutor(4)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.manager.close)
        self.node = self.add_node("worker", "first")
        # Isolate the post-authentication races; HTTP tests exercise the real verifier.
        self.manager.store.get = Mock(return_value=object())
        self.manager.mac.verify = Mock(return_value=SimpleNamespace(ok=True, node_id=self.node.node_id))

    def add_node(self, name, sid):
        row = dict(label=name, capabilities=("drop",), session_ttl_seconds=60, warning_before_s=15)
        node = ephemeral.EphemeralNode(self.manager, name, sid, row, self.clock())
        node.drop_enabled = True
        with self.manager.cv:
            self.manager.nodes[name] = node
        return node

    def reverse(self, op, task=None):
        data = ({"telemetry": {"drop_enabled": True}} if not task else
                dict(task_id=task.id, status=200, headers={}, body_b64="e30="))
        return self.manager.reverse(ephemeral.API + op, {HEADER_SESSION_ID: "first"}, json.dumps(data).encode())

    def test_slow_notifier_allows_other_worker_round_trip_and_drops_old_generation(self):
        manager = self.manager
        stale = self.add_node("old", "second")
        self.clock.advance(45)
        self.node.last_seen = self.clock()
        dispatcher = manager.hub.notify_store
        with blocked(dispatcher, "dispatch_event") as entered:
            ticking = self.pool.submit(manager.tick)
            self.assertTrue(entered.wait(2))
            self.assertEqual(len(self.pool.submit(manager.snapshot).result(2)[0]), 2)
            with manager.cv:
                manager._remove(stale, "disconnected", self.clock())
            self.add_node("old", "third")
            waiting = self.pool.submit(manager.submit, self.node, "drop_recent", {}, b"")
            with manager.cv:
                self.assertTrue(manager.cv.wait_for(lambda: self.node.queue, 2))
            self.assertEqual(self.reverse("poll")[0], 200)
            self.reverse("reply", self.node.inflight)
            self.assertEqual(waiting.result(2)[0], 200)
        ticking.result(2)
        manager.tick()
        dispatcher.dispatch_event.assert_called_once()
        self.assertEqual(dispatcher.dispatch_event.call_args.args[0]["type"], "ephemeral.expiring")

    def test_replaced_node_cannot_receive_task_after_encoding_or_poll_after_parsing(self):
        manager = self.manager
        with blocked(ephemeral.base64, "b64encode") as encoding, blocked(ephemeral, "_object") as parsing:
            submitting = self.pool.submit(manager.submit, self.node, "drop_recent", {}, b"")
            polling = self.pool.submit(self.reverse, "poll")
            self.assertTrue(encoding.wait(2) and parsing.wait(2))
            self.pool.submit(manager.snapshot).result(2)
            with manager.cv:
                manager._remove(self.node, "disconnected", self.clock())
            fresh = self.add_node("worker", "new")
        for future, code in ((submitting, "ephemeral_offline"), (polling, "invalid_session")):
            with self.assertRaises(AdapterError) as error:
                future.result(2)
            self.assertEqual(error.exception.code, code)
        self.assertFalse(fresh.queue or fresh.polling)

    def test_pairing_lookup_defers_delivery_until_outer_condition_is_released(self):
        manager = self.manager
        self.clock.advance(26)
        dispatch = manager.hub.notify_store.dispatch_event
        with manager.cv:
            self.assertFalse(manager.get("worker").online)
            dispatch.assert_not_called()
        manager.tick()
        manager.tick()
        dispatch.assert_called_once()

    def test_reply_decode_and_validation_cannot_finish_a_replaced_task(self):
        manager = self.manager
        for obj, name in ((ephemeral.base64, "b64decode"), (ephemeral, "decode_json")):
            task = ephemeral._Task("drop_recent", {}, b"", manager.task_clock())
            task.execution_deadline = manager.task_clock() + 10
            self.node.inflight = task
            data = dict(task_id=task.id, status=200, headers={}, body_b64="e30=")
            with self.subTest(name=name), blocked(obj, name) as entered:
                replying = self.pool.submit(manager._reply, self.node, "first", task, data)
                self.assertTrue(entered.wait(2))
                self.pool.submit(manager.snapshot).result(2)
                with manager.cv:
                    other = ephemeral._Task("drop_recent", {}, b"", manager.task_clock())
                    other.execution_deadline = task.execution_deadline
                    self.node.inflight = other
            with self.assertRaises(AdapterError) as error:
                replying.result(2)
            self.assertEqual(error.exception.code, "unknown_task")
            self.assertIs(self.node.inflight, other)
            self.assertIsNone(task.result)
            self.assertIsNone(other.result)

    def test_poll_encode_rechecks_pickup_deadline_and_close_joins_outside_cv(self):
        manager = self.manager
        task = ephemeral._Task("drop_recent", {}, b"", manager.task_clock())
        self.node.queue.append(task)
        with blocked(ephemeral, "reply") as entered:
            poll = self.pool.submit(self.reverse, "poll")
            self.assertTrue(entered.wait(2))
            self.pool.submit(manager.snapshot).result(2)
            manager.task_clock.advance(23)
        status, _, raw = poll.result(2)
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(raw)["task"])
        self.assertIsNone(self.node.inflight)
        self.assertEqual(self.reverse("poll")[0], 200)
        with self.assertRaises(AdapterError) as late:
            self.reverse("reply", task)
        self.assertEqual(late.exception.status, 404)
        manager._start()
        with blocked(manager.thread, "join") as joining:
            closing = self.pool.submit(manager.close)
            self.assertTrue(joining.wait(2))
            self.pool.submit(manager.snapshot).result(2)
        closing.result(2)
        self.assertFalse(manager.thread.is_alive())

    def test_notice_generated_at_poll_commit_does_not_consume_execution_deadline(self):
        manager = self.manager
        other = self.add_node("other", "second")
        manager._start()
        waiting = self.pool.submit(manager.submit, self.node, "drop_recent", {}, b"", execution_timeout=1)
        with manager.cv:
            self.assertTrue(manager.cv.wait_for(lambda: self.node.queue, 2))
        with blocked(manager, "_notify") as notifying:
            with blocked(ephemeral, "reply") as encoding:
                poll = self.pool.submit(self.reverse, "poll")
                self.assertTrue(encoding.wait(2))
                with manager.cv:
                    other.last_seen -= manager.heartbeat + 1
            self.assertTrue(notifying.wait(2))
            payload = json.loads(poll.result(2)[2])
            task = self.node.inflight
            self.assertEqual(payload["task"], task.wire)
            self.assertEqual(self.reverse("reply", task)[0], 200)
            self.assertEqual(waiting.result(2)[0], 200)
            manager.task_clock.advance(2)  # Delivery is still blocked after the deadline.

    def test_monitor_continues_fifo_after_a_notice_raises(self):
        manager = self.manager
        delivered, seen = Event(), []

        def notify_one(node, kind, now):
            seen.append(kind)
            if len(seen) == 1:
                raise RuntimeError("observer failed")
            delivered.set()

        with patch.object(manager, "_notify", notify_one), self.assertLogs(ephemeral.logger, "WARNING"):
            with manager.cv:
                manager._queue_notice(self.node, "node.online", self.clock())
                manager._queue_notice(self.node, "ephemeral.expiring", self.clock())
                manager._start()
            self.assertTrue(delivered.wait(2))
            self.assertTrue(manager.thread.is_alive())
            delivered.clear()
            with manager.cv:
                manager._queue_notice(self.node, "node.offline", self.clock())
            self.assertTrue(delivered.wait(2))
        self.assertEqual(seen, ["node.online", "ephemeral.expiring", "node.offline"])


class ApprovalTests(unittest.TestCase):
    def test_slow_drainer_does_not_block_producers_or_waiters(self):
        seen = []
        store = ExternalApprovalStore(on_change=lambda row, **kw: seen.append((row["status"], kw["notify"])))
        with ThreadPoolExecutor(4) as pool:
            with blocked(store, "_on_change") as entered:
                first = pool.submit(store.create, PROMPT)
                self.assertTrue(entered.wait(2))
                aid = store.list_pending()[0]["id"]
                waiting = pool.submit(store.get, aid, wait=True)
                second = pool.submit(store.create, PROMPT).result(2)
                pool.submit(store.respond, aid, "deny").result(2)
                self.assertEqual(waiting.result(2)["status"], "denied")
                self.assertEqual(store.cancel(aid)["status"], "denied")
                pool.submit(store.cancel, second["id"]).result(2)
                self.assertFalse(seen)
            first.result(2)
        self.assertEqual(seen, [("pending", True), ("denied", False), ("cancelled", False)])

    def test_reentrant_callback_error_does_not_strand_fifo(self):
        seen, errors = [], []

        def on_change(row, **kw):
            seen.append(row["status"])
            if len(seen) == 1:
                store.respond(row["id"], "deny")
                store.create(PROMPT)
                raise RuntimeError("observer failed")

        def produce():
            try:
                store.create(PROMPT)
            except RuntimeError as exc:
                errors.append(str(exc))

        store = ExternalApprovalStore(on_change=on_change)
        writer = Thread(target=produce, daemon=True)
        writer.start()
        writer.join(2)
        self.assertFalse(writer.is_alive())
        self.assertEqual(errors, ["observer failed"])
        store.cancel_all(silent=False)
        self.assertEqual(seen, ["pending", "denied", "pending", "cancelled"])

    def test_invalidation_between_claim_and_callback(self):
        for action in ("pause", "cancel_all", "close"):
            with self.subTest(action=action), ThreadPoolExecutor(2) as pool:
                observer = Mock()
                store = ExternalApprovalStore(on_change=observer)
                with blocked(store, "_emit") as entered:
                    writer = pool.submit(store.create, PROMPT)
                    self.assertTrue(entered.wait(2))
                    if action == "pause":
                        store.set_paused(True)
                        store.set_paused(False)
                    else:
                        pool.submit(getattr(store, action)).result(2)
                self.assertEqual(store.get(writer.result(2)["id"])["status"], "cancelled")
                observer.assert_not_called()


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = StateStore(self.root)
        self.addCleanup(self.store.close)
        self.pool = ThreadPoolExecutor(3)
        self.addCleanup(self.pool.shutdown)

    def check_progress(self, service):
        def probe():
            with self.store.transaction() as db:
                db.execute("SELECT 1")
            with service._lock:
                return True
        self.assertTrue(self.pool.submit(probe).result(2))

    def notifications(self):
        service = notify.NotifyStore(self.root, transport=Mock())
        self.addCleanup(service.close)
        service.bind_store(self.store)
        service.update({"enabled": True, "add_channel": {"type": "webhook", "url": "https://example.test"}})
        return service

    def queue(self, service):
        with self.store.transaction() as db:
            outbox = service._state[1].outbox
            outbox.put(db, {"type": "turn.completed", "payload": {}})
            db.execute("UPDATE outbox SET next_retry_at=1e12")
            return outbox.kind

    def check_queue(self, kind):
        with self.store.transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT kind FROM outbox")], [kind])
        self.assertFalse(list(self.root.glob(".notify-*")))

    def test_slow_notify_fsync_and_stale_editor_leave_winning_outbox_intact(self):
        def stable_config(config):
            # The worker can finish polling the delayed outbox between snapshots.
            stats = config["stats"].copy()
            self.assertIsInstance(stats.pop("active"), bool)
            self.assertIs(stats["closed"], False)
            return {**config, "stats": stats}

        service = self.notifications()
        with blocked(os, "fsync") as entered:
            losing = self.pool.submit(service.update, {"enabled": False})
            self.assertTrue(entered.wait(2))
            self.check_progress(service)
            winning = self.pool.submit(service.update, {"min_interval": 8}).result(2)
            winning_revision = service._revision
            kind = self.queue(service)
        with self.assertRaises(AdapterError) as error:
            losing.result(2)
        self.assertEqual(error.exception.status, 409)
        current = service.public_config()
        self.assertEqual(stable_config(current), stable_config(winning))
        self.assertEqual(service._revision, winning_revision)
        saved = json.loads((self.root / "notify.json").read_bytes())
        self.assertEqual((saved["enabled"], saved["min_interval"]), (True, 8))
        self.check_queue(kind)

    @contextmanager
    def reject_commit(self, before=None):
        def deny(action, arg, *_):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                if before:
                    before()
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with self.store.transaction() as db:
            db.set_authorizer(deny)
        try:
            yield
        finally:
            with self.store.transaction() as db:
                db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

    def test_failed_notify_commit_restores_file_worker_and_pending_delivery(self):
        service = self.notifications()
        kind = self.queue(service)
        path = self.root / "notify.json"
        before, state = path.read_bytes(), service._state
        with self.reject_commit(), self.assertRaises(AdapterError) as error:
            service.update({"enabled": False})
        self.assertEqual(error.exception.status, 503)
        self.assertIs(service._state, state)
        self.assertEqual(path.read_bytes(), before)
        self.check_queue(kind)

    def test_failed_first_commit_only_removes_our_new_file(self):
        service = notify.NotifyStore(self.root)
        self.addCleanup(service.close)
        service.bind_store(self.store)
        with self.reject_commit(), self.assertRaises(AdapterError) as error:
            service.update({"events": []})
        self.assertEqual(error.exception.code, "notify_unavailable")
        self.assertFalse((self.root / "notify.json").exists())
        self.assertFalse(list(self.root.glob(".notify-*")))

    def test_post_rename_stat_error_restores_config_without_outbox(self):
        service = notify.NotifyStore(self.root)
        self.addCleanup(service.close)
        service.update({"min_interval": 3})
        path = self.root / "notify.json"
        before, version, revision = path.read_bytes(), service._revision, notify._revision
        failed = False

        def fail_once(target):
            nonlocal failed
            current = revision(target)
            if target == path and current != version and not failed:
                failed = True
                raise OSError("post-rename read failed")
            return current

        with patch.object(notify, "_revision", fail_once), self.assertRaisesRegex(OSError, "post-rename"):
            service.update({"min_interval": 4})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(service._revision, revision(path))
        self.assertFalse(list(self.root.glob(".notify-*")))

    def test_failed_commit_does_not_overwrite_a_newer_file_and_preserves_backup(self):
        service = self.notifications()
        kind = self.queue(service)
        path = self.root / "notify.json"
        before, state = path.read_bytes(), service._state
        newer = self.root / "other.token"
        newer.write_bytes(b'{"enabled":false,"min_interval":7}')
        with self.reject_commit(lambda: newer.replace(path)), self.assertRaises(AdapterError) as error:
            service.update({"enabled": False})
        self.assertEqual(error.exception.code, "notify_recovery_required")
        self.assertEqual(json.loads(path.read_bytes())["min_interval"], 7)
        self.assertIs(service._state, state)
        backup, = self.root.glob(".notify-recovery-*.token")
        self.assertEqual(backup.read_bytes(), before)
        with self.store.transaction() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT kind FROM outbox")], [kind])

    def test_notify_rollback_never_overwrites_a_reclaimed_name_after_ownership_check(self):
        service = self.notifications()
        path = self.root / "notify.json"
        before = path.read_bytes()
        newer = self.root / "other.token"
        newer.write_bytes(b'{"min_interval":17}')
        with self.reject_commit():
            with blocked(os, "link") as restoring:
                failed = self.pool.submit(service.update, {"enabled": False})
                self.assertTrue(restoring.wait(2))
                self.assertFalse(path.exists())
                newer.replace(path)
            with self.assertRaises(AdapterError) as error:
                failed.result(2)
        self.assertEqual(error.exception.code, "notify_recovery_required")
        self.assertEqual(json.loads(path.read_bytes()), {"min_interval": 17})
        backup, = self.root.glob(".notify-recovery-*.token")
        self.assertEqual(backup.read_bytes(), before)

    def test_notify_rollback_preserves_same_inode_rewrite_during_claim(self):
        service = self.notifications()
        path = self.root / "notify.json"
        before = path.read_bytes()

        def simulate_posix(directory, _name, stream):
            # Windows pins the file. Release it and map POSIX dir_fd operations to a real test slot.
            version = notify._file_version(os.fstat(stream.fileno()))
            stream.close()
            slot = self.root / "claimed"
            with patch.object(notify, "os") as fs:
                fs.rename.side_effect = lambda *a, **kw: path.rename(slot)
                fs.lstat.side_effect = lambda *a, **kw: slot.lstat()
                fs.link.side_effect = lambda *a, **kw: os.link(slot, path)
                fs.unlink.side_effect = lambda *a, **kw: slot.unlink()
                notify._delete_posix(directory.fd, version)

        emulate = patch.object(notify.Directory, "delete_open", simulate_posix) if os.name == "nt" else nullcontext()
        with self.reject_commit(), emulate:
            with blocked(notify, "_delete_posix") as claiming:
                failed = self.pool.submit(service.update, {"enabled": False})
                self.assertTrue(claiming.wait(2))
                info = path.stat()
                rewritten = b'{"min_interval":19}'.ljust(info.st_size)
                path.write_bytes(rewritten)
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
                changed = path.stat()
                self.assertTrue(os.path.samestat(info, changed))
                self.assertEqual(changed.st_size, info.st_size)
                self.assertNotEqual(changed.st_mtime_ns, info.st_mtime_ns)
            with self.assertRaises(AdapterError) as error:
                failed.result(2)
        self.assertEqual(error.exception.code, "notify_recovery_required")
        self.assertEqual(path.read_bytes(), rewritten)
        backup, = self.root.glob(".notify-recovery-*.token")
        self.assertEqual(backup.read_bytes(), before)

    def test_first_notify_rollback_never_deletes_a_replacement(self):
        service = notify.NotifyStore(self.root)
        self.addCleanup(service.close)
        service.bind_store(self.store)
        path = self.root / "notify.json"
        newer = self.root / "other.token"
        newer.write_bytes(b'{"min_interval":19}')
        with self.reject_commit():
            claim = blocked(notify.Directory, "delete_open") if os.name == "nt" else blocked(notify, "_delete_posix")
            with claim as deleting:
                failed = self.pool.submit(service.update, {"events": []})
                self.assertTrue(deleting.wait(2))
                if os.name == "nt":  # The checked handle pins the name through deletion.
                    with self.assertRaises(PermissionError):
                        newer.replace(path)
                else:  # The POSIX quarantine must detect and return the raced entry.
                    newer.replace(path)
            with self.assertRaises(AdapterError) as error:
                failed.result(2)
        if os.name == "nt":
            self.assertEqual(error.exception.code, "notify_unavailable")
            self.assertFalse(path.exists())
            self.assertTrue(newer.exists())
        else:
            self.assertEqual(error.exception.code, "notify_recovery_required")
            self.assertEqual(json.loads(path.read_bytes()), {"min_interval": 19})

    def test_mesh_event_skips_subscription_lock(self):
        service = self.notifications()
        with service._lock:
            self.pool.submit(service.dispatch_event, {"type": "mesh.updated"}).result(2)

    def test_retired_generation_waiting_for_sqlite_does_not_reach_outbox(self):
        service = self.notifications()
        service.update({"events": ["node.offline"]})
        self.assertTrue(service._state[1].flush())
        retired = Event()
        outbox = service._state[1].outbox
        with patch.object(outbox, "put", wraps=outbox.put) as put:
            with blocked(self.store, "transaction") as entered:
                pending = self.pool.submit(service.dispatch_event, {"type": "node.offline"}, retired=retired)
                self.assertTrue(entered.wait(2))
                retired.set()
            pending.result(2)
            put.assert_not_called()

    def rules(self):
        service = automations.Automations(SimpleNamespace(data=self.root, store=self.store, local_id="local"),
                                          clock=lambda: 100)
        service.manage("POST", ROOT, "", RULE | {"enabled": True})
        return service

    def test_slow_journal_write_checks_rule_and_shared_secret_file_versions(self):
        service = self.rules()
        for same in (True, False):
            with self.subTest(same=same), blocked(automations, "write_private") as entered:
                losing = self.pool.submit(service.manage, "POST", ITEM, "", {"secret": KEY + "-lost"})
                self.assertTrue(entered.wait(2))
                self.check_progress(service)
                if same:
                    service.manage("POST", ITEM, "", {"name": "new"})
                else:
                    service.manage("POST", ROOT, "", RULE | {"id": "other", "secret": KEY + "-other"})
            with self.assertRaises(AdapterError) as error:
                losing.result(2)
            self.assertEqual(error.exception.code, "automation_changed" if same else "secret_revision_conflict")
            self.assertEqual(list(service.path.parent.glob(".token-*")), [])
        self.assertEqual(json.loads(read_private(service.path, max_bytes=4096)), {AUTO: KEY, "other": KEY + "-other"})

    def test_webhook_cannot_use_stale_key_after_rotation(self):
        service = self.rules()
        with blocked(service, "_secrets", after=True) as entered:
            old = self.pool.submit(service._reserve, AUTO, custom(100), BODY, False)
            self.assertTrue(entered.wait(2))
            self.check_progress(service)
            service.manage("POST", ITEM, "", {"secret": KEY + "-rotated"})
        with self.assertRaises(AdapterError) as error:
            old.result(2)
        self.assertEqual(error.exception.status, 403)
        with self.store.transaction() as db:
            self.assertFalse(db.execute("SELECT * FROM automation_runs").fetchall())


class RemoteTests(TransportFixture):
    def test_remote_execution_receipt_prevents_approval_retry(self):
        client = self.client(adapters=["codex"])
        client.adapters = {"codex": {}}
        with patch("hyperade_hub_gateway.gateway.current", side_effect=FileNotFoundError):
            hub = Gateway(data_dir=self.root / "hub", local_node=UnavailableNode())
        self.stack.callback(hub.close)
        hub.remote["desk"] = client
        for flag in ("executed", "action_completed"):
            item = hub.record_decision(source="adapter", kind="approval", node_id="desk", adapter_id="codex",
                                       thread_id="t", request_id=flag)
            # Only the node's business response is injected; use the real signed HTTP path.
            conflict = reply({"error": "conflict", flag: True}, 409)
            with self.subTest(flag=flag), patch("hyperade_node_agent.server.dispatch", return_value=conflict) as send:
                status, _, raw = hub.resolve_decision(item["id"], "accept")
                result = json.loads(raw)
                self.assertEqual((status, result["error"], result["status"]),
                                 (503, "needs_reconcile", "needs_reconcile"))
                self.assertTrue(result["action_completed"])
                self.assertFalse(result["projection_confirmed"])
                again = json.loads(hub.resolve_decision(item["id"], "accept")[2])
                self.assertTrue(again["already_settled"])
                self.assertEqual(again["status"], "needs_reconcile")
                send.assert_called_once()

    def test_remote_policy_errors_preserve_only_the_code(self):
        from hyperade_protocol import POLICY_ERRORS

        client = self.client()
        for code, spec in POLICY_ERRORS.items():
            response = reply({"error": code, "detail": "private"}, spec["status"])
            with patch("hyperade_node_agent.server.dispatch", return_value=response):
                result = self.post(client, PREFIX + "/agents/codex/turns", {"prompt": "go"}, spec["status"])
                self.assertEqual(result, {"error": code})

    def test_remote_error_filters_non_boolean_execution_flags(self):
        client = self.client()
        target = PREFIX + "/agents/codex/threads/t/approve"
        for body, expected in (
            ({"error": "conflict", "executed": "yes", "action_completed": 1}, {"error": "conflict"}),
            ({"error": "private_code", "executed": False, "action_completed": True},
             {"error": "node_request_failed", "executed": False, "action_completed": True}),
        ):
            with patch("hyperade_node_agent.server.dispatch", return_value=reply(dict(body, detail="private"), 409)):
                self.assertEqual(self.post(client, target, {}, 409), expected)

    def test_handshake_failure_is_shared_then_retried(self):
        client = self.client()
        with ThreadPoolExecutor(2) as pool:
            with (patch.object(client, "_handshake", side_effect=ConnectionError("failed")) as attempt,
                  blocked(client, "_handshake") as entered):
                leader = pool.submit(client._session)
                self.assertTrue(entered.wait(2))
                with blocked(client._flight, "result") as joined:
                    follower = pool.submit(client._session)
                    self.assertTrue(joined.wait(2))
            self.assertIsInstance(leader.exception(2), ConnectionError)
            self.assertIs(follower.exception(2), leader.exception())
            attempt.assert_called_once()
        self.assertIs(client._session(), client.store.get(client.sid))
        self.assertEqual(len(self.paths()), 1)

    def test_cursor_reset_invalidates_a_concurrent_handshake(self):
        client = self.client()
        previous = client._session()
        with ThreadPoolExecutor(2) as pool:
            with blocked(client, "_handshake", after=True) as offered:
                with blocked(_Connection, "getresponse", after=True) as reading:
                    reset = pool.submit(next, client.events(100))
                    self.assertTrue(reading.wait(2))
                    stale = pool.submit(client._session, previous.session_id)
                    self.assertTrue(offered.wait(3))
                with self.assertRaises(CursorReset):
                    reset.result(2)
                current = client._session()
            with self.assertRaises(ConnectionError):
                stale.result(2)
        self.assertIs(client.store.get(client.sid), current)

    def test_concurrent_requests_use_distinct_signed_streams(self):
        client = self.client()
        gate, signed = Barrier(4), []

        def sign(*args, **kwargs):
            gate.wait(3)
            headers = sign_session_request(*args, **kwargs)
            signed.append(headers)
            return headers

        with ThreadPoolExecutor(4) as pool, patch("hyperade_hub_gateway.remote.sign_session_request", sign):
            requests = [pool.submit(client.request, "GET", PREFIX + "/status", {}, None) for _ in range(4)]
            self.assertEqual([req.result(5)[0] for req in requests], [200] * 4)
        self.assertEqual({headers[HEADER_SESSION_ID] for headers in signed}, {client.sid})
        self.assertEqual(len({headers[HEADER_NONCE] for headers in signed}), 4)
        if aead.is_available():
            streams = [int(value) for path, value in self.server.seen if path == PREFIX + "/status"]
            self.assertEqual(sorted(streams), [1, 2, 3, 4])

    def test_slow_exchange_shares_one_session_and_does_not_block_inspection(self):
        client = self.client()
        with ThreadPoolExecutor(6) as pool:
            with blocked(_Connection, "request") as entered:
                leader = pool.submit(client._session)
                self.assertTrue(entered.wait(2))
                self.assertTrue(client._session_lock.acquire(timeout=1))
                client._session_lock.release()
                followers = [pool.submit(client._session) for _ in range(3)]
                self.assertIsNone(pool.submit(client._session, metadata=True).result(2))
                pool.submit(client.close_idle).result(2)
            session = leader.result(3)
            for follower in followers:
                self.assertIs(follower.result(3), session)
        self.assertEqual(len(self.paths()), 1)

    def test_obsolete_handshake_cannot_evict_new_session_or_survive_close(self):
        for closing in (False, True):
            client = self.client()
            with self.subTest(closing=closing), ThreadPoolExecutor(3) as pool:
                with blocked(client, "_handshake", after=True) as entered:
                    old = pool.submit(client._session)
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(client.sid, "")
                    if closing:
                        pool.submit(client.close).result(2)
                    else:
                        client._set_connected(True)
                        new = pool.submit(client._session).result(3)
                with self.assertRaises(ConnectionError):
                    old.result(2)
                if closing:
                    self.assertEqual(client.sid, "")
                else:
                    self.assertIs(client.store.get(client.sid), new)
                    self.assertEqual(client.request("GET", PREFIX + "/status", {}, None)[0], 200)

    def test_close_wakes_joined_waiter_even_before_handshake_returns(self):
        client = self.client()
        joined = Event()
        with ThreadPoolExecutor(4) as pool:
            with blocked(client, "_handshake") as entered:
                leader = pool.submit(client.refresh_adapters)
                self.assertTrue(entered.wait(2))
                with self.assertRaises(ValueError):
                    pool.submit(client.refresh_adapters, metadata=True).result(2)
                flight = client._flight
                result = flight.result

                def wait():
                    joined.set()
                    return result()

                with patch.object(flight, "result", wait):
                    waiter = pool.submit(client._session)
                    self.assertTrue(joined.wait(2))
                    pool.submit(client.close).result(2)
                    with self.assertRaises(ConnectionError):
                        waiter.result(2)
            with self.assertRaises(ConnectionError):
                leader.result(2)
