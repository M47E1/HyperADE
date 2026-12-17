import json
import threading
import unittest
from concurrent.futures import Future
from queue import Queue
from time import sleep
from unittest.mock import patch

from hyperade_adapter_base import (
    CAPABILITY_KEYS, AdapterContractMixin, AdapterError, EventHub,
    IdempotencyLedger, TurnRequest, normalize_turn_request, strict_json_loads,
)
from hyperade_adapter_base.protocol import MAX_MESSAGE_BLOCK_BYTES, TurnContent, redact_text, tool_output


class ContentProjectionTests(unittest.TestCase):
    def test_redaction_keeps_punctuation_inside_credentials(self):
        credential = "fixture@part#other&tail"
        samples = {
            f"password={credential} next": "password=[REDACTED] next",
            f"secret={credential}; status=ok": "secret=[REDACTED]; status=ok",
            f"token={credential},}}]": "token=[REDACTED],}]",
            f"argv --api-key {credential}\nnext": "argv --api-key [REDACTED]\nnext",
            f"reply Bearer {credential} done": "reply Bearer [REDACTED] done",
            f"header Authorization: Basic {credential} done": "header Authorization: [REDACTED] done",
            f"https://user:{credential}@example.test/path": "https://[REDACTED]@example.test/path",
            f'password="{credential} rest': "password=[REDACTED]",
            f"secret='{credential} rest\\": "secret=[REDACTED]",
            f"token=x&credential={credential} later": "token=[REDACTED] later",
            f"standalone sk-123456789@{credential}": "standalone [REDACTED]",
        }
        for source, expected in samples.items():
            with self.subTest(expected=expected):
                self.assertEqual(redact_text(source), expected)
                self.assertEqual(redact_text(expected), expected)
        self.assertEqual(tool_output({"detail": f"password={credential}"}), {"output": '{"detail":"password=[REDACTED]"}'})

    def test_message_budget_preserves_text_and_fifty_tool_identities(self):
        content = TurnContent()
        sample = ("\U0001f600\"\\\n" * 9200) + " tail"
        for i in range(50):
            content.add(content.tool_snapshot(f"call-{i}", name="fixture", status="ok", output=sample))
        text = "Original assistant response"
        message = content.message(text, {})
        blocks = message["blocks"]
        self.assertEqual(message["text"], text)
        self.assertEqual([(b["kind"], b["call_id"], b["status"]) for b in blocks],
                         [("tool_call", f"call-{i}", "ok") for i in range(50)])
        self.assertLessEqual(len(json.dumps(blocks).encode("utf-8")), MAX_MESSAGE_BLOCK_BYTES)
        self.assertLess(len(json.dumps(message).encode("utf-8")), 3 << 20)
        self.assertTrue(any(block["output"] for block in blocks))
        self.assertTrue(any(block["output"] == "" for block in blocks))
        for block, original in zip(blocks, content.blocks):
            self.assertTrue(original["output"].startswith(block["output"]))
            if block["output"] != original["output"]:
                self.assertIs(block["truncated"], True)
        self.assertTrue(all(b["output"] for b in content.blocks))


