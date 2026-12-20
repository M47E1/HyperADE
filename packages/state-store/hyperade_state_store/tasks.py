"""Task transitions and projection of observations from the node protocol."""

import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import time

from .artifacts import strip_artifacts

EXECUTION_POLICIES = ("default", "read_only", "workspace_auto", "full_access")
POLICY_ENFORCEMENTS = ("enforced", "prompt_only", "unsupported")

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
_RECENT_WINDOW = ContextVar("task_recent_window", default=None)
logger = logging.getLogger(__name__)


class InvalidTransitionError(ValueError):
    pass


def _is_revoked_generation(db, key, node_generation):
    gen = "" if node_generation is None else node_generation
    if gen and db.execute("SELECT 1 FROM revoked_generations WHERE node_id=? AND node_generation=?",
                          (key[0], gen)).fetchone() is not None:
        return True
    return db.execute(f"SELECT 1 FROM tasks WHERE {_KEY} AND revoked=1 AND node_generation=?",
                      (*key, gen)).fetchone() is not None


def _drop_revoked(db, key, incoming_generation=""):
    if _is_revoked_generation(db, key, incoming_generation):
        return False
    stale = db.execute(f"SELECT id FROM tasks WHERE {_KEY} AND revoked=1", key).fetchone()
    if stale is not None:
        db.execute("DELETE FROM task_runs WHERE task_id=?", (stale["id"],))
        db.execute("DELETE FROM task_receipts WHERE task_id=?", (stale["id"],))
        db.execute("DELETE FROM tasks WHERE id=?", (stale["id"],))
    return True


def create(db, node_id, adapter_id, thread_id, node_generation=""):
    gen = "" if node_generation is None else node_generation
    if not _drop_revoked(db, (node_id, adapter_id, thread_id), gen):
        raise InvalidTransitionError("Cannot recreate task for revoked node generation")
    now = time()
    return db.execute(
        """INSERT INTO tasks(node_id, node_generation, adapter_id, thread_id, state, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'IDLE', ?, ?)""", (node_id, gen, adapter_id, thread_id, now, now)
    ).lastrowid


def bind_node_generation(db, node_id, node_generation):
    if node_generation:
        db.execute("UPDATE tasks SET node_generation=? WHERE node_id=? AND node_generation='' AND revoked=0",
                   (node_generation, node_id))


def revoke_node(db, node_id, node_generation="", *, include_legacy=True):
    if node_generation:
        db.execute("INSERT OR IGNORE INTO revoked_generations(node_id, node_generation) VALUES (?, ?)",
                   (node_id, node_generation))
    now = time()
    cond = "(node_generation=? OR node_generation='')" if include_legacy else "node_generation=?"
    rows = db.execute(f"""SELECT tasks.id, tasks.state, coalesce(started_at, created_at) AS started
                          FROM tasks LEFT JOIN task_runs ON task_id=tasks.id
                          WHERE node_id=? AND revoked=0 AND {cond}""",
                      (node_id, node_generation)).fetchall()
    for row in rows:
        if row["state"] in ("RUNNING", "WAITING_APPROVAL"):
            duration = max(0, round((now - row["started"]) * 1000))
            db.execute("""UPDATE tasks SET state='ABORTED', last_error='node_removed',
                          updated_at=max(updated_at+0.000001, ?), finished_at=?, duration_ms=?,
                          terminal_inferred=0, revoked=1 WHERE id=?""", (now, now, duration, row["id"]))
        else:
            db.execute("UPDATE tasks SET revoked=1, updated_at=max(updated_at+0.000001, ?) WHERE id=?",
                       (now, row["id"]))


