"""Private notification preferences and bounded event delivery."""

import hashlib
import logging
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from unicodedata import category
from urllib.parse import unquote_plus

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.blocks import redact
from hyperade_drop.fs import Directory
from hyperade_loopback_auth.fs import private_directory, read_private, write_private
from hyperade_notify import NotifyDispatcher, NotifyMessage, normalize_agent_event, webpush
from hyperade_notify.channels import NotifyDeliveryError, default_transport, format_request, redacted_config
from hyperade_protocol import decode_json, encode_json
from hyperade_state_store import inbox, push

from .assets import safe_read

logger = logging.getLogger(__name__)
NOTIFY_LIMIT = 64 << 10
_FILENAME = "notify.json"
_DEFAULT = dict(enabled=False, events=["turn.approval_required", "turn.completed", "turn.failed"],
                min_interval=2.0, dedup_ttl=30.0, channels=[])
_EVENTS = frozenset((*_DEFAULT["events"], "node.online", "node.offline", "ephemeral.expiring"))
_CHANNEL_KEYS = frozenset("type channel url webhook_url api_base server_url allow_http secret format bot_token "
                          "chat_id device_key group level topic token priority tags headers".split())
_SAMPLE = NotifyMessage("turn.completed", "HyperADE notification test", "This is a test notification.")
# Match key suffixes too: api_key, device_key, access_token, client_secret, etc.
_DROP_CREDENTIAL = re.compile(
    r"(?:ticket|token|authorization|password|passwd|pwd|secret|key|cookie|session[_-]?id)\s*[:=]"
    r"|bearer\s+|[a-f0-9]{64}|eyJ[\w-]+\.[\w-]+\.", re.I)


def _clean_push(message):
    def clean(text):
        if _DROP_CREDENTIAL.search(unquote_plus(text)) or inbox.contains_sensitive(text, extra_redact=redact):
            return ""
        return text

    return replace(message, title=clean(message.title), body=clean(message.body))


def _push_event(event):
    # Do not persist a second copy of tool arguments, raw errors, transcripts or request IDs.
    raw = event.get("payload")
    raw = raw if isinstance(raw, dict) else {}
    message = normalize_agent_event(event)
    summary = raw.get("summary") or raw.get("body")
    message = replace(message, body=summary if isinstance(summary, str) and len(summary) <= 1500 else "")
    safe = webpush.notification(_clean_push(message))
    identity = "request_id" if message.event_type == "turn.approval_required" else "turn_id"
    payload = {"title": safe["title"], "body": safe["body"],
               identity: hashlib.sha256(repr(message.dedup_key).encode()).hexdigest()}
    item = {"type": message.event_type, "payload": payload}
    if safe["url"] != "#inbox":
        item.update(node_id=message.node_id, adapter_id=message.adapter_id, thread_id=message.thread_id)
    return item


def _channel(entry, *, stored=False):
    if not isinstance(entry, dict):
        raise ValueError("Expected a notification channel object")
    if stored or "config" in entry:
        if (stored and entry.keys() != {"id", "label", "config"}
                or not stored and entry.keys() - {"label", "config"}):
            raise ValueError("Invalid notification channel fields")
        cfg = entry["config"]
    else:
        if "id" in entry:
            raise ValueError("Channel IDs are assigned by the hub")
        cfg = {key: value for key, value in entry.items() if key != "label"}
    label = entry.get("label", "")
    if (not isinstance(label, str) or len(label) > 40 or any(category(c) in ("Cc", "Cs") for c in label)
            or not isinstance(cfg, dict)):
        raise ValueError("Invalid notification channel label or configuration")
    format_request(cfg, _SAMPLE)
    key = entry["id"] if stored else "ch-" + secrets.token_hex(6)
    if not isinstance(key, str) or not re.fullmatch(r"ch-[0-9a-f]{12}", key):
        raise ValueError("Invalid notification channel ID")
    return dict(id=key, label=label, config=deepcopy(cfg))


def _settings(patch):
    if "enabled" in patch and type(patch["enabled"]) is not bool:
        raise ValueError("Expected enabled boolean")
    if "events" in patch:
        events = patch["events"]
        if (not isinstance(events, list) or len(events) > len(_EVENTS)
                or any(not isinstance(event, str) or event not in _EVENTS for event in events)
                or len(set(events)) != len(events)):
            raise ValueError("Invalid notification events")
    for key in ("min_interval", "dedup_ttl"):
        if key in patch:
            value = patch[key]
            if type(value) not in (int, float) or not 0 <= value <= 3600:
                raise ValueError("Invalid notification timing")
            patch[key] = float(value)
    return patch