class DummyAdapter:
    id = "dummy"
    display_name = "In-memory adapter"

    def __init__(self, *, enabled=False):
        self.capabilities = dict.fromkeys(CAPABILITY_KEYS, False)
        self.capabilities.update(workspaces=True, steer=enabled, approvals=enabled)
        self._events = EventHub("test-node", self.id)
        self._ledger = IdempotencyLedger()
        self._threads = {}
        self.start_count = 0

    def health(self):
        return {"online": True, "adapter_id": self.id}

    def list_workspaces(self):
        return [{"id": "default", "name": "Default"}]

    def list_threads(self, *, cursor=None, limit=40):
        offset = int(cursor) if cursor is not None else 0
        ids = list(self._threads)
        end = offset + limit
        return {
            "threads": [{"id": key} for key in ids[offset:end]],
            "next_cursor": str(end) if end < len(ids) else None,
            "has_more": end < len(ids),
        }

    def get_thread(self, thread_id):
        if thread_id not in self._threads:
            raise AdapterError(404, "missing_thread", "Unknown thread")
        return {"id": thread_id, "messages": list(self._threads[thread_id])}

    def start_turn(self, req):
        req = normalize_turn_request(req)

        def create():
            if req.thread_id is not None:
                self.get_thread(req.thread_id)
            self.start_count += 1
            thread_id = req.thread_id or f"thread-{self.start_count}"
            self._threads.setdefault(thread_id, []).append({"role": "user", "text": req.prompt})
            self._events.publish("turn.started", {}, thread_id=thread_id)
            self._events.publish("turn.completed", {}, thread_id=thread_id)
            return {"thread_id": thread_id, "status": "completed"}

        receipt = create() if req.request_id is None else self._ledger.get_or_create(
            req.request_id, create
        )
        return receipt.copy()

    def steer_or_stop(self, thread_id, action, text=""):
        if action not in ("steer", "stop"):
            raise AdapterError(400, "invalid_action", "Unknown action")
        self.get_thread(thread_id)
        if action == "steer" and not self.capabilities["steer"]:
            raise AdapterError(501, "unsupported", "Steering unavailable")
        return {"ok": True}

    def answer_approval(self, thread_id, request_id, decision):
        self.get_thread(thread_id)
        if not self.capabilities["approvals"]:
            raise AdapterError(501, "unsupported", "Approvals unavailable")
        raise AdapterError(404, "missing_approval", "Unknown approval request")

    def stream_events(self, *, since_seq=0):
        return self._events.stream(since_seq)

    def close(self):
        self._events.close()


class DummyContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self):
        return DummyAdapter()

    def test_duplicate_does_not_append_messages_or_publish(self):
        adapter = self.make_adapter()
        self.addCleanup(adapter.close)
        req = TurnRequest("Hello", request_id="same")
        receipt = adapter.start_turn(req)
        self.assertEqual(adapter.start_turn(req), receipt)
        self.assertEqual(adapter.start_count, 1)
        self.assertEqual(len(adapter.get_thread(receipt["thread_id"])["messages"]), 1)
        self.assertEqual(adapter._events.latest_seq(), 2)


class EnabledDummyContractTests(AdapterContractMixin, unittest.TestCase):
    def make_adapter(self):
        return DummyAdapter(enabled=True)


def _background(call):
    result = Future()

    def run():
        try:
            result.set_result(call())
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result