def transition(db, task_id, state, *, new_turn=False, turn_id=None, started_seq=None, error=None,
               inferred=False, confirm_inferred=False):
    row = db.execute("""SELECT state, terminal_inferred, coalesce(started_at, created_at) AS started
                        FROM tasks LEFT JOIN task_runs ON task_id=id WHERE id=?""", (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    previous = row["state"]
    confirming = (confirm_inferred and previous == "DONE" and bool(row["terminal_inferred"])
                  and state in _TERMINAL and not inferred)
    if not confirming and (state not in _ALLOWED[previous] or previous in _TERMINAL and new_turn is not True):
        logger.warning("Invalid task transition %s -> %s (task %s)", previous, state, task_id)
        raise InvalidTransitionError(f"{previous} -> {state}")

    now = time()
    starting = not confirming and (previous == "IDLE" or previous in _TERMINAL)
    if starting:
        db.execute("UPDATE tasks SET execution_policy='default', policy_enforcement='prompt_only' WHERE id=?",
                   (task_id,))
        db.execute("""INSERT INTO task_runs(task_id, turn_id, started_at, started_seq) VALUES (?, ?, ?, ?)
                      ON CONFLICT(task_id) DO UPDATE SET turn_id=excluded.turn_id,
                      started_at=excluded.started_at, started_seq=excluded.started_seq,
                      approval_ids='[]', resolved_ids='[]'""",
                   (task_id, turn_id, now, started_seq))
    finished = duration = None
    if state in _TERMINAL:
        finished, duration = now, max(0, round((now - row["started"]) * 1000))
    next_inferred = 1 if state == "DONE" and inferred else 0
    db.execute("""UPDATE tasks SET state=?, updated_at=max(updated_at+0.000001, ?), finished_at=?, duration_ms=?,
                  last_error=?, turn_count=turn_count+?, terminal_inferred=? WHERE id=?""",
               (state, now, finished, duration, strip_artifacts(error) if error else error,
                starting, next_inferred, task_id))


def _bounded_limit(limit):
    if type(limit) is not int:
        raise ValueError("Expected an integer task limit")
    return max(1, min(limit, _RECENT_WINDOW.get() or 500))


@contextmanager
def recent_window(limit):
    """Cap the current projection even through a Hub that doesn't forward limit."""
    bounded = _bounded_limit(limit)
    token = _RECENT_WINDOW.set(bounded)
    try:
        yield bounded
    finally:
        _RECENT_WINDOW.reset(token)


def list_tasks(db, *, node_id=None, adapter_id=None, state=None, include_revoked=False, limit=None):
    if state is not None and state not in _ALLOWED:
        raise ValueError("Invalid task state")
    filters = {"node_id": node_id, "adapter_id": adapter_id, "state": state}
    where = [f"{k}=:{k}" for k, v in filters.items() if v is not None]
    if not include_revoked:
        where.append("revoked=0")
    sql = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(where) if where else "")
    sql += " ORDER BY updated_at DESC, id DESC"
    window = _RECENT_WINDOW.get() if limit is None else _bounded_limit(limit)
    if window is not None:
        sql += " LIMIT :limit"
        filters["limit"] = window
    return [dict(row) for row in db.execute(sql, filters)]


def _current(db, key, node_generation=None):
    gen = "" if node_generation is None else node_generation
    return db.execute("""SELECT tasks.*, turn_id, started_seq, approval_ids, resolved_ids FROM tasks
                         LEFT JOIN task_runs ON task_id=id WHERE node_id=? AND adapter_id=?
                         AND node_generation=? AND revoked=0 AND (thread_id=? OR initial_thread_id=?)""",
                      (*key[:2], gen, key[2], key[2])).fetchone()


def _other_live_generation(db, key, node_generation):
    gen = "" if node_generation is None else node_generation
    return db.execute(f"SELECT 1 FROM tasks WHERE {_KEY} AND revoked=0 AND node_generation!=?",
                      (*key, gen)).fetchone() is not None


def _text(payload, field):
    value = payload.get(field)
    return value if isinstance(value, str) and value else None


def _turn_id(payload):
    return _text(payload, "turn_id") or _text(payload, "turnId")


def _approval_id(payload):
    return _text(payload, "request_id") or _text(payload, "approval_id")


def _metadata(db, task_id, payload):
    fields = {k: strip_artifacts(v) for k in ("workspace_id", "worktree_branch", "title")
              if (v := _text(payload, k))}
    for field, allowed in (("execution_policy", EXECUTION_POLICIES), ("policy_enforcement", POLICY_ENFORCEMENTS)):
        if (value := payload.get(field)) in allowed:
            fields[field] = value
    if fields:
        columns = ", ".join(f"{key}=?" for key in fields)
        db.execute(f"UPDATE tasks SET {columns} WHERE id=?", (*fields.values(), task_id))


def _replay(db, key, since, *, completion_only=False, node_generation=None):
    if since is None:
        return
    gen = "" if node_generation is None else node_generation
    for seq, kind, raw in db.execute(f"""SELECT seq, type, payload_json FROM events
                                        WHERE seq>? AND {_KEY} AND node_generation=?
                                        AND type IN ('turn.started','turn.approval_required','thread.updated',
                                                     'turn.completed','turn.failed','turn.stopped')
                                        ORDER BY seq""", (since, *key, gen)):
        if not completion_only or kind == "turn.completed":
            observe(db, json.loads(raw), seq=seq, node_generation=gen)


def start(db, key, payload, *, explicit=False, since=None, seq=None, node_generation=None, live_instance=None):
    """SSE may beat the receipt. Only a distinct, accepted command can replace an existing turn."""
    gen = "" if node_generation is None else node_generation
    row = _current(db, key, gen)
    if not row and (_other_live_generation(db, key, gen) or _is_revoked_generation(db, key, gen)):
        return None
    turn_id = _turn_id(payload)
    if explicit:
        request_id = _text(payload, "request_id")
        raw_seq = payload.get("turn_seq")
        turn_seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else None
        instance_id = _text(payload, "node_instance_id") or ""
        if live_instance and instance_id and instance_id != live_instance:
            return None
        same_instance = bool(row and instance_id and row["node_instance_id"] == instance_id)
        if same_instance and turn_seq is not None and turn_seq > 0 and row["turn_seq"] > 0:
            if (turn_seq < row["turn_seq"]
                    or turn_seq == row["turn_seq"] and (not turn_id or not row["turn_id"] or turn_id != row["turn_id"])):
                return None
    task_id = row["id"] if row else create(db, *key, node_generation=gen)
    if not explicit:
        if not row or row["state"] == "IDLE":
            transition(db, task_id, "RUNNING", turn_id=turn_id, started_seq=seq)
            _metadata(db, task_id, payload)
        return task_id

    req_match = None if turn_id else request_id
    match_seq = turn_seq if not turn_id and not request_id else None
    # A new turn ID wins over a request ID reused after the node's cache expires.
    # Partition turn_id, request_id, and turn_seq dedup by node_instance_id (legacy '' only matches '').
    duplicate = db.execute("""SELECT 1 FROM task_receipts WHERE task_id=? AND node_instance_id=? AND
                              (turn_id=? OR request_id=? OR turn_seq=?)""",
                           (task_id, instance_id, turn_id, req_match, match_seq)).fetchone()
    if duplicate:
        return None  # Duplicate receipt: no new turn or prompt to project.
    same_inst_echo = row is not None and (
        (row["node_instance_id"] or "") == instance_id
        or not (row["node_instance_id"] or "") and bool(instance_id)
        and since is not None and (row["started_seq"] or 0) > since
    )
    if same_inst_echo and turn_id and row["turn_id"]:
        echo = turn_id == row["turn_id"]
    elif same_inst_echo and turn_seq is not None and row["turn_seq"] and turn_seq > row["turn_seq"]:
        echo = False
    else:
        echo = same_inst_echo and since is not None and (row["started_seq"] or 0) > since
    if echo:
        turn_id = turn_id or row["turn_id"]
        if turn_id and not row["turn_id"]:
            _bind_turn(db, row, turn_id)
    else:
        if row and row["turn_id"]:
            # Also remember turns seen only via SSE, so their late frames
            # cannot bind to a new receipt that omits its turn ID.
            db.execute("""INSERT OR IGNORE INTO task_receipts(task_id, turn_count, turn_id, node_instance_id)
                          VALUES (?, ?, ?, ?)""",
                       (task_id, row["turn_count"], row["turn_id"], row["node_instance_id"] or ""))
        if row and row["state"] in ("RUNNING", "WAITING_APPROVAL"):
            transition(db, task_id, "ABORTED")
        transition(db, task_id, "RUNNING", new_turn=True, turn_id=turn_id, started_seq=since)
    if instance_id and (not row or row["node_instance_id"] != instance_id
                        or turn_seq is not None and turn_seq >= row["turn_seq"]):
        db.execute("UPDATE tasks SET turn_seq=?, node_instance_id=? WHERE id=?",
                   (turn_seq or 0, instance_id, task_id))
    db.execute("""INSERT OR IGNORE INTO task_receipts(
                      task_id, turn_count, request_id, turn_id, turn_seq, node_instance_id)
                  SELECT id, turn_count, ?, ?, ?, ? FROM tasks WHERE id=?""",
               (request_id, turn_id, turn_seq, instance_id, task_id))
    # Match the node's bounded idempotency ledger.
    db.execute("""DELETE FROM task_receipts WHERE task_id=? AND turn_count <=
                  (SELECT turn_count-512 FROM tasks WHERE id=?)""", (task_id, task_id))
    if not echo:
        _replay(db, key, since, node_generation=node_generation)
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


def answer(db, key, request_id, decision=None, *, since=None, node_generation=None):
    """Only confirmed answers resolve a prompt. Declining a tool is not stopping a turn."""
    row = _current(db, key, node_generation)
    if not row or row["state"] == "IDLE":
        if start(db, key, {}, node_generation=node_generation) is None:
            return
        row = _current(db, key, node_generation)
    if not row or row["state"] in _TERMINAL:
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
    _replay(db, key, since, completion_only=True, node_generation=node_generation)


def observe(db, event, *, seq=None, approving=(), node_generation=None):
    kind = event["type"]
    if kind not in _TASK_EVENTS:
        return
    key = tuple(event.get(k) for k in ("node_id", "adapter_id", "thread_id"))
    if not all(key):
        return
    payload = event.get("payload", {})
    turn_id = _turn_id(payload)
    gen = "" if node_generation is None else node_generation
    row = _current(db, key, gen)
    ev_inst = _text(payload, "node_instance_id") or ""
    initial = _text(payload, "initial_thread_id")
    if not row and kind == "thread.updated" and initial and initial != key[2] and not _other_live_generation(db, key, gen):
        old = _current(db, (*key[:2], initial), gen)
        old_inst = (old["node_instance_id"] or "") if old else ""
        if old and (not ev_inst or not old_inst or ev_inst == old_inst) and (not turn_id or not old["turn_id"] or old["turn_id"] == turn_id):
            if _is_revoked_generation(db, key, gen) or not _drop_revoked(db, key, gen):
                return
            db.execute("UPDATE tasks SET thread_id=? WHERE id=?", (key[2], old["id"]))
            db.execute("UPDATE task_runs SET initial_thread_id=? WHERE task_id=?", (initial, old["id"]))
            _touch(db, old["id"])
            row = _current(db, key, gen)
    if (not row or row["state"] == "IDLE") and kind in ("turn.started", "turn.approval_required"):
        start(db, key, payload, seq=seq, node_generation=node_generation)
        row = _current(db, key, node_generation)
    if not row:
        return
    row_inst = row["node_instance_id"] or ""
    if ev_inst and row_inst and ev_inst != row_inst:
        return
    if row["state"] == "DONE" and row["terminal_inferred"] and kind in _END_EVENTS:
        if turn_id and row["turn_id"] and turn_id == row["turn_id"]:
            failed = kind != "turn.completed" or payload.get("status") in _FAILED
            state = "ABORTED" if failed else "DONE"
            error = payload.get("message") or payload.get("error") or payload.get("code")
            transition(db, row["id"], state, error=error if failed and isinstance(error, str) else None,
                       confirm_inferred=True)
        return
    if row["state"] not in ("RUNNING", "WAITING_APPROVAL"):
        return
    if not row["turn_id"] and row_inst and not ev_inst and seq is not None and row["started_seq"] is not None and seq <= row["started_seq"]:
        return
    if turn_id and turn_id != row["turn_id"]:
        if row["turn_id"] or db.execute(
                "SELECT 1 FROM task_receipts WHERE task_id=? AND node_instance_id=? AND turn_id=?",
                (row["id"], row_inst, turn_id)).fetchone():
            return
        if row_inst and not ev_inst:
            if seq is not None and row["started_seq"] is not None and seq <= row["started_seq"]:
                return
            if db.execute(
                    "SELECT 1 FROM task_receipts WHERE task_id=? AND node_instance_id!=? AND turn_id=?",
                    (row["id"], row_inst, turn_id)).fetchone():
                return
        _bind_turn(db, row, turn_id)
        row = _current(db, key, node_generation)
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
            answer(db, key, resolved, node_generation=node_generation)
            row = _current(db, key, node_generation)
        if turn_id:
            reconcile(db, row, payload)
        else:
            _metadata(db, row["id"], payload)
            _observe_pending(db, row, payload)


def pending(db, node_id=None, node_generation=None):
    return [dict(row) for row in db.execute("""SELECT * FROM tasks WHERE revoked=0
                                               AND state IN ('RUNNING','WAITING_APPROVAL')
                                               AND (? IS NULL OR node_id=?)
                                               AND (? IS NULL OR node_generation=?)""",
                                            (node_id, node_id, node_generation, node_generation))]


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
    generation = task["node_generation"] if "node_generation" in task.keys() else ""
    run = db.execute("""SELECT id, state, turn_id, resolved_ids FROM tasks JOIN task_runs ON task_id=id
                        WHERE id=? AND state=? AND updated_at=? AND revoked=0 AND node_generation=?""",
                     (task["id"], task["state"], task["updated_at"], generation)).fetchone()
    if not run:
        return
    waiting = task["state"] == "WAITING_APPROVAL"
    if detail is None:
        transition(db, task["id"], "ABORTED", error="thread_not_found")
        return
    detail_turn = _turn_id(detail)
    if run["turn_id"] and detail_turn and detail_turn != run["turn_id"]:
        return
    _metadata(db, task["id"], detail)
    if _observe_pending(db, run, detail):
        return
    status = detail.get("status")
    if status in _FAILED:
        error = detail.get("message") or detail.get("error") or detail.get("code")
        transition(db, task["id"], "ABORTED", error=error if isinstance(error, str) else None)
    elif detail.get("running") is False or status in ("completed", "done"):
        confirmed = status in ("completed", "done") and (not run["turn_id"] or detail_turn == run["turn_id"])
        transition(db, task["id"], "ABORTED" if waiting else "DONE", inferred=not waiting and not confirmed)
