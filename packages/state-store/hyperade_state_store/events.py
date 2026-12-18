"""Durable Hub sequence and notification delivery queue."""

import hashlib
import json
from time import time

from . import tasks
from .artifacts import clean_payload

MAX_EVENTS = 50_000
MAX_AGE = 7 * 86400


def prune(db, now=None):
    cutoff = (time() if now is None else now) - MAX_AGE
    db.execute("DELETE FROM events WHERE ts <= ?", (cutoff,))
    db.execute("""DELETE FROM events WHERE seq <=
                  (SELECT seq FROM events ORDER BY seq DESC LIMIT 1 OFFSET ?)""", (MAX_EVENTS,))
    db.execute("DELETE FROM outbox WHERE status='failed' AND next_retry_at <= ?", (cutoff,))


def cursor(db):
    row = db.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
    return row[0] if row else 0


def floor(db):
    first = db.execute("SELECT min(seq) FROM events").fetchone()[0]
    if first is None:
        return cursor(db)
    reset = db.execute("SELECT max(seq) FROM events WHERE type='stream.reset'").fetchone()[0]
    return max(first - 1, reset or 0)


def reset(db, minimum):
    """Reserve a cursor above both streams, without persisting simulated frames."""
    prune(db)
    seq = max(minimum, cursor(db) + 1)
    db.execute("INSERT INTO events(seq, ts, type, payload_json) VALUES (?, ?, 'stream.reset', '{}')", (seq, time()))
    return seq


def _encode(event):
    return json.dumps({k: v for k, v in event.items() if k != "seq"},
                      ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def append(db, event, *, local_only=False, outbox=None, now=None, raw=None, approving=(), node_generation=None):
    """Commit the SSE body, task projection and notification without persisting artifact grants."""
    now = time() if now is None else now
    if raw is None:
        raw = _encode(event)
    # Nodes can replay their buffers after a Hub restart. A node sequence alone
    # isn't unique: it restarts at zero when the node process restarts.
    gen = "" if node_generation is None else node_generation
    origin = None
    if "seq" in event and event.get("ts"):
        basis = f"{gen}:{event['seq']}:{raw}" if gen else f"{event['seq']}:{raw}"
        origin = hashlib.sha256(basis.encode()).digest()
        if db.execute("SELECT 1 FROM events WHERE origin=?", (origin,)).fetchone():
            return None
    payload = clean_payload(db, event)
    if payload != event.get("payload"):
        event = dict(event, payload=payload)
        raw = _encode(event)
    seq = db.execute("""INSERT INTO events(ts, node_id, adapter_id, thread_id, type, payload_json,
                                           local_only, origin, node_generation)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (now, event.get("node_id"), event.get("adapter_id"), event.get("thread_id"),
                      event["type"], raw, local_only, origin, gen)).lastrowid
    tasks.observe(db, event, seq=seq, approving=approving, node_generation=node_generation)
    if outbox is not None:
        outbox.put(db, dict(event, seq=seq))
    if seq % 1000 == 0:
        prune(db, now)
    return seq


PURGED_TYPE = "_purged"


def purge_node(db, node_id):
    """Replace a removed node's rows in place so contiguous cold SSE replay never stalls on a gap."""
    db.execute("""UPDATE events SET type=?, node_id='', node_generation='', adapter_id='',
                  thread_id='', payload_json='{}', local_only=0, origin=NULL
                  WHERE node_id=?""", (PURGED_TYPE, node_id))


def replay(db, since, limit=32):
    return db.execute("""SELECT seq, payload_json, local_only, type FROM events
                         WHERE seq > ? ORDER BY seq LIMIT ?""", (since, limit)).fetchall()


def _notification(event):
    """Keep the display text and delivery identity, not agent transcripts or tool arguments."""
    # Keep one extra character so the notifier can mark truncated fields.
    item = {key: event[key][:257] for key in ("ts", "type", "node_id", "adapter_id", "thread_id")
            if isinstance(event.get(key), str)}
    if "seq" in event:
        item["seq"] = event["seq"]
    payload = event.get("payload", {})
    if isinstance(payload, dict):
        ids = ("request_id", "approval_id") if event["type"] == "turn.approval_required" else ("turn_id",)
        fields = {key: payload[key][:257] for key in ids if isinstance(payload.get(key), str)}
        if isinstance(payload.get("title"), str):
            fields["title"] = payload["title"][:121]
        for key in ("body", "message", "text", "error", "summary"):
            value = payload.get(key)
            if isinstance(value, str) and value[:1501].strip():
                fields["body"] = value[:1501]
                break
        item["payload"] = fields
    return item


class Outbox:
    """Single-consumer queue. Do not hold a database transaction during delivery."""

    def __init__(self, store, kind, channels=1, *, max_queue=128):
        self.store, self.kind = store, kind
        self.channels, self.max_queue = channels, max_queue

    def put(self, db, event):
        item = _notification(event)
        db.executemany("INSERT INTO outbox(kind, payload_json) VALUES (?, ?)",
                       ((self.kind, json.dumps(dict(item, _channel=i), ensure_ascii=False))
                        for i in range(self.channels)))
        db.execute("""DELETE FROM outbox WHERE kind=? AND id <=
                      (SELECT id FROM outbox WHERE kind=? ORDER BY id DESC LIMIT 1 OFFSET ?)""",
                   (self.kind, self.kind, self.max_queue))

    def discard(self, db):
        db.execute("DELETE FROM outbox WHERE kind=?", (self.kind,))

    def next(self):
        with self.store.transaction() as db:
            row = db.execute("""SELECT id, payload_json FROM outbox
                                WHERE kind=? AND status='pending' AND next_retry_at<=? ORDER BY id LIMIT 1""",
                             (self.kind, time())).fetchone()
            if row:
                return row["id"], json.loads(row["payload_json"])

    def finish(self, row_id, success, *, min_interval=0):
        with self.store.transaction() as db:
            if success:
                db.execute("DELETE FROM outbox WHERE id=?", (row_id,))
            else:
                db.execute("""UPDATE outbox SET attempts=attempts+1, next_retry_at=?+max(?, 2 << attempts),
                              status=CASE WHEN attempts>=4 THEN 'failed' ELSE 'pending' END WHERE id=?""",
                           (time(), min_interval, row_id))