def _channels(rows, *, stored=False, legacy=False):
    if not isinstance(rows, list) or len(rows) > 16:
        raise ValueError("Expected at most 16 notification channels")
    return [_channel(row, stored=stored or (legacy and isinstance(row, dict) and "id" in row)) for row in rows]


def _preferences(saved, *, legacy=False):
    if legacy and isinstance(saved, list):
        saved = {"channels": saved}
    if (not isinstance(saved, dict) or saved.keys() - _DEFAULT.keys()
            or legacy and "channels" not in saved):
        raise ValueError("Invalid notification preferences")
    cfg = deepcopy(_DEFAULT) | _settings(saved)
    channels = cfg["channels"] = _channels(cfg["channels"], stored=not legacy, legacy=legacy)
    if legacy and any(row["config"].keys() - _CHANNEL_KEYS for row in channels):
        raise ValueError("Invalid legacy notification channel")
    if len({row["id"] for row in channels}) != len(channels):
        raise ValueError("Duplicate notification channel IDs")
    return cfg


def _file_version(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _revision(path):
    try:
        return _file_version(path.lstat())
    except FileNotFoundError:
        return None


@dataclass
class _Staged:
    name: str
    version: tuple | None = None
    published: bool = False
    retain: bool = False


@contextmanager
def _stage(directory, data, *, backup=False):
    if len(data) > NOTIFY_LIMIT:
        raise ValueError("Notification preferences exceed size limit")
    prefix = ".notify-recovery-" if backup else ".notify-"
    temp = _Staged(prefix + secrets.token_hex(12) + ".token")
    if os.name != "nt":
        fd = os.open(temp.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory.fd)
    try:
        if os.name == "nt":
            write_private(directory.path / temp.name, data)
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        temp.version = _revision(directory.path / temp.name)
        if temp.version is None:
            raise FileNotFoundError("Missing staged notification preferences")
        yield temp
    finally:
        if not temp.published and not temp.retain:
            with suppress(FileNotFoundError):
                directory.unlink(temp.name)


def _save(directory, temp):
    directory.same_location()
    if os.name == "nt":
        os.replace(directory.path / temp.name, directory.path / _FILENAME)
    else:
        os.replace(temp.name, _FILENAME, src_dir_fd=directory.fd, dst_dir_fd=directory.fd)
    temp.published = True
    if _revision(directory.path / _FILENAME) != temp.version:
        raise OSError("Notification preferences changed during publication")


def _link_new(directory, name):
    if os.name == "nt":
        os.link(directory.path / name, directory.path / _FILENAME)
    else:
        os.link(name, _FILENAME, src_dir_fd=directory.fd, dst_dir_fd=directory.fd, follow_symlinks=False)


def _migrate_channels(root):
    # Only the old Hub-level document, never an extension's private channels.
    source = root / "channels.json"
    try:
        version = _revision(source)
        if version is None:
            return
        raw = read_private(source, max_bytes=NOTIFY_LIMIT)
        cfg = _preferences(decode_json(raw, max_bytes=NOTIFY_LIMIT), legacy=True)
        with Directory(root) as directory, _stage(directory, encode_json(cfg)) as temp:
            directory.same_location()
            if _revision(source) != version:
                raise OSError("Legacy notification preferences changed")
            # Publish without replacing a concurrent winner. _stage unlinks
            # only our temporary name; the original is left intact.
            with suppress(FileExistsError):
                _link_new(directory, temp.name)
    except (OSError, ValueError, RecursionError, NotifyDeliveryError):
        logger.warning("Legacy notification preferences unavailable; manual migration required")


def _delete_posix(parent, version):
    # A writer can change the same inode after open_read. Recheck the full
    # published version on the entry actually moved into our private directory.
    slot = ".notify-claim-" + secrets.token_hex(12)
    os.mkdir(slot, 0o700, dir_fd=parent)
    try:
        private = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            os.rename(_FILENAME, "file", src_dir_fd=parent, dst_dir_fd=private)
            try:
                moved = os.lstat("file", dir_fd=private)
                if moved.st_nlink != 1 or _file_version(moved) != version:
                    raise OSError("Notification preferences changed during rollback")
                os.unlink("file", dir_fd=private)
            except OSError:
                os.link("file", _FILENAME, src_dir_fd=private, dst_dir_fd=parent, follow_symlinks=False)
                os.unlink("file", dir_fd=private)
                raise
        finally:
            os.close(private)
    finally:
        with suppress(OSError):  # Keep the claimed file if the public name was reclaimed.
            os.rmdir(slot, dir_fd=parent)


def _rollback(directory, temp, previous):
    # Delete only the verified handle (Windows) or its claimed entry (POSIX).
    with directory.open_read(_FILENAME, delete=True) as stream:
        info = os.fstat(stream.fileno())
        if not info.st_ino or _file_version(info) != temp.version:
            raise OSError("Notification preferences no longer owned by this writer")
        if os.name == "nt":
            directory.delete_open(_FILENAME, stream)
        else:
            _delete_posix(directory.fd, temp.version)

    # A competing writer may already have reclaimed the name. Never replace it.
    directory.same_location()
    path = directory.path / _FILENAME
    if previous is not None:
        _link_new(directory, previous.name)
    restored = previous.version if previous is not None else None
    if _revision(path) != restored:
        raise OSError("Notification preferences changed during recovery")
    if previous is not None:
        directory.unlink(previous.name)
        previous.published = True
    return restored


class NotifyStore:
    def __init__(self, root, *, transport=None):
        self.root = Path(root).absolute()
        self._transport = default_transport if transport is None else transport
        self._lock, self._closed = Lock(), False
        self._store = None
        self._push_ids = ()
        self._inflight = (Lock(), set())
        self._vapid_path = self.root / ".hyperade-private" / "vapid.key"
        path = self.root / _FILENAME
        self._revision = _revision(path)
        if self._revision is None:
            _migrate_channels(self.root)
            self._revision = _revision(path)
        if self._revision is not None:
            saved = decode_json(safe_read(path, NOTIFY_LIMIT), max_bytes=NOTIFY_LIMIT)
        else:
            saved = {}
        cfg = _preferences(saved)
        self._state = cfg, self._dispatcher(cfg)

    def bind_store(self, store):
        with self._lock:
            ids = ()
            if store is not None:
                with store.transaction() as db:
                    ids = push.ids(db)
            self._store = store
            self._set_push(ids if ids and webpush.is_available() else (), rebind=True)

    def _set_push(self, ids, *, rebind=False):
        # Under the subscription lock. Do not restart a live worker or invalidate
        # other destinations' in-flight rows when one browser joins or leaves.
        self._push_ids = ids
        cfg, active = self._state
        if not ids and not (cfg["enabled"] and cfg["channels"]):
            if active:
                active.close(timeout=0, drop_pending=True)
            self._state = cfg, None
        elif rebind or not active:
            active = active or self._dispatcher(cfg)
            self._state = cfg, active
            self._bind_outbox(cfg, active)
        else:
            active.outbox.push_ids = ids
            active.wake()

    def _wake_active(self):
        with self._lock:
            active = None if self._closed else self._state[1]
        if active is not None:
            active.wake()

    def _bind_outbox(self, cfg, active):
        if active is not None:
            # Channel indices are meaningful only for this ordered subscription.
            channels = cfg["channels"] if cfg["enabled"] else []
            destinations = ",".join(row["id"] for row in channels)
            kind = "notify:" + destinations + ":" + ",".join(sorted(cfg["events"]))
            queue = None
            if self._store:
                queue = push.NotificationQueue(self._store, kind, len(channels), _push_event,
                                               inflight=self._inflight, on_release=self._wake_active)
                queue.push_ids = self._push_ids
            active.bind_outbox(queue)

    def _vapid(self, *, create=False):
        if self._closed or self._store is None:
            raise AdapterError(503, "notify_unavailable", "Notification store unavailable")
        with private_directory(self._vapid_path.parent, create=create):
            try:
                return read_private(self._vapid_path, max_bytes=4096)
            except FileNotFoundError:
                if not create:
                    raise
                pem = webpush.generate_vapid_key()
                write_private(self._vapid_path, pem)
                return pem

    def push_key(self):
        with self._lock:
            return webpush.vapid_public_key(self._vapid(create=True))

    def subscribe_push(self, payload):
        values = webpush.validate_subscription(payload)
        with self._lock:
            webpush.vapid_public_key(self._vapid(create=True))
            with self._store.transaction() as db:
                try:
                    key = push.subscribe(db, *values)
                except OverflowError:
                    raise AdapterError(409, "push_limit", "Too many push subscriptions") from None
                ids = push.ids(db)
            self._set_push(ids)
            return key

    def unsubscribe_push(self, key):
        with self._lock:
            if self._closed or self._store is None:
                return False
            with self._store.transaction() as db:
                if not push.remove(db, key):
                    return False
                ids = push.ids(db)
            self._set_push(ids)
            return True

    def _send_push(self, key, message):
        with self._lock:
            store = self._store
            if self._closed or key not in self._push_ids or message.event_type not in self._state[0]["events"]:
                return False
            with store.transaction() as db:
                subscription = push.get(db, key)
            if not subscription:
                return False
            pem = self._vapid()
        # No lock or SQLite transaction during DNS, signing, TLS or the POST.
        try:
            status = webpush.send(subscription, pem, _clean_push(message))
        except NotifyDeliveryError as exc:
            if exc.status != 410:
                raise
            status = exc.status
        if status == 410:
            self.unsubscribe_push(key)
            return False
        if not 200 <= status < 300:
            raise NotifyDeliveryError(status=status)
        with store.transaction() as db:
            push.mark_used(db, key)
        return True

    def _send(self, request, *, timeout):
        try:
            self._transport(request, timeout=timeout)
        except NotifyDeliveryError:
            raise
        except Exception:
            raise NotifyDeliveryError("Notification delivery failed") from None

    def _dispatcher(self, cfg):
        channels = cfg["channels"] if cfg["enabled"] else []
        if channels or self._push_ids:
            return NotifyDispatcher([row["config"] for row in channels], transport=self._send,
                                    push_sender=self._send_push, push_events=cfg["events"],
                                    min_interval=cfg["min_interval"], dedup_ttl=cfg["dedup_ttl"])
        return None

    @staticmethod
    def _public(cfg, dispatcher):
        channels = [dict(id=row["id"], label=row["label"], config={
            key: value for key, value in redacted_config([row["config"]])[0].items() if key in _CHANNEL_KEYS
        }) for row in cfg["channels"]]
        return dict(cfg, events=list(cfg["events"]), channels=channels, stats=dispatcher.stats() if dispatcher else {})

    def public_config(self):
        return self._public(*self._state)

    @staticmethod
    def _updated(cfg, patch):
        if not isinstance(patch, dict) or patch.keys() - (_DEFAULT.keys() | {"add_channel", "remove_channel_id"}):
            raise ValueError("Unknown notification preferences")
        edit = patch.keys() & {"add_channel", "remove_channel_id"}
        if "channels" in patch and edit:
            raise ValueError("Cannot combine channel replacement with channel edits")
        updated = cfg | _settings({key: deepcopy(value) for key, value in patch.items() if key in _DEFAULT})
        if "channels" in patch:
            updated["channels"] = _channels(patch["channels"])
        if "remove_channel_id" in edit:
            key = patch["remove_channel_id"]
            if not isinstance(key, str) or not key:
                raise ValueError("Expected notification channel ID")
            updated["channels"] = [row for row in cfg["channels"] if row["id"] != key]
            if len(updated["channels"]) == len(cfg["channels"]):
                raise AdapterError(404, "not_found", "Notification channel not found")
        if "add_channel" in edit:
            if len(updated["channels"]) >= 16:
                raise ValueError("Too many notification channels")
            updated["channels"] = [*updated["channels"], _channel(patch["add_channel"])]
        if len({row["id"] for row in updated["channels"]}) != len(updated["channels"]):
            raise ValueError("Duplicate notification channel IDs")
        return updated

    def update(self, patch):
        with self._lock:
            if self._closed:
                raise AdapterError(503, "closing", "Notification store is closing")
            state, store, version = self._state, self._store, self._revision
            cfg, old = state
            outbox = old.outbox if old else None
        updated = self._updated(cfg, patch)
        if updated == cfg:
            return self._public(cfg, old)
        removed_events = set(cfg["events"]).difference(updated["events"]) if store else set()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.root / _FILENAME
        with Directory(self.root) as directory, _stage(directory, encode_json(updated)) as temp:
            # Even without SQLite, verification can fail after the rename.
            backup = (_stage(directory, safe_read(path, NOTIFY_LIMIT), backup=True)
                      if version is not None else nullcontext())
            with backup as previous, self._lock:
                if self._closed:
                    raise AdapterError(503, "closing", "Notification store is closing")
                if self._state is not state or self._store is not store:
                    raise AdapterError(409, "notify_changed", "Notification preferences changed")
                active = self._commit(directory, temp, previous, version, updated, outbox, removed_events)
                if old is not None:
                    old.close(timeout=0, drop_pending=True)
                self._bind_outbox(updated, active)
                self._state = updated, active
        if old is not None:
            old.close(drop_pending=True)
        return self._public(updated, active)

    def _commit(self, directory, temp, previous, version, updated, outbox, removed_events):
        path = directory.path / _FILENAME
        active = self._dispatcher(updated)
        try:
            with (self._store.transaction() if outbox or removed_events else nullcontext()) as db:
                if db is not None:
                    db.execute("BEGIN IMMEDIATE")
                if _revision(path) != version:
                    raise AdapterError(409, "notify_changed", "Notification preferences changed")
                if outbox:
                    outbox.discard(db)
                if removed_events:
                    push.discard_events(db, removed_events)
                _save(directory, temp)
        except BaseException as exc:
            if active is not None:
                active.close(drop_pending=True)
            if temp.published:
                try:
                    self._revision = _rollback(directory, temp, previous)
                except (OSError, NotImplementedError) as recovery:
                    if previous is not None:
                        previous.retain = True
                    raise AdapterError(503, "notify_recovery_required",
                                       "Could not safely restore notification preferences") from recovery
            if isinstance(exc, sqlite3.Error):
                raise AdapterError(503, "notify_unavailable", "Notification queue unavailable") from exc
            raise
        if temp.published:
            self._revision = temp.version
        return active

    def test_send(self, channel_id=None):
        cfg, _ = self._state
        channels = cfg["channels"]
        if channel_id is not None:
            if not isinstance(channel_id, str) or not channel_id:
                raise ValueError("Expected notification channel ID")
            channels = [row for row in channels if row["id"] == channel_id]
            if not channels:
                raise AdapterError(404, "not_found", "Notification channel not found")
        if not channels:
            raise AdapterError(400, "invalid_request", "No notification channels configured")
        sent = 0
        for row in channels:
            try:
                self._send(format_request(row["config"], _SAMPLE), timeout=5.0)
            except (NotifyDeliveryError, ValueError):
                continue
            sent += 1
        failed = len(channels) - sent
        return {"ok": sent > 0 and failed == 0, "sent": sent, "failed": failed}

    def notify_drop_share(self, node_id, share_id, name, size):
        cfg, active = self._state
        if not cfg["channels"]:
            raise AdapterError(409, "notify_no_channels", "No notification channels configured")
        if not cfg["enabled"] or active is None:
            raise AdapterError(409, "notify_disabled", "Notifications are disabled")
        name = "".join(c if c.isprintable() or c == "\u200d" else " " for c in name)
        if _DROP_CREDENTIAL.search(unquote_plus(name)):
            name = "[redacted]"
        path = f"/api/nodes/{node_id}/drop/download/{share_id}"
        message = NotifyMessage("drop.shared", "HyperADE Drop", f"{name} ({size} B)\n{path}",
                                node_id=node_id, dedup_key=("drop.shared", node_id, share_id))
        if not active.enqueue(message):
            raise AdapterError(503, "notify_unavailable", "Notification queue unavailable")

    @contextmanager
    def subscription(self, event):
        kind = event.get("type")
        if not isinstance(kind, str) or kind not in _EVENTS:
            yield None
            return
        # Select and commit against the same subscription generation as update().
        with self._lock:
            cfg, active = self._state
            subscriber = active if kind in cfg["events"] else None
            yield subscriber
            if subscriber and subscriber.outbox:
                subscriber.wake()

    def dispatch_event(self, event, *, retired=None):
        with self.subscription(event) as active:
            if active is None:
                return
            if active.outbox is None:
                if retired is None or not retired.is_set():
                    active.enqueue(event)
                return
            try:
                with self._store.transaction() as db:
                    # A worker may have disconnected while we waited for either lock.
                    if retired is None or not retired.is_set():
                        active.outbox.put(db, event)
            except sqlite3.Error:
                logger.warning("Could not queue node lifecycle notification")

    def close(self):
        with self._lock:
            self._closed = True
            cfg, old = self._state
            self._state = cfg, None
        if old is not None:
            old.close(drop_pending=True)
