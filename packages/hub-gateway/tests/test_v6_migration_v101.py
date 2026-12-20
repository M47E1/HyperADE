"""Synthetic private files only; no live notifications or extension services."""

from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway import extensions, notify
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, encode_json


CHANNEL = {"type": "webhook", "url": "https://example.test"}
STORED = {"id": "ch-0123456789ab", "label": "Original", "config": CHANNEL}


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "hub"
        with private_directory(self.root, create=True):
            pass
        self.source = self.root / "channels.json"
        self.dest = self.root / "notify.json"

    def test_legacy_notify_round_trip_preserves_order_ids_and_exact_source(self):
        raw = encode_json(dict(enabled=True, events=["turn.completed"], min_interval=4,
                               channels=[STORED, dict(CHANNEL, label="新"), {"config": CHANNEL}]))
        raw = raw.ljust(64 << 10)
        write_private(self.source, raw)
        transport = Mock()
        with closing(notify.NotifyStore(self.root, transport=transport)) as service:
            saved = json.loads(read_private(self.dest, max_bytes=notify.NOTIFY_LIMIT))
            self.assertEqual(saved["channels"][0], STORED)
            self.assertEqual([c["label"] for c in saved["channels"]], ["Original", "新", ""])
            self.assertEqual([c["config"] for c in saved["channels"]], [CHANNEL] * 3)
            self.assertEqual(len({c["id"] for c in saved["channels"]}), 3)
            self.assertEqual((saved["enabled"], saved["events"], saved["min_interval"]), (True, ["turn.completed"], 4))
            self.assertEqual(service._revision, notify._revision(self.dest))
            service.update({"enabled": False})
        self.assertEqual(self.source.read_bytes(), raw)
        with (patch.object(notify, "_migrate_channels") as migrate,
              closing(notify.NotifyStore(self.root, transport=transport)) as reopened):
            migrate.assert_not_called()
            self.assertFalse(reopened.public_config()["enabled"])
            self.assertEqual(reopened._state[0]["channels"], saved["channels"])
        transport.assert_not_called()
        self.assertFalse(list(self.root.glob(".notify-*")))

    def test_bare_channel_list_never_enables_delivery_implicitly(self):
        write_private(self.source, encode_json([CHANNEL]))
        with closing(notify.NotifyStore(self.root, transport=Mock())) as service:
            self.assertIsNone(service._state[1])
            self.assertFalse(service.public_config()["enabled"])
            self.assertRegex(service.public_config()["channels"][0]["id"], r"^ch-[a-f0-9]{12}$")

    def test_invalid_or_oversize_legacy_notify_is_isolated_without_rewrite(self):
        for raw in (b'{"private-detail":', b'{}', b'{"channels":[null]}', b'{"channels":[],"enabled":1}',
                    encode_json([dict(STORED, id="bad")]), encode_json([STORED, STORED]),
                    encode_json([CHANNEL] * 17), encode_json([dict(CHANNEL, foreign=True)]),
                    encode_json([CHANNEL]).ljust((64 << 10) + 1)):
            with self.subTest(size=len(raw)), self.assertLogs(notify.__name__, "WARNING") as logs:
                write_private(self.source, raw)
                with closing(notify.NotifyStore(self.root, transport=Mock())) as service:
                    self.assertEqual(service.public_config()["channels"], [])
                self.assertNotIn("private-detail", str(logs.output))
                self.assertEqual(self.source.read_bytes(), raw)
                self.assertFalse(self.dest.exists())
                self.assertFalse(list(self.root.glob(".notify-*")))

    def test_notify_checks_migrated_bytes_and_never_replaces_a_concurrent_winner(self):
        write_private(self.source, encode_json([CHANNEL]))
        with (patch.object(notify, "encode_json", return_value=b"x" * (notify.NOTIFY_LIMIT + 1)),
              self.assertLogs(notify.__name__, "WARNING"), closing(notify.NotifyStore(self.root))):
            self.assertFalse(self.dest.exists())
        link = notify._link_new
        winner = b'{"min_interval":17}'

        def race(directory, name):
            write_private(self.dest, winner)
            link(directory, name)

        with patch.object(notify, "_link_new", race), closing(notify.NotifyStore(self.root)) as service:
            self.assertEqual(service.public_config()["min_interval"], 17)
            self.assertEqual(self.dest.read_bytes(), winner)
        self.assertFalse(list(self.root.glob(".notify-*")))

    def test_notify_migration_rechecks_source_and_rejects_aliases(self):
        raw = encode_json([CHANNEL])
        write_private(self.source, raw)

        def rotate(path, **kwargs):
            write_private(path, b"[]")
            return raw

        with patch.object(notify, "read_private", rotate), self.assertLogs(notify.__name__, "WARNING"):
            notify._migrate_channels(self.root)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.source.read_bytes(), b"[]")
        self.assertFalse(list(self.root.glob(".notify-*")))
        (self.root / "alias").hardlink_to(self.source)
        with self.assertLogs(notify.__name__, "WARNING"):
            notify._migrate_channels(self.root)
        self.assertFalse(self.dest.exists())

    def test_tracker_migration_is_bounded_and_preserves_existing_destination(self):
        private = self.root / "private"
        source, dest = self.root / "tracker.json", private / "tracker.json"
        migrate = extensions._migrate_legacy_private
        raw = encode_json({"project": "示例"}).ljust(16 << 10)
        with private_directory(private, create=True):
            for invalid in (raw + b" ", b"[]", b"{", b'{"x":NaN}'):
                write_private(source, invalid)
                with self.assertRaises(RuntimeError):
                    migrate(self.root, private, source.name)
                self.assertEqual(source.read_bytes(), invalid)
                self.assertFalse(dest.exists())
            write_private(source, raw)
            migrate(self.root, private, source.name)
            self.assertEqual(read_private(dest, max_bytes=extensions._TRACKER_LIMIT), raw)
            write_private(source, b"{}")
            migrate(self.root, private, source.name)
            self.assertEqual(dest.read_bytes(), raw)

    def test_config_and_secret_pair_preflight_exact_and_expanded_size_before_either_write(self):
        manifest = {"id": "sample", "config_schema": [{"key": "live", "type": "boolean"}]}
        store = extensions.ExtensionStateStore(self.root)
        normal, secret = store._config_paths("sample")
        value = {"padding": "x" * (DEFAULT_MAX_JSON_BYTES - len(encode_json({"padding": ""})))}
        exact = extensions._private_bytes(value)
        self.assertEqual(len(exact), DEFAULT_MAX_JSON_BYTES)
        for path in (normal, secret):
            with self.subTest(name=path.name):
                write_private(normal, b"{}")
                write_private(secret, b"{}")
                write_private(path, exact)
                self.assertEqual(extensions._read_private_object(path), value)
                before = normal.read_bytes(), secret.read_bytes()
                with self.assertRaises(ValueError):
                    store.save_config("sample", manifest, {"live": True})
                self.assertEqual((normal.read_bytes(), secret.read_bytes()), before)
                write_private(path, exact + b" ")
                with self.assertRaises(ValueError):
                    store.get_config("sample", manifest)
                self.assertEqual(path.read_bytes(), exact + b" ")

    def test_context_private_storage_caps_both_directions(self):
        policy = SimpleNamespace(store=extensions.ExtensionStateStore(self.root),
                                 lookup=lambda name: (self.root, {"id": name}))
        ctx = extensions.HubExtensionContext("sample", self.root, self.root, Mock(), policy)
        data = b"x" * DEFAULT_MAX_JSON_BYTES
        ctx.write_private("sample.json", data)
        with self.assertRaises(ValueError):
            ctx.write_private("sample.json", data + b"x")
        for limit in (len(data) - 1, -1, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                ctx.read_private("sample.json", max_bytes=limit)
        self.assertEqual(ctx.read_private("sample.json"), data)
        self.assertEqual(ctx.read_private("sample.json", max_bytes=len(data) + 1), data)
        _, path = ctx._private_file("sample.json", create=False)
        write_private(path, data + b"x")
        with self.assertRaises(ValueError):
            ctx.read_private("sample.json", max_bytes=len(data) + 1)


class StatusWindowTests(unittest.TestCase):
    def test_status_counts_default_clamping_and_node_projection(self):
        hub = Mock()
        hub.list_tasks.return_value = {"tasks": [{"state": "RUNNING"}, {"state": "DONE"}] * 300}
        hub.state.return_value = {"nodes": [{"online": True}, {"online": 1}, {}]}
        ctx = SimpleNamespace(_hub=hub, _require=Mock())
        for kwargs, count in (({}, 200), ({"limit": 3}, 3), ({"limit": 0}, 1), ({"limit": 10**30}, 500)):
            with self.subTest(kwargs=kwargs):
                result = extensions.HubExtensionContext.status_counts(ctx, **kwargs)
                ctx._require.assert_called_with("status.read")
                hub.list_tasks.assert_called_with({"limit": str(count)})
                self.assertEqual(result, {"tasks": count, "running": (count + 1) // 2, "nodes": 3, "online": 1})

    def test_status_counts_rejects_invalid_types_and_revoked_grants_before_query(self):
        ctx = SimpleNamespace(_hub=Mock(), _require=Mock())
        counts = extensions.HubExtensionContext.status_counts
        for limit in (None, False, 2.5, "3"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                counts(ctx, limit=limit)
        with self.assertRaises(TypeError):
            counts(ctx, 4)
        ctx._require.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            counts(ctx)
        ctx._hub.list_tasks.assert_not_called()
        ctx._hub.state.assert_not_called()

    def test_legacy_query_compatibility_never_retries_access_denials(self):
        ctx = SimpleNamespace(_hub=Mock(), _require=Mock())
        ctx._hub.state.return_value = {"nodes": []}
        counts = extensions.HubExtensionContext.status_counts
        for error in (ValueError(), AdapterError(400, "invalid_request", "Unknown filter")):
            ctx._hub.list_tasks = Mock(side_effect=[error, {"tasks": [{"state": "DONE"}] * 4}])
            self.assertEqual(counts(ctx, limit=2)["tasks"], 2)
            self.assertEqual(ctx._hub.list_tasks.call_args_list, [call({"limit": "2"}), call({})])
        ctx._hub.list_tasks = Mock(side_effect=AdapterError(403, "forbidden", "Denied"))
        with self.assertRaises(AdapterError):
            counts(ctx)
        ctx._hub.list_tasks.assert_called_once_with({"limit": "200"})