class EventHubTests(unittest.TestCase):
    def make_hub(self, **options):
        hub = EventHub("test-node", "dummy", **options)
        self.addCleanup(hub.close)
        return hub

    def watch_waits(self, hub):
        ready = Queue()
        original_wait = hub._condition.wait

        def wait(seconds):
            ready.put(None)
            return original_wait(seconds)

        probe = patch.object(hub._condition, "wait", side_effect=wait)
        probe.start()
        self.addCleanup(probe.stop)
        return ready

    def test_ring_replays_only_retained_events_strictly_after_cursor(self):
        hub = self.make_hub(capacity=2)
        self.assertEqual(hub.latest_seq(), 0)
        self.assertEqual(
            [hub.publish("turn.delta", {}, thread_id="thread").seq for _ in range(4)],
            [1, 2, 3, 4],
        )
        for cursor, expected in ((0, [3, 4]), (2, [3, 4]), (3, [4])):
            with self.subTest(cursor=cursor):
                stream = hub.stream(cursor, heartbeat_seconds=0.01)
                self.addCleanup(stream.close)
                self.assertEqual([next(stream).seq for _ in expected], expected)

    def test_replay_batches_across_wrap_and_heartbeat_gap(self):
        hub = self.make_hub(capacity=180)
        for _ in range(100):
            hub.publish("turn.delta", {})
        heartbeat = next(hub.stream(100, heartbeat_seconds=0.001))
        self.assertEqual(heartbeat.seq, 101)
        for _ in range(130):
            hub.publish("turn.delta", {})
        stream = hub.stream(40, heartbeat_seconds=0.001)
        self.addCleanup(stream.close)
        expected = [*range(51, 101), *range(102, 232)]
        self.assertEqual([next(stream).seq for _ in expected], expected)
        self.assertEqual(next(stream).type, "heartbeat")

    def test_subscribers_receive_live_event_and_close_wakes_both(self):
        hub = self.make_hub(heartbeat_seconds=60)
        ready = self.watch_waits(hub)
        streams = [hub.stream(), hub.stream()]
        readers = [_background(lambda stream=stream: next(stream)) for stream in streams]
        for _ in readers:
            ready.get(timeout=2)
        published = hub.publish("turn.started", {}, thread_id="thread")
        self.assertEqual([reader.result(timeout=2) for reader in readers], [published] * 2)
        readers = [_background(lambda stream=stream: next(stream, None)) for stream in streams]
        for _ in readers:
            ready.get(timeout=2)
        hub.close()
        self.assertEqual([reader.result(timeout=2) for reader in readers], [None, None])
        hub.close()
        with self.assertRaises(RuntimeError):
            hub.publish("turn.started", {})

    def test_stop_event_cancels_idle_and_buffered_streams(self):
        hub = self.make_hub(heartbeat_seconds=60)
        ready = self.watch_waits(hub)
        stop = threading.Event()
        reader = _background(lambda: next(hub.stream(stop_event=stop), None))
        ready.get(timeout=2)
        stop.set()
        self.assertIsNone(reader.result(timeout=2))
        hub.publish("thread.updated", {})
        self.assertEqual(list(hub.stream(stop_event=stop)), [])
        hub.close()
        self.assertEqual(list(hub.stream()), [])

    def test_heartbeats_increase_sequence_without_evicting_published_events(self):
        hub = self.make_hub(capacity=1, heartbeat_seconds=60)
        published = hub.publish("thread.updated", {}, thread_id="thread")
        with_heartbeat = hub.stream(published.seq, heartbeat_seconds=0.01)
        self.addCleanup(with_heartbeat.close)
        first, second = next(with_heartbeat), next(with_heartbeat)
        self.assertEqual((first.type, second.type), ("heartbeat", "heartbeat"))
        self.assertEqual((first.seq, second.seq, hub.latest_seq()), (2, 3, 3))
        self.assertNotIn("thread_id", first.to_dict())
        self.assertTrue(first.ts.endswith("Z"))
        self.assertEqual(next(hub.stream()), published)
        self.assertEqual(hub.publish("turn.completed", {}).seq, 4)
        self.assertEqual(next(with_heartbeat).type, "turn.completed")

    def test_future_cursor_does_not_jump_sequence(self):
        hub = self.make_hub()
        reader = _background(lambda: next(hub.stream(2, heartbeat_seconds=0.01)))
        for seq in (1, 2, 3):
            self.assertEqual(hub.publish("turn.delta", {}).seq, seq)
        self.assertEqual(reader.result(timeout=2).seq, 3)

    def test_concurrent_publish_and_payload_isolation(self):
        hub = self.make_hub()
        barrier = threading.Barrier(4)

        def publish_many():
            barrier.wait(timeout=2)
            return [hub.publish("turn.delta", {}).seq for _ in range(20)]

        writers = [_background(publish_many) for _ in range(4)]
        sequences = [seq for writer in writers for seq in writer.result(timeout=2)]
        self.assertEqual(sorted(sequences), list(range(1, 81)))

        payload = {"data": ["original"]}
        published = hub.publish("turn.delta", payload, thread_id="t1")
        payload["data"].clear()
        published.payload["data"].append("changed")
        received = next(hub.stream(80))
        self.assertEqual(received.payload, {"data": ["original"]})
        wire = received.to_dict()
        self.assertEqual(wire["thread_id"], "t1")
        wire["payload"]["data"].clear()
        self.assertEqual(received.payload, {"data": ["original"]})
        received.payload["data"].clear()
        self.assertEqual(next(hub.stream(80)).payload, {"data": ["original"]})
        with self.assertRaises(ValueError):
            hub.publish("unknown", {})
        self.assertEqual(hub.latest_seq(), 81)


