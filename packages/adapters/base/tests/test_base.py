import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import threading
import unittest
from concurrent.futures import Future
from queue import Queue
from time import sleep
from types import SimpleNamespace
from unittest.mock import patch

from hyperade_adapter_base import (
    CAPABILITY_KEYS, AdapterContractMixin, AdapterError, EventHub,
    EXECUTION_POLICIES, POLICY_ENFORCEMENTS, WORKTREE_ENV_KEYS,
    IdempotencyLedger, TurnRequest, normalize_turn_request, strict_json_loads,
)
from hyperade_adapter_base.blocks import TurnBlocks, redact
from hyperade_adapter_base.process import launch_turn
from hyperade_adapter_base import workspaces


class WorkspaceCatalogTests(unittest.TestCase):
    def setUp(self):
        # Model both kinds of POSIX volume even on a Windows runner.
        self.ids = ids = {"/": (1, 1), "/Repo": (1, 2), "/repo": (1, 2), "/Repo/sub": (1, 3)}

        class Directory(PurePosixPath):
            def lstat(self):
                if str(self) not in ids:
                    raise FileNotFoundError
                dev, ino = ids[str(self)]
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_dev=dev, st_ino=ino)

        paths = patch.object(workspaces, "Path", Directory)
        paths.start()
        self.addCleanup(paths.stop)
        self.catalog = workspaces.WorkspaceCatalog()

    def test_alias_keeps_first_id_and_unregister_removes_descendants(self):
        first = self.catalog.register("/Repo", lambda p: True)
        self.assertEqual(self.catalog.register("/repo", lambda p: True), first)
        self.assertEqual(self.catalog.list(), [first])
        self.catalog.register("/Repo/sub", lambda p: True)
        self.catalog.unregister("/repo")
        self.assertEqual(self.catalog.list(), [])

    def test_register_rechecks_replaced_and_initially_unknown_identity(self):
        for initial in ((1, 2), (1, 0)):
            with self.subTest(initial=initial):
                catalog = workspaces.WorkspaceCatalog()
                self.ids["/Repo"] = initial
                first = catalog.register("/Repo", lambda p: True)
                self.ids["/Repo"] = self.ids["/repo"] = (1, 4)
                self.assertEqual(catalog.register("/repo", lambda p: True), first)
                self.assertEqual(catalog.list(), [first])

    def test_deleted_alias_removes_registered_and_nested_paths_before_reuse(self):
        self.catalog.register("/Repo", lambda p: True)
        self.catalog.register("/repo", lambda p: True)
        self.catalog.register("/Repo/sub", lambda p: True)
        self.ids["/REPO"] = (1, 7)  # Distinct, then also removed.
        other = self.catalog.register("/REPO", lambda p: True)
        before = self.ids.copy()
        self.ids.clear()
        self.catalog.unregister("/repo")
        self.ids.update(before)
        self.assertEqual(self.catalog.list(), [other])

    def test_deleted_parent_alias_observed_only_through_children(self):
        self.ids["/repo/other"] = (1, 5)
        self.catalog.register("/Repo/sub", lambda p: True)
        self.catalog.register("/repo/other", lambda p: True)
        del self.ids["/Repo"], self.ids["/repo"]
        self.catalog.unregister("/repo")
        self.assertEqual(self.catalog.list(), [])

    def test_unicode_alias_cleanup_requires_the_same_known_identity(self):
        for root, alias in (("/Café", "/cafe\u0301"), ("/ガ", "/カ\u3099")):
            for left, right in ((2, 2), (2, 3), (0, 0)):
                with self.subTest(root=root, left=left, right=right):
                    child = root + "/sub"
                    self.ids.update({root: (1, left), alias: (1, right), child: (1, 4)})
                    catalog = workspaces.WorkspaceCatalog()
                    first = catalog.register(root, lambda p: True)
                    second = catalog.register(alias, lambda p: True)
                    nested = catalog.register(child, lambda p: True)
                    same = left == right != 0
                    self.assertEqual(catalog.list(), [first, nested] if same else [first, second, nested])
                    del self.ids[root], self.ids[alias], self.ids[child]
                    catalog.unregister(alias)
                    self.assertEqual(catalog.list(), [] if same else [first, nested])

    def test_deleted_alias_never_removes_a_live_replacement_or_an_unknown_inode(self):
        for initial in ((1, 0), (1, 2)):
            with self.subTest(initial=initial):
                self.ids["/Repo"] = self.ids["/repo"] = initial
                catalog = workspaces.WorkspaceCatalog()
                first = catalog.register("/Repo", lambda p: True)
                catalog.register("/repo", lambda p: True)
                del self.ids["/repo"]
                if initial[1]:
                    self.ids["/Repo"] = (1, 9)
                else:
                    del self.ids["/Repo"]
                catalog.unregister("/repo")
                self.assertEqual(catalog.list(), [first])

    def test_windows_path_equality_does_not_override_distinct_file_ids(self):
        class Directory(PureWindowsPath):
            def lstat(self):
                inode = {"Repo": 2, "repo": 3}.get(self.name, 1)
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_dev=1, st_ino=inode)

        with patch.object(workspaces, "Path", Directory):
            first = self.catalog.register("C:/Repo", lambda p: True)
            second = self.catalog.register("C:/repo", lambda p: True)
            self.assertEqual(self.catalog.list(), [first, second])
            self.catalog.unregister("C:/repo")
            self.assertEqual(self.catalog.list(), [first])

    def test_distinct_inodes_devices_and_unknown_ids_stay_distinct(self):
        for left, right in (((1, 2), (1, 3)), ((1, 2), (2, 2)), ((1, 0), (1, 0))):
            with self.subTest(left=left, right=right):
                self.ids.update({"/Repo": left, "/repo": right})
                catalog = workspaces.WorkspaceCatalog()
                first = catalog.register("/Repo", lambda p: True)
                second = catalog.register("/repo", lambda p: True)
                self.assertNotEqual(first, second)
                self.assertEqual(catalog.list(), [first, second])
                catalog.unregister("/repo")
                self.assertEqual(catalog.list(), [first])

    def test_list_rechecks_identity_and_verifier_after_registration(self):
        self.ids["/repo"] = (1, 0)
        first = self.catalog.register("/Repo", lambda p: True)
        self.catalog.register("/repo", lambda p: True)
        self.catalog.register("/Repo/sub", lambda p: False)
        self.ids["/repo"] = (1, 2)
        self.assertEqual(self.catalog.list(), [first])
        self.ids["/repo"] = (1, 4)
        self.assertEqual(len(self.catalog.list()), 2)


