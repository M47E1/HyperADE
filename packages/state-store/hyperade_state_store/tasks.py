"""Task transitions and projection of observations from the node protocol."""

import json
import logging
from time import time

from .artifacts import strip_artifacts

_ALLOWED = {
    "IDLE": {"RUNNING"},
    "RUNNING": {"WAITING_APPROVAL", "DONE", "ABORTED"},
    "WAITING_APPROVAL": {"RUNNING", "ABORTED"},
    "DONE": {"RUNNING"},
    "ABORTED": {"RUNNING"},
}
_TERMINAL = {"DONE", "ABORTED"}
_FAILED = ("failed", "cancelled", "canceled", "interrupted", "aborted", "stopped")
_END_EVENTS = ("turn.completed", "turn.failed", "turn.stopped")
_TASK_EVENTS = ("turn.started", "turn.approval_required", "thread.updated", *_END_EVENTS)
_KEY = "node_id=? AND adapter_id=? AND thread_id=?"
logger = logging.getLogger(__name__)


class InvalidTransitionError(ValueError):
    pass


def create(db, node_id, adapter_id, thread_id):
    now = time()
    return db.execute(
        """INSERT INTO tasks(node_id, adapter_id, thread_id, state, created_at, updated_at)
           VALUES (?, ?, ?, 'IDLE', ?, ?)""", (node_id, adapter_id, thread_id, now, now)
    ).lastrowid


