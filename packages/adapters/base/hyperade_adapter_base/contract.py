"""Reusable unittest contract for an isolated, ready-to-use adapter fixture."""

from concurrent.futures import Future
from itertools import islice
from threading import Thread

from .protocol import CAPABILITY_KEYS, EVENT_TYPES, AdapterError, AgentAdapter, AgentEvent, TurnRequest


class AdapterContractMixin:
    contract_timeout_seconds = 20.0

    def make_adapter(self) -> AgentAdapter:
        raise NotImplementedError

    def cleanup_adapter(self, adapter: AgentAdapter) -> None:
        adapter.close()

    def _contract_adapter(self) -> AgentAdapter:
        adapter = self.make_adapter()
        self.addCleanup(self.cleanup_adapter, adapter)
        return adapter

    def _contract_error(self, statuses, call, *args):
        with self.assertRaises(AdapterError) as error:
            call(*args)
        self.assertIn(error.exception.status, statuses)

    def _contract_events(self, adapter, since_seq, count, select=None):
        result = Future()

        def read():
            try:
                events = adapter.stream_events(since_seq=since_seq)
                selected = events if select is None else filter(select, events)
                result.set_result(list(islice(selected, count)))
            except Exception as exc:
                result.set_exception(exc)

        Thread(target=read, daemon=True).start()
        events = result.result(timeout=self.contract_timeout_seconds)
        self.assertEqual(len(events), count, "Event stream ended early")
        return events

    def test_contract_metadata_and_capabilities(self):
        adapter = self._contract_adapter()
        for label in (adapter.id, adapter.display_name):
            self.assertIsInstance(label, str)
            self.assertTrue(label.strip())
        self.assertIsInstance(adapter.capabilities, dict)
        self.assertEqual(set(adapter.capabilities), set(CAPABILITY_KEYS))
        for value in adapter.capabilities.values():
            self.assertIs(type(value), bool)

    def test_contract_health_and_workspaces(self):
        adapter = self._contract_adapter()
        health = adapter.health()
        self.assertIsInstance(health, dict)
        self.assertIs(type(health["online"]), bool)
        self.assertEqual(health["adapter_id"], adapter.id)
        if adapter.capabilities["models"]:
            catalog = adapter.list_models()
            rows = {item["id"]: item for item in catalog["models"]}
            default = rows[catalog["default_model"]]
            self.assertEqual((catalog["efforts"], catalog["default_effort"]),
                             (default["efforts"], default["default_effort"]))
            for model in rows.values():
                self.assertTrue(model["label"])
                self.assertIn(model["default_effort"], model["efforts"] or [None])
        workspaces = adapter.list_workspaces()
        self.assertIsInstance(workspaces, list)
        for workspace in workspaces:
            self.assertIsInstance(workspace, dict)
            self.assertTrue({"id", "name"} <= workspace.keys())

    def test_contract_start_turn_and_idempotency(self):
        adapter = self._contract_adapter()
        req = TurnRequest(prompt="Contract turn", request_id="contract-first")
        receipt = adapter.start_turn(req)
        self.assertIsInstance(receipt, dict)
        self.assertIn("status", receipt)
        thread_id = receipt["thread_id"]

        def started(event):
            return event.type == "turn.started"

        first, = self._contract_events(adapter, 0, 1, started)
        self.assertEqual(first.thread_id, thread_id)
        self.assertEqual(receipt.copy(), adapter.start_turn(req))
        # A separate turn provides an observable boundary without sleeping.
        marker = adapter.start_turn(TurnRequest("Contract marker", request_id="contract-marker"))
        self.assertNotEqual(marker["thread_id"], thread_id)
        next_start, = self._contract_events(adapter, first.seq, 1, started)
        self.assertEqual(next_start.thread_id, marker["thread_id"], "Duplicate turn started")
        self._contract_error((400,), adapter.start_turn, TurnRequest(prompt=" \t\n"))

    def test_contract_threads_listing_and_detail(self):
        adapter = self._contract_adapter()
        thread_id = adapter.start_turn(TurnRequest(prompt="Contract thread"))["thread_id"]
        page = adapter.list_threads(limit=10)
        self.assertIsInstance(page, dict)
        self.assertTrue({"threads", "next_cursor", "has_more"} <= page.keys())
        self.assertIs(type(page["has_more"]), bool)
        self.assertIsInstance(page["threads"], list)
        self.assertIn(thread_id, [thread["id"] for thread in page["threads"]])
        detail = adapter.get_thread(thread_id)
        self.assertIsInstance(detail, dict)
        self.assertEqual(detail["id"], thread_id)
        self.assertIsInstance(detail["messages"], list)
        self._contract_error((404,), adapter.get_thread, "contract-missing-thread")

    def test_contract_stream_events_and_resume(self):
        adapter = self._contract_adapter()
        adapter.start_turn(TurnRequest(prompt="Contract event"))
        first, second = self._contract_events(adapter, 0, 2)
        self.assertIsInstance(first, AgentEvent)
        resumed, = self._contract_events(adapter, first.seq, 1)
        for previous, event in ((0, first), (first.seq, second), (first.seq, resumed)):
            self.assertIsInstance(event, AgentEvent)
            self.assertIs(type(event.seq), int)
            self.assertGreater(event.seq, previous)
            self.assertRegex(event.ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\Z")
            self.assertIsInstance(event.node_id, str)
            self.assertTrue(event.node_id)
            self.assertEqual(event.adapter_id, adapter.id)
            self.assertIn(event.type, EVENT_TYPES)
            self.assertIsInstance(event.payload, dict)

    def test_contract_steer_stop_and_approval_boundaries(self):
        adapter = self._contract_adapter()
        thread_id = adapter.start_turn(TurnRequest(prompt="Contract actions"))["thread_id"]
        self._contract_error((400,), adapter.steer_or_stop, thread_id, "invalid-action")
        if not adapter.capabilities["steer"]:
            self._contract_error((400, 501), adapter.steer_or_stop, thread_id, "steer", "Contract steering")
        expected = (404,) if adapter.capabilities["approvals"] else (400, 501)
        self._contract_error(expected, adapter.answer_approval, thread_id, "contract-missing-request", {"approved": True})