class LedgerTests(unittest.TestCase):
    def test_ttl_is_not_extended_by_lru_access_and_expired_entries_go_first(self):
        now = [0.0]
        ledger = IdempotencyLedger(max_entries=2, ttl_seconds=10, clock=lambda: now[0])
        ledger.put("old", 1)
        now[0] = 5
        ledger.put("live", 2)
        self.assertEqual(ledger.get("old"), 1)
        now[0] = 10
        ledger.put("fresh", 3)
        self.assertIsNone(ledger.get("old"))
        self.assertEqual(ledger.get("live"), 2)
        ledger.put("newest", 4)
        self.assertIsNone(ledger.get("fresh"))
        self.assertEqual(ledger.get("newest"), 4)

    def test_none_is_cached_and_failed_factories_can_retry(self):
        ledger = IdempotencyLedger()

        def fail():
            raise LookupError("try again")

        with self.assertRaises(LookupError):
            ledger.get_or_create("request", fail)
        self.assertIsNone(ledger.get_or_create("request", lambda: None))
        self.assertIsNone(ledger.get_or_create("request", fail))

    def test_get_or_create_runs_one_factory_for_concurrent_requests(self):
        barrier = threading.Barrier(8)
        ledger = IdempotencyLedger()
        calls = []

        def factory():
            receipt = object()
            calls.append(receipt)
            sleep(0.02)  # Allow other callers to contend while creation is in flight.
            return receipt

        def contend():
            barrier.wait(timeout=2)
            return ledger.get_or_create("request", factory)

        workers = [_background(contend) for _ in range(8)]
        returned = [worker.result(timeout=2) for worker in workers]
        self.assertEqual(len(calls), 1)
        self.assertEqual(returned, calls * 8)


class JsonAndRequestTests(unittest.TestCase):
    def test_unicode_scalar_values_in_nested_strings_and_keys(self):
        emoji = "\U0001f680"
        value = {"items": [{emoji: emoji}]}
        literal = '{"items":[{"%s":"%s"}]}' % (emoji, emoji)
        for raw in (literal, br'{"items":[{"\ud83d\ude80":"\ud83d\ude80"}]}'):
            self.assertEqual(strict_json_loads(raw), value)
        for raw in (br'{"items":[{"\ud800":"bad key"}]}', r'{"items":[["\udfff"]]}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                strict_json_loads(raw)

    def test_json_in_utf8_byte_budget(self):
        raw = '"é"'
        for value in (raw, raw.encode("utf-8")):
            self.assertEqual(strict_json_loads(value, max_bytes=4), "é")
            with self.assertRaises(ValueError):
                strict_json_loads(value, max_bytes=3)
        self.assertEqual(strict_json_loads(b'{"a":[1,-2.5,true,null]}'), {"a": [1, -2.5, True, None]})

    def test_json_rejects_ambiguous_or_invalid_input(self):
        for raw in (
            '{"a":1,"a":2}', '{"top":[{"a":0,"\\u0061":1}]}', "[NaN]",
            "Infinity", "-Infinity", "1e400", "[1,]", b'"\xff"', '"a" "b"',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                strict_json_loads(raw)
        with self.assertRaisesRegex(ValueError, "byte limit"):
            strict_json_loads(b" " * (4 << 20) + b"null")

    def test_turn_request_normalizes_lists_and_tuples_without_trimming_prompt(self):
        asset = {"meta": ["example"]}
        for req in (
            {"prompt": "  line\n", "attachments": [asset]},
            TurnRequest("  line\n", attachments=(asset,)),
        ):
            normalized = normalize_turn_request(req)
            self.assertEqual(normalized, TurnRequest("  line\n", attachments=(asset,)))
            self.assertIsInstance(normalized.attachments, tuple)
            self.assertIsNot(normalized.attachments[0]["meta"], asset["meta"])

    def test_bad_turn_request_is_an_adapter_error(self):
        for req in (
            {"prompt": ""}, {"prompt": 1}, {"prompt": "ok", "model": 3},
            {"prompt": "ok", "attachments": ["bad"]}, {"prompt": "ok", "extra": None},
        ):
            with self.subTest(req=req), self.assertRaises(AdapterError) as error:
                normalize_turn_request(req)
            self.assertEqual(error.exception.status, 400)
            self.assertEqual(str(error.exception), error.exception.message)
