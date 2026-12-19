"""Lock boundary tests. Pause one operation, never infer progress from a sleep."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway import automations, ephemeral, notify
from hyperade_hub_gateway.approvals import ExternalApprovalStore
from hyperade_hub_gateway.remote import PREFIX, _Connection
from hyperade_loopback_auth.fs import read_private
from hyperade_mesh_auth import HEADER_SESSION_ID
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
        with self.assertRaises(AdapterError):
            poll.result(2)
        self.assertIsNone(self.node.inflight)
        manager._start()
        with blocked(manager.thread, "join") as joining:
            closing = self.pool.submit(manager.close)
            self.assertTrue(joining.wait(2))
            self.pool.submit(manager.snapshot).result(2)
        closing.result(2)
        self.assertFalse(manager.thread.is_alive())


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
        service = self.notifications()
        with blocked(os, "fsync") as entered:
            losing = self.pool.submit(service.update, {"enabled": False})
            self.assertTrue(entered.wait(2))
            self.check_progress(service)
            winning = self.pool.submit(service.update, {"min_interval": 8}).result(2)
            kind = self.queue(service)
        with self.assertRaises(AdapterError) as error:
            losing.result(2)
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(service.public_config(), winning)
        saved = json.loads((self.root / "notify.json").read_bytes())
        self.assertEqual((saved["enabled"], saved["min_interval"]), (True, 8))
        self.check_queue(kind)

    def test_failed_notify_commit_restores_file_worker_and_pending_delivery(self):
        service = self.notifications()
        kind = self.queue(service)
        path = self.root / "notify.json"
        before, state = path.read_bytes(), service._state

        def deny(action, arg, *_):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with self.store.transaction() as db:
            db.set_authorizer(deny)
        try:
            with self.assertRaises(AdapterError) as error:
                service.update({"enabled": False})
            self.assertEqual(error.exception.status, 503)
        finally:
            with self.store.transaction() as db:
                db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        self.assertIs(service._state, state)
        self.assertEqual(path.read_bytes(), before)
        self.check_queue(kind)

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
