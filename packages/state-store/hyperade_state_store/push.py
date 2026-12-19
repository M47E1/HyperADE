"""Private Web Push destinations and per-device durable delivery, owned by the Hub."""

import json
import secrets
from threading import Lock
from time import time

from .events import Outbox

_LIMIT = 32
_PREFIX = "webpush:"


def ids(db):
    return tuple(row[0] for row in db.execute("SELECT subscription_id FROM push_subscriptions ORDER BY rowid"))


def get(db, subscription_id):
    return db.execute("SELECT * FROM push_subscriptions WHERE subscription_id=?", (subscription_id,)).fetchone()


def remove(db, subscription_id):
    db.execute("DELETE FROM outbox WHERE kind=?", (_PREFIX + subscription_id,))
    return db.execute("DELETE FROM push_subscriptions WHERE subscription_id=?", (subscription_id,)).rowcount == 1


def discard_events(db, removed):
    """Channel edits do not invalidate device retries; only prune events that were disabled."""
    rows = db.execute("SELECT id, payload_json FROM outbox WHERE kind GLOB ?", (_PREFIX + "*",))
    obsolete = [(key,) for key, payload in rows if json.loads(payload)["type"] in removed]
    db.executemany("DELETE FROM outbox WHERE id=?", obsolete)


def mark_used(db, subscription_id):
    db.execute("UPDATE push_subscriptions SET last_used_at=? WHERE subscription_id=?", (time(), subscription_id))


def subscribe(db, endpoint, p256dh, auth):
    """Repeating a registration is idempotent. New keys must not inherit old pending sends or a late 410."""
    key = "psub-" + secrets.token_hex(16)
    # Take the SQLite writer lock before checking capacity, including across Hub processes.
    inserted = db.execute("""INSERT INTO push_subscriptions(subscription_id, endpoint, p256dh, auth, created_at)
                             SELECT ?, ?, ?, ?, ? WHERE (SELECT count(*) FROM push_subscriptions) < ?
                             ON CONFLICT(endpoint) DO NOTHING""", (key, endpoint, p256dh, auth, time(), _LIMIT))
    if inserted.rowcount:
        return key
    old = db.execute("SELECT * FROM push_subscriptions WHERE endpoint=?", (endpoint,)).fetchone()
    if old is None:
        raise OverflowError("Too many push subscriptions")
    if (old["p256dh"], old["auth"]) == (p256dh, auth):
        return old["subscription_id"]
    remove(db, old["subscription_id"])
    db.execute("INSERT INTO push_subscriptions VALUES (?, ?, ?, ?, ?, NULL)", (key, endpoint, p256dh, auth, time()))
    return key


class NotificationQueue(Outbox):
    """Preserve existing channel indices and retries; push rows belong to one opaque ID, never a list slot."""

    push_ids = ()

    def __init__(self, store, kind, channels, project, *, inflight=None, on_release=None):
        super().__init__(store, kind, channels)
        self.project = project
        self._inflight_lock, self._inflight = inflight or (Lock(), set())
        self._on_release = on_release

    def release(self, row_id):
        with self._inflight_lock:
            removed = row_id in self._inflight
            self._inflight.discard(row_id)
        if removed and self._on_release is not None:
            self._on_release()

    def put(self, db, event):
        if self.channels:
            super().put(db, event)
        if self.push_ids:
            safe = self.project(event)
            for key in self.push_ids:
                Outbox(self.store, _PREFIX + key).put(db, safe)

    def next(self):
        keys = self.push_ids
        if not keys:
            return super().next()
        kinds = (self.kind, *(_PREFIX + key for key in keys))
        slots = ",".join("?" for _ in kinds)
        skip = set()
        while True:
            with self._inflight_lock:
                skip.update(self._inflight)
            extra = f" AND id NOT IN ({','.join('?' for _ in skip)})" if skip else ""
            with self.store.transaction() as db:
                row = db.execute(f"""SELECT id, kind, payload_json FROM outbox
                                    WHERE kind IN ({slots}) AND status='pending' AND next_retry_at<=?{extra}
                                    ORDER BY id LIMIT 1""", (*kinds, time(), *skip)).fetchone()
            if not row:
                return None
            row_id = row["id"]
            item = json.loads(row["payload_json"])
            if row["kind"] != self.kind:
                with self._inflight_lock:
                    if row_id in self._inflight:
                        skip.add(row_id)
                        continue
                    self._inflight.add(row_id)
                item["_channel"] = row["kind"].removeprefix(_PREFIX)
            return row_id, item