class BlockTests(unittest.TestCase):
    def test_credentials_and_independent_tool_updates(self):
        text = ('KEY=value\nAuthorization: Bearer hidden-1\n{"api_key": "hidden-2"}\n'
                'AUTHORIZATION: ApiKey hidden-7\r\nAuthorization: Token hidden-8\n'
                'Authorization: Digest username="hidden", nonce="hidden", response="hidden"\n'
                'secret="hidden 3" password=hidden-4 --token hidden-5 AWS_SECRET_ACCESS_KEY=hidden-6\n'
                'Cookie: session=hidden; another=hidden\n'
                'sk-hidden-token-123 ghp_hiddenToken https://user:hidden@example.test https://:hidden@example.test')
        safe = redact(text)
        self.assertNotIn("hidden", safe)
        self.assertIn("KEY=value", safe)
        blocks = TurnBlocks()
        blocks.tool("first", "run", summary=text)
        blocks.tool("second", "read")
        blocks.tool("second", status="ok", output=text)
        blocks.tool("first", status="error", output="界" * 30000)
        first, second = blocks.message("")["blocks"]
        self.assertEqual(first["status"], "error")
        self.assertEqual(first["summary"], safe)
        self.assertEqual(first["output"], "界" * (65536 // 3))
        self.assertTrue(first["truncated"])
        self.assertEqual(second, {"kind": "tool_call", "call_id": "second", "name": "read",
                                  "status": "ok", "output": safe})

    def test_single_character_chunks_share_one_json_wrapper(self):
        stream = TurnBlocks()
        text = '雪"\\\n' * 8000
        for char in text:
            stream.text(char, "thinking")
        stream.text("ok")
        self.assertEqual(stream.items, [{"kind": "thinking", "text": text}, {"kind": "text", "text": "ok"}])
        stream.text("x" * (256 << 10))
        self.assertEqual(len(json.dumps(stream.items, ensure_ascii=False).encode()), 256 << 10)

    def test_utf8_and_json_escape_budget_is_per_message(self):
        blocks = TurnBlocks()
        blocks.text("![report](")
        blocks.text("file)")
        blocks.text('雪"\\\n' * 70000, "thinking")
        message = blocks.message("![report](file)")
        self.assertEqual(message["blocks"][0]["text"], message["text"])
        self.assertLessEqual(len(json.dumps(message["blocks"], ensure_ascii=False).encode()), 256 << 10)
        self.assertGreater(len(message["blocks"][1]["text"]), 10000)
        self.assertEqual(TurnBlocks().message("plain"), {"role": "assistant", "text": "plain"})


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

    def test_stopped_turn_is_published_and_replayed(self):
        hub = self.make_hub()
        stopped = hub.publish("turn.stopped", {"turn_id": "t"}, thread_id="thread")
        self.assertEqual(next(hub.stream()), stopped)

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
    def test_execution_policy_contract(self):
        fixtures = Path(__file__).resolve().parents[3] / "protocol" / "fixtures"
        spec = json.loads((fixtures / "execution_policy.json").read_bytes())
        runtime = json.loads((fixtures / "worktree_runtime.json").read_bytes())
        self.assertEqual(tuple(spec["policies"]), EXECUTION_POLICIES)
        self.assertEqual(tuple(spec["enforcement_levels"]), POLICY_ENFORCEMENTS)
        self.assertEqual(tuple(runtime["env_vars"]), WORKTREE_ENV_KEYS)
        self.assertEqual(normalize_turn_request({"prompt": "go"}).execution_policy, "default")
        for policy in EXECUTION_POLICIES:
            req = normalize_turn_request(dict(prompt="go", execution_policy=policy))
            self.assertEqual(req.execution_policy, policy)
        for value in (None, "", "plan", False, []):
            with self.assertRaises(AdapterError) as error:
                normalize_turn_request(dict(prompt="go", execution_policy=value))
            self.assertEqual((error.exception.status, error.exception.code, str(error.exception)),
                             (400, "unsupported_policy", "Unsupported execution policy"))

    def test_local_worktree_environment(self):
        key = WORKTREE_ENV_KEYS[0]
        env = ((key, "task"),)
        req = normalize_turn_request({"prompt": "go"}, worktree_env=env)
        self.assertEqual(normalize_turn_request(req).worktree_env, env)
        self.assertNotIn("worktree_env", repr(req))
        for value in (None, (), env):
            with self.assertRaises(AdapterError):
                normalize_turn_request(dict(prompt="go", worktree_env=value))
        for invalid in (env + env, (("PATH", "x"),), ((key,),), ((key, ""),), ((key, "a\n"),), ((key, 1),)):
            with self.assertRaises(AdapterError):
                TurnRequest("go", worktree_env=invalid)
        with self.assertRaises(AdapterError):
            normalize_turn_request(req, worktree_env=env)

    @patch("hyperade_adapter_base.process.start_process_group")
    def test_launch_extra_env_is_per_child(self, start):
        key = WORKTREE_ENV_KEYS[2]
        room = SimpleNamespace(env={"ROOM": "1"}, configure=lambda _: [])
        with patch.object(os, "environ", {key: "old", "BASE": "1"}):
            launch_turn(None, ["cli"], ".", extra_env=((key, "19010"),))
            self.assertEqual(start.call_args.kwargs["env"], {"BASE": "1", key: "19010"})
            launch_turn(None, ["cli"], ".", room, {key: "19020"})
            self.assertEqual(start.call_args.kwargs["env"], {"ROOM": "1", key: "19020"})
            self.assertEqual(room.env, {"ROOM": "1"})
            self.assertEqual(os.environ[key], "old")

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