def transition(db, task_id, state, *, new_turn=False, turn_id=None, started_seq=None, error=None):
    row = db.execute("""SELECT state, coalesce(started_at, created_at) AS started
                        FROM tasks LEFT JOIN task_runs ON task_id=id WHERE id=?""", (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    previous = row["state"]
    if state not in _ALLOWED[previous] or previous in _TERMINAL and new_turn is not True:
        logger.warning("Invalid task transition %s -> %s (task %s)", previous, state, task_id)
        raise InvalidTransitionError(f"{previous} -> {state}")

    now = time()
    starting = previous == "IDLE" or previous in _TERMINAL
    if starting:
        db.execute("""INSERT INTO task_runs(task_id, turn_id, started_at, started_seq) VALUES (?, ?, ?, ?)
                      ON CONFLICT(task_id) DO UPDATE SET turn_id=excluded.turn_id,
                      started_at=excluded.started_at, started_seq=excluded.started_seq,
                      approval_ids='[]', resolved_ids='[]'""",
                   (task_id, turn_id, now, started_seq))
    finished = duration = None
    if state in _TERMINAL:
        finished, duration = now, max(0, round((now - row["started"]) * 1000))
    db.execute("""UPDATE tasks SET state=?, updated_at=max(updated_at+0.000001, ?), finished_at=?, duration_ms=?,
                  last_error=?, turn_count=turn_count+? WHERE id=?""",
               (state, now, finished, duration, strip_artifacts(error) if error else error, starting, task_id))


def list_tasks(db, *, node_id=None, adapter_id=None, state=None):
    if state is not None and state not in _ALLOWED:
        raise ValueError("Invalid task state")
    filters = {"node_id": node_id, "adapter_id": adapter_id, "state": state}
    where = [f"{k}=:{k}" for k, v in filters.items() if v is not None]
    sql = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(where) if where else "")
    return [dict(row) for row in db.execute(sql + " ORDER BY updated_at DESC, id DESC", filters)]


def _current(db, key):
    return db.execute("""SELECT tasks.*, turn_id, started_seq, approval_ids, resolved_ids FROM tasks
                         LEFT JOIN task_runs ON task_id=id WHERE node_id=? AND adapter_id=?
                         AND (thread_id=? OR initial_thread_id=?)""", (*key, key[2])).fetchone()


def _text(payload, field):
    value = payload.get(field)
    return value if isinstance(value, str) and value else None


def _turn_id(payload):
    return _text(payload, "turn_id") or _text(payload, "turnId")


def _approval_id(payload):
    return _text(payload, "request_id") or _text(payload, "approval_id")


def _metadata(db, task_id, payload):
    fields = [_text(payload, k) for k in ("workspace_id", "worktree_branch", "title")]
    if any(fields):
        fields = [strip_artifacts(value) if value else None for value in fields]
        db.execute("""UPDATE tasks SET workspace_id=coalesce(?, workspace_id),
                      worktree_branch=coalesce(?, worktree_branch), title=coalesce(?, title) WHERE id=?""",
                   (*fields, task_id))


def _replay(db, key, since, *, completion_only=False):
    if since is None:
        return
    for seq, kind, raw in db.execute(f"""SELECT seq, type, payload_json FROM events WHERE seq>? AND {_KEY}
                                        AND type IN ('turn.started','turn.approval_required','thread.updated',
                                                     'turn.completed','turn.failed','turn.stopped')
                                        ORDER BY seq""", (since, *key)):
        if not completion_only or kind == "turn.completed":
            observe(db, json.loads(raw), seq=seq)


def start(db, key, payload, *, explicit=False, since=None, seq=None):
    """SSE may beat the receipt. Only a distinct, accepted command can replace an existing turn."""
    row = _current(db, key)
    task_id = row["id"] if row else create(db, *key)
    turn_id = _turn_id(payload)
    if not explicit:
        if not row or row["state"] == "IDLE":
            transition(db, task_id, "RUNNING", turn_id=turn_id, started_seq=seq)
            _metadata(db, task_id, payload)
        return task_id

    request_id, turn_seq = _text(payload, "request_id"), payload.get("turn_seq")
    # A new turn ID wins over a request ID reused after the node's cache expires.
    if db.execute("""SELECT 1 FROM task_receipts WHERE task_id=? AND
                     (turn_id=? OR request_id=? OR turn_seq=?)""",
                  (task_id, turn_id, None if turn_id else request_id,
                   None if turn_id or request_id else turn_seq)).fetchone():
        return None  # Duplicate receipt: no new turn or prompt to project.
    if row and turn_id and row["turn_id"]:
        echo = turn_id == row["turn_id"]
    else:
        echo = row and since is not None and (row["started_seq"] or 0) > since
    if echo:
        turn_id = turn_id or row["turn_id"]
        if turn_id and not row["turn_id"]:
            _bind_turn(db, row, turn_id)
    else:
        if row and row["turn_id"]:
            # Also remember turns seen only via SSE, so their late frames
            # cannot bind to a new receipt that omits its turn ID.
            db.execute("INSERT OR IGNORE INTO task_receipts(task_id, turn_count, turn_id) VALUES (?, ?, ?)",
                       (task_id, row["turn_count"], row["turn_id"]))
        if row and row["state"] in ("RUNNING", "WAITING_APPROVAL"):
            transition(db, task_id, "ABORTED")
        transition(db, task_id, "RUNNING", new_turn=True, turn_id=turn_id)
    db.execute("""INSERT OR IGNORE INTO task_receipts(task_id, turn_count, request_id, turn_id, turn_seq)
                  SELECT id, turn_count, ?, ?, ? FROM tasks WHERE id=?""", (request_id, turn_id, turn_seq, task_id))
    # Match the node's bounded idempotency ledger.
    db.execute("""DELETE FROM task_receipts WHERE task_id=? AND turn_count <=
                  (SELECT turn_count-512 FROM tasks WHERE id=?)""", (task_id, task_id))
    if not echo:
        _replay(db, key, since)
    _metadata(db, task_id, payload)
    return task_id


def _bind_turn(db, row, turn_id):
    db.execute("UPDATE task_runs SET turn_id=? WHERE task_id=?", (turn_id, row["id"]))
    db.execute("UPDATE task_receipts SET turn_id=? WHERE task_id=? AND turn_count=?",
               (turn_id, row["id"], row["turn_count"]))
    _touch(db, row["id"])


def _touch(db, task_id):
    db.execute("UPDATE tasks SET updated_at=max(updated_at+0.000001, ?) WHERE id=?", (time(), task_id))


def _approvals(db, task_id, ids):
    value = json.dumps(sorted(ids))
    if db.execute("UPDATE task_runs SET approval_ids=? WHERE task_id=? AND approval_ids!=?",
                  (value, task_id, value)).rowcount:
        _touch(db, task_id)


def answer(db, key, request_id, decision=None, *, since=None):
    """Only confirmed answers resolve a prompt. Declining a tool is not stopping a turn."""
    row = _current(db, key)
    if not row or row["state"] == "IDLE":
        start(db, key, {})
        row = _current(db, key)
    if row["state"] in _TERMINAL:
        return
    resolved = json.loads(row["resolved_ids"])
    if request_id in resolved and row["state"] == "WAITING_APPROVAL":
        return
    remaining = set(json.loads(row["approval_ids"])) - {request_id}
    if request_id not in resolved:
        resolved.append(request_id)
        db.execute("UPDATE task_runs SET approval_ids=?, resolved_ids=? WHERE task_id=?",
                   (json.dumps(sorted(remaining)), json.dumps(resolved), row["id"]))
        _touch(db, row["id"])
    if remaining:
        return
    if row["state"] == "WAITING_APPROVAL":
        transition(db, row["id"], "RUNNING")
    _replay(db, key, since, completion_only=True)


def observe(db, event, *, seq=None, approving=()):
    kind = event["type"]
    if kind not in _TASK_EVENTS:
        return
    key = tuple(event.get(k) for k in ("node_id", "adapter_id", "thread_id"))
    if not all(key):
        return
    payload = event.get("payload", {})
    turn_id = _turn_id(payload)
    row = _current(db, key)
    initial = _text(payload, "initial_thread_id")
    if not row and kind == "thread.updated" and initial and initial != key[2]:
        old = _current(db, (*key[:2], initial))
        if old and (not turn_id or not old["turn_id"] or old["turn_id"] == turn_id):
            db.execute("UPDATE tasks SET thread_id=? WHERE id=?", (key[2], old["id"]))
            db.execute("UPDATE task_runs SET initial_thread_id=? WHERE task_id=?", (initial, old["id"]))
            _touch(db, old["id"])
            row = _current(db, key)
    if (not row or row["state"] == "IDLE") and kind in ("turn.started", "turn.approval_required"):
        start(db, key, payload, seq=seq)
        row = _current(db, key)
    if not row or row["state"] not in ("RUNNING", "WAITING_APPROVAL"):
        return
    if turn_id and turn_id != row["turn_id"]:
        if row["turn_id"] or db.execute("SELECT 1 FROM task_receipts WHERE task_id=? AND turn_id=?",
                                       (row["id"], turn_id)).fetchone():
            return
        _bind_turn(db, row, turn_id)
        row = _current(db, key)
    if kind == "turn.approval_required":
        if request_id := _approval_id(payload):
            if request_id in json.loads(row["resolved_ids"]):
                return
            _approvals(db, row["id"], set(json.loads(row["approval_ids"])) | {request_id})
        if row["state"] == "RUNNING":
            transition(db, row["id"], "WAITING_APPROVAL")
    elif kind in _END_EVENTS:
        failed = kind != "turn.completed" or payload.get("status") in _FAILED
        if not failed and row["state"] == "WAITING_APPROVAL" and approving:
            pending_ids = json.loads(row["approval_ids"])
            if any(thread == key and (not pending_ids or rid in pending_ids) for thread, rid in approving):
                # Persist the frame now, but only a successful answer may complete the wait.
                return
        state = "ABORTED" if failed or row["state"] == "WAITING_APPROVAL" else "DONE"
        error = payload.get("message") or payload.get("error") or payload.get("code")
        transition(db, row["id"], state, error=error if failed and isinstance(error, str) else None)
    elif kind == "thread.updated":
        if resolved := _text(payload, "resolved_approval_id"):
            answer(db, key, resolved)
            row = _current(db, key)
        if turn_id:
            reconcile(db, row, payload)
        else:
            _metadata(db, row["id"], payload)
            _observe_pending(db, row, payload)


def pending(db, node_id=None):
    return [dict(row) for row in db.execute("""SELECT * FROM tasks WHERE state IN ('RUNNING','WAITING_APPROVAL')
                                               AND (? IS NULL OR node_id=?)""", (node_id, node_id))]


def _observe_pending(db, run, detail):
    ids = {_approval_id(item) for item in detail.get("pending_approvals") or ()
           if isinstance(item, dict) and (not run["turn_id"] or _turn_id(item) in (None, run["turn_id"]))}
    ids.difference_update(json.loads(run["resolved_ids"]))
    if not ids:
        return False
    # An unnamed prompt still means waiting, but has no ID to resolve.
    _approvals(db, run["id"], ids - {None})
    if run["state"] == "RUNNING":
        transition(db, run["id"], "WAITING_APPROVAL")
    return True


def reconcile(db, task, detail):
    """None means confirmed missing, never a transport error. A wait cannot complete via RUNNING."""
    run = db.execute("""SELECT id, state, turn_id, resolved_ids FROM tasks JOIN task_runs ON task_id=id
                        WHERE id=? AND state=? AND updated_at=?""",
                     (task["id"], task["state"], task["updated_at"])).fetchone()
    if not run:
        return
    waiting = task["state"] == "WAITING_APPROVAL"
    if detail is None:
        transition(db, task["id"], "ABORTED", error="thread_not_found")
        return
    _metadata(db, task["id"], detail)
    if _observe_pending(db, run, detail):
        return
    if detail.get("status") in _FAILED:
        transition(db, task["id"], "ABORTED")
    elif detail.get("running") is False or detail.get("status") in ("completed", "done"):
        transition(db, task["id"], "ABORTED" if waiting else "DONE")
