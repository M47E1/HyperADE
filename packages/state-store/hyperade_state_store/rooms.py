"""Room ledger. Callers own commit/rollback via StateStore.transaction().

Return JSON-ready records: is_starter is a boolean and needs is an array.
All identities, dependencies and replies are resolved within the given room.
"""

from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from itertools import count
import json
import re
import secrets
import sqlite3
from sys import float_info
from time import time

from . import inbox
from .artifacts import strip_artifacts
from .tasks import EXECUTION_POLICIES, POLICY_ENFORCEMENTS

NICKNAMES = (
    "atlas", "beacon", "cedar", "delta", "ember", "flint", "grove", "harbor", "iris",
    "jasper", "keel", "lumen", "moss", "nova", "opal", "pine", "quartz", "ridge",
    "slate", "tide", "umber", "vale", "wren", "xenon", "yarrow", "zephyr",
)
PERMISSION_TIERS = ("read_only", "plan", "ask", "auto_edit", "full_access")
ALWAYS_ASK_TOOLS = frozenset({"ExitPlanMode", "AskUserQuestion"})
MAX_SNAPSHOT_BYTES = 256 * 1024
_STREAM_EVENTS = ("turn.delta", "turn.completed", "turn.failed", "turn.stopped")
TASK_STATUSES = ("open", "doing", "need", "done", "cancelled")
SEAT_MESSAGE_KINDS = frozenset({"peer", "question", "answer", "review"})
HOST_MESSAGE_KINDS = frozenset({"user", "system"})
MESSAGE_KINDS = SEAT_MESSAGE_KINDS | HOST_MESSAGE_KINDS
_ID = re.compile(r"[a-z0-9_-]+")
_NODE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_NICKNAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_UNCHANGED = object()


class RoomError(Exception):
    status, code = 400, "invalid_request"

    def __init__(self, message=None):
        super().__init__(message or self.code)


class RoomNotFound(RoomError):
    status, code = 404, "room_not_found"


class SeatNotFound(RoomError):
    status, code = 404, "seat_not_found"


class TaskNotFound(RoomError):
    status, code = 404, "task_not_found"


class MessageNotFound(RoomError):
    status, code = 404, "message_not_found"


class RoomArchived(RoomError):
    status, code = 409, "room_archived"


class RoomDeleted(RoomError):
    status, code = 410, "room_deleted"


class RoomPaused(RoomError):
    status, code = 409, "room_paused"


class FullAccessLocalOnly(RoomError):
    status, code = 403, "full_access_local_only"


class StaleEpoch(RoomError):
    status, code = 409, "stale_epoch"


class CyclicDependency(RoomError):
    status, code = 400, "cyclic_dependency"


class DuplicateReviewTask(RoomError):
    status, code = 409, "review_task_exists"


class UnmetDependencies(RoomError):
    status, code = 409, "unmet_dependencies"


class InvalidRoomInput(RoomError):
    status, code = 400, "invalid_request"


def require_permission_allowed(tier, *, is_local_embedded=False, is_loopback_owner=False):
    """Facts must be supplied by the Hub for the current target and request, never by a client."""
    if tier not in PERMISSION_TIERS:
        raise InvalidRoomInput("Invalid permission tier")
    if tier == "full_access" and not (is_local_embedded is True and is_loopback_owner is True):
        raise FullAccessLocalOnly()


def permission_enforcement(adapter_capabilities_or_id, tier):
    """Only verified local, tier-specific enforcement counts. IDs and approvals alone prove nothing."""
    meta = adapter_capabilities_or_id
    if not isinstance(meta, dict) or tier not in PERMISSION_TIERS:
        return "prompt_only"
    caps = meta.get("capabilities", meta)
    if (not isinstance(caps, dict) or meta.get("skip_permissions") or caps.get("skip_permissions")
            or meta.get("is_remote") or meta.get("is_local_embedded") is False
            or (meta.get("id", meta.get("adapter_id")) == "agy-acp" and caps.get("approvals") is False)):
        return "prompt_only"
    support = meta.get("policy_support", caps.get("policy_support", _UNCHANGED))
    if support is not _UNCHANGED:
        if not isinstance(support, dict):
            return "prompt_only"
        policy = {"plan": "read_only", "auto_edit": "workspace_auto", "ask": "default"}.get(tier, tier)
        level = support.get(tier, support.get(policy))
        return level if level in POLICY_ENFORCEMENTS else "prompt_only"
    if meta.get(f"{tier}_mode") == "enforced" or caps.get(f"{tier}_enforced") is True:
        return "enforced"
    return "prompt_only"


def _now(value):
    if value is None:
        return time()
    if type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
        raise InvalidRoomInput("Invalid timestamp")
    return float(value)


def _bounded(value, field):
    if type(value) is not int or not 1 <= value <= 200:
        raise InvalidRoomInput(f"Invalid {field}")
    return value


def _identity(value, pattern=None):
    if (not isinstance(value, str) or not value.strip() or _CONTROL.search(value)
            or _SURROGATE.search(value) or (pattern and not pattern.fullmatch(value))
            or strip_artifacts(value) != value):
        raise InvalidRoomInput("Invalid identifier")
    return value


def _optional_id(value):
    return None if value is None else _identity(value)


def _text(value):
    if not isinstance(value, str) or _SURROGATE.search(value):
        raise InvalidRoomInput("Invalid text")
    return strip_artifacts(value)


def _title(value):
    clean = _text(value)
    if not clean.strip() or len(value) > 200 or _CONTROL.search(value):
        raise InvalidRoomInput("Invalid title")
    return clean


def _check_epoch(row, expected, *, required=False):
    if required or expected is not None:
        if type(expected) is not int or row["epoch"] != expected:
            raise StaleEpoch()


def _begin_write(db):
    # sqlite3's context manager alone does not begin a transaction on SELECT.
    # Take the writer lock before reading status, epochs, names or dependencies.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")


def get_room(db, room_id):
    row = db.execute("SELECT * FROM rooms WHERE id=?", (_identity(room_id, _ID),)).fetchone()
    if row is None:
        raise RoomNotFound()
    return dict(row)


def _write_room(db, room_id, *, active=False, deleting=False):
    _begin_write(db)
    room = get_room(db, room_id)
    if room["status"] == "deleted":
        raise RoomDeleted()
    if room["status"] == "archived" and not deleting:
        raise RoomArchived()
    if active and room["status"] == "paused":
        raise RoomPaused()
    return room


def _touch_room(db, room_id, now):
    db.execute("UPDATE rooms SET updated_at=? WHERE id=?", (now, room_id))


def create_room(db, title, mode, *, max_turns=60, room_id=None, now=None):
    _begin_write(db)
    room_id = secrets.token_hex(12) if room_id is None else _identity(room_id, _ID)
    existing = db.execute("SELECT status FROM rooms WHERE id=?", (room_id,)).fetchone()
    if existing:
        if existing[0] == "deleted":
            raise RoomDeleted()
        if existing[0] == "archived":
            raise RoomArchived()
        raise InvalidRoomInput("Room ID already in use")
    if mode not in ("divide", "independent"):
        raise InvalidRoomInput("Invalid room mode")
    now = _now(now)
    db.execute("""INSERT INTO rooms(id, title, mode, max_turns, created_at, updated_at)
                  VALUES (?, ?, ?, ?, ?, ?)""",
               (room_id, _title(title), mode, _bounded(max_turns, "max_turns"), now, now))
    return get_room(db, room_id)


def list_rooms(db, *, status="active", limit=50):
    if status not in ("active", "paused", "archived", "deleted", "all"):
        raise InvalidRoomInput("Invalid room status")
    rows = db.execute("""SELECT * FROM rooms WHERE ?='all' OR status=?
                         ORDER BY updated_at DESC, id DESC LIMIT ?""", (status, status, _bounded(limit, "limit")))
    return [dict(row) for row in rows]


def _cancel_decisions(db, room_id, cancelled_decision_ids, *, seat_id=None, reason="room_state_changed"):
    # Preserve the public room/seat records; the Hub drains this list only after commit.
    ids = inbox.cancel_room_decisions(db, room_id, seat_id=seat_id, reason=reason)
    if cancelled_decision_ids is not None:
        cancelled_decision_ids.extend(ids)


def room_archive(db, room_id, *, expected_room_epoch=None, now=None, cancelled_decision_ids=None):
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch)
    db.execute("UPDATE rooms SET status='archived', epoch=epoch+1, updated_at=? WHERE id=?", (_now(now), room_id))
    _cancel_decisions(db, room_id, cancelled_decision_ids)
    return get_room(db, room_id)


def room_delete(db, room_id, *, now=None, cancelled_decision_ids=None):
    _write_room(db, room_id, deleting=True)
    now = _now(now)
    db.execute("UPDATE rooms SET status='deleted', deleted_at=?, updated_at=?, epoch=epoch+1 WHERE id=?",
               (now, now, room_id))
    _cancel_decisions(db, room_id, cancelled_decision_ids)
    return get_room(db, room_id)


def purge_archived_rooms(db, *, older_than_seconds=30 * 86400, now=None):
    """Purge by archive time, never by creation time or the age of a tombstone."""
    if type(older_than_seconds) not in (int, float) or not 0 <= older_than_seconds <= float_info.max:
        raise InvalidRoomInput("Invalid retention interval")
    _begin_write(db)
    return db.execute("DELETE FROM rooms WHERE status='archived' AND updated_at<=?",
                      (_now(now) - older_than_seconds,)).rowcount


def _nickname(db, room_id, nickname):
    bases = NICKNAMES if nickname is None else (_identity(nickname, _NICKNAME),)
    used = {row[0] for row in db.execute("SELECT nickname FROM room_seats WHERE room_id=?", (room_id,))}
    for number in count(1):
        suffix = "" if number == 1 else f"-{number}"
        for base in bases:
            candidate = base[:32 - len(suffix)] + suffix
            if candidate not in used:
                return candidate


def _seat(row):
    return dict(row, is_starter=bool(row["is_starter"]))


def get_seat(db, room_id, seat_id):
    row = db.execute("SELECT * FROM room_seats WHERE room_id=? AND id=?",
                     (_identity(room_id, _ID), _identity(seat_id, _ID))).fetchone()
    if row is None:
        raise SeatNotFound()
    return _seat(row)


def list_seats(db, room_id):
    get_room(db, room_id)
    return [_seat(row) for row in db.execute("SELECT * FROM room_seats WHERE room_id=? ORDER BY rowid", (room_id,))]


def _seat_policy(policy, enforcement, local, owner):
    if policy is not None and policy not in EXECUTION_POLICIES:
        raise InvalidRoomInput("Invalid execution policy")
    if enforcement is not None and enforcement not in POLICY_ENFORCEMENTS:
        raise InvalidRoomInput("Invalid policy enforcement")
    if policy == "full_access":
        require_permission_allowed(policy, is_local_embedded=local, is_loopback_owner=owner)
    return dict(execution_policy=policy or "default", policy_enforcement=enforcement or "prompt_only")


def add_seat(db, room_id, *, node_id, adapter_id, workspace_id, nickname=None, permission_tier="ask",
             execution_policy=None, policy_enforcement=None,
             is_starter=False, thread_id=None, now=None, is_local_embedded=False, is_loopback_owner=False):
    _write_room(db, room_id)
    require_permission_allowed(permission_tier, is_local_embedded=is_local_embedded, is_loopback_owner=is_loopback_owner)
    if type(is_starter) is not bool:
        raise InvalidRoomInput("Invalid starter flag")
    audit = _seat_policy(execution_policy, policy_enforcement, is_local_embedded, is_loopback_owner)
    now = _now(now)
    seat_id = secrets.token_hex(12)
    db.execute("""INSERT INTO room_seats(id, room_id, nickname, node_id, adapter_id, workspace_id,
                    permission_tier, is_starter, thread_id, last_activity_at, execution_policy, policy_enforcement)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
               (seat_id, room_id, _nickname(db, room_id, nickname), _identity(node_id, _NODE_ID),
                _identity(adapter_id, _NODE_ID), _identity(workspace_id), permission_tier, is_starter,
                _optional_id(thread_id), now, audit["execution_policy"], audit["policy_enforcement"]))
    db.execute("UPDATE rooms SET lead_seat_id=coalesce(lead_seat_id, ?), updated_at=? WHERE id=?",
               (seat_id, now, room_id))
    return get_seat(db, room_id, seat_id)


def _write_seat(db, room_id, seat_id, expected_seat_epoch, *, expected_room_epoch=None, starting=False):
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch)
    seat = get_seat(db, room_id, seat_id)
    _check_epoch(seat, expected_seat_epoch)
    if seat["status"] == "removed":
        raise SeatNotFound()
    if starting and room["status"] == "paused":
        raise RoomPaused()
    return seat


def _change_seat(db, seat, now, **fields):
    # Only internal keyword literals determine columns; values are always bound.
    now = _now(now)
    room_id, seat_id = seat["room_id"], seat["id"]
    fields["last_activity_at"] = now
    columns = ", ".join(f"{key}=?" for key in fields)
    db.execute(f"UPDATE room_seats SET {columns} WHERE room_id=? AND id=?", (*fields.values(), room_id, seat_id))
    if ("epoch" in fields or fields.get("status") == "dormant"
            or fields.get("thread_id", seat["thread_id"]) != seat["thread_id"]):
        db.execute("DELETE FROM room_stream_snapshots WHERE room_id=? AND seat_id=?", (room_id, seat_id))
    _touch_room(db, room_id, now)
    return get_seat(db, room_id, seat_id)


def seat_dormant(db, room_id, seat_id, *, expected_seat_epoch=None, now=None):
    seat = _write_seat(db, room_id, seat_id, expected_seat_epoch)
    return _change_seat(db, seat, now, status="dormant")


def seat_wake(db, room_id, seat_id, *, now=None, is_local_embedded=False, is_loopback_owner=False):
    seat = _write_seat(db, room_id, seat_id, None)
    require_permission_allowed(seat["permission_tier"], is_local_embedded=is_local_embedded,
                               is_loopback_owner=is_loopback_owner)
    if seat["status"] != "dormant":
        raise InvalidRoomInput("Seat is not dormant")
    return _change_seat(db, seat, now, status="idle")


def _release_work(db, room_id, seat_id, now):
    db.execute("""UPDATE room_tasks SET status='open', owner_seat_id=NULL, epoch=epoch+1, updated_at=?
                  WHERE room_id=? AND owner_seat_id=? AND status='doing'""",
               (now, room_id, seat_id))


def _retire_binding(db, seat, now, cancelled_decision_ids, **fields):
    """Invalidate old callbacks and release only work still in flight."""
    updated = _change_seat(db, seat, now, epoch=seat["epoch"] + 1, **fields)
    _release_work(db, seat["room_id"], seat["id"], updated["last_activity_at"])
    _cancel_decisions(db, seat["room_id"], cancelled_decision_ids, seat_id=seat["id"])
    return updated


def revoke_node(db, node_id) -> list[str]:
    """Retire the old node's bindings before its ID can be reused, without touching replay."""
    _begin_write(db)
    db.execute("""DELETE FROM room_stream_snapshots WHERE seat_id IN
                  (SELECT id FROM room_seats WHERE node_id=?)""", (node_id,))
    now = time()
    cancelled = []
    for room_id, seat_id, task, branch in db.execute(
            """SELECT room_id, id, worktree_task_id, worktree_branch FROM room_seats
               WHERE node_id=? AND status!='removed'""", (node_id,)):
        _release_work(db, room_id, seat_id, now)
        _cancel_decisions(db, room_id, cancelled, seat_id=seat_id, reason="node_removed")
        if task or branch:
            # Never copy a remote path or arbitrary branch text into the ledger. Include archives
            # without changing their retention clock; tombstones remain closed.
            label = task if task and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", task) else "N/A"
            ref = branch if branch == "hyperade/" + label else "N/A"
            note = f"Node revoked. Manual worktree cleanup required: task {label}, branch {ref}."
            db.execute("""INSERT INTO room_messages(room_id, root_id, room_epoch, kind, head_line, body,
                                                     char_len, created_at)
                          SELECT id, ?, epoch, 'system', ?, ?, ?, ? FROM rooms WHERE id=? AND status!='deleted'""",
                       ("revoke:" + seat_id, note, note, len(note), now, room_id))
    db.execute("""UPDATE room_seats SET thread_id=NULL, status='dormant', epoch=epoch+1, last_activity_at=?,
                  worktree_task_id=NULL, worktree_branch=NULL
                  WHERE node_id=? AND status!='removed'""", (now, node_id))
    return cancelled


def seat_remove(db, room_id, seat_id, *, expected_seat_epoch=None, now=None, cancelled_decision_ids=None):
    seat = _write_seat(db, room_id, seat_id, expected_seat_epoch)
    removed = _retire_binding(db, seat, now, cancelled_decision_ids, status="removed")
    db.execute("""UPDATE rooms SET lead_seat_id=(
                    SELECT id FROM room_seats WHERE room_id=? AND status!='removed'
                    ORDER BY status='dormant', rowid LIMIT 1)
                  WHERE id=? AND lead_seat_id=?""", (room_id, room_id, seat_id))
    return removed


def seat_rebind(db, room_id, seat_id, *, node_id, adapter_id, workspace_id, thread_id=None,
                worktree_branch=None, worktree_task_id=None, expected_seat_epoch=None, now=None,
                execution_policy=None, policy_enforcement=None,
                permission_tier=None, is_local_embedded=False, is_loopback_owner=False, cancelled_decision_ids=None):
    """Check both the old privilege and the requested tier against the destination; never inherit either."""
    seat = _write_seat(db, room_id, seat_id, expected_seat_epoch)
    for tier in (seat["permission_tier"], permission_tier):
        if tier is not None:
            require_permission_allowed(tier, is_local_embedded=is_local_embedded, is_loopback_owner=is_loopback_owner)
    if execution_policy == "full_access":
        raise InvalidRoomInput("Rebinding resets the permission tier to ask")
    if execution_policy is None:
        policy_enforcement = None
    return _retire_binding(
        db, seat, now, cancelled_decision_ids,
        node_id=_identity(node_id, _NODE_ID), adapter_id=_identity(adapter_id, _NODE_ID),
        workspace_id=_identity(workspace_id), thread_id=_optional_id(thread_id),
        worktree_branch=_optional_id(worktree_branch), worktree_task_id=_optional_id(worktree_task_id),
        permission_tier="ask", status="dormant" if seat["status"] == "dormant" else "idle",
        **_seat_policy(execution_policy, policy_enforcement, is_local_embedded, is_loopback_owner),
    )


def seat_afresh(db, room_id, seat_id, *, expected_seat_epoch=None, now=None,
                is_local_embedded=False, is_loopback_owner=False):
    seat = _write_seat(db, room_id, seat_id, expected_seat_epoch)
    require_permission_allowed(seat["permission_tier"], is_local_embedded=is_local_embedded,
                               is_loopback_owner=is_loopback_owner)
    return _change_seat(db, seat, now, thread_id=None)


def seat_set_permission(db, room_id, seat_id, permission_tier, *, expected_seat_epoch=None, now=None,
                        execution_policy=None, policy_enforcement=None,
                        is_local_embedded=False, is_loopback_owner=False):
    seat = _write_seat(db, room_id, seat_id, expected_seat_epoch)
    require_permission_allowed(permission_tier, is_local_embedded=is_local_embedded, is_loopback_owner=is_loopback_owner)
    return _change_seat(db, seat, now, permission_tier=permission_tier,
                        **_seat_policy(execution_policy, policy_enforcement, is_local_embedded, is_loopback_owner))


def seat_touch_activity(db, room_id, seat_id, *, status=_UNCHANGED, thread_id=_UNCHANGED,
                        worktree_branch=_UNCHANGED, worktree_task_id=_UNCHANGED,
                        execution_policy=None, policy_enforcement=None,
                        expected_seat_epoch=None, now=None, expected_room_epoch=None,
                        is_local_embedded=False, is_loopback_owner=False):
    """Omitted binding fields survive a heartbeat; explicit None clears them."""
    seat = _write_seat(db, room_id, seat_id, expected_seat_epoch, expected_room_epoch=expected_room_epoch,
                       starting=status == "busy")
    if seat["status"] == "dormant":
        raise StaleEpoch()
    fields = {}
    if execution_policy is not None:
        fields.update(_seat_policy(execution_policy, policy_enforcement, is_local_embedded, is_loopback_owner))
    if status is not _UNCHANGED:
        if status not in ("idle", "busy", "waiting"):
            raise InvalidRoomInput("Invalid activity status")
        fields["status"] = status
    for field, value in (("thread_id", thread_id), ("worktree_branch", worktree_branch),
                         ("worktree_task_id", worktree_task_id)):
        if value is not _UNCHANGED:
            fields[field] = _optional_id(value)
    if status == "busy" or any(fields[k] != seat[k] for k in fields if k != "status"):
        require_permission_allowed(seat["permission_tier"], is_local_embedded=is_local_embedded,
                                   is_loopback_owner=is_loopback_owner)
    return _change_seat(db, seat, now, **fields)


def seat_set_status(db, room_id, seat_id, status, *, thread_id=_UNCHANGED, worktree_branch=_UNCHANGED,
                    execution_policy=None, policy_enforcement=None,
                    worktree_task_id=_UNCHANGED, expected_seat_epoch=None, now=None, expected_room_epoch=None,
                    is_local_embedded=False, is_loopback_owner=False):
    return seat_touch_activity(db, room_id, seat_id, status=status, thread_id=thread_id, worktree_branch=worktree_branch,
                               execution_policy=execution_policy, policy_enforcement=policy_enforcement,
                               worktree_task_id=worktree_task_id, expected_seat_epoch=expected_seat_epoch, now=now,
                               expected_room_epoch=expected_room_epoch, is_local_embedded=is_local_embedded,
                               is_loopback_owner=is_loopback_owner)


def _work_binding(db, room_id, seat_id, expected_room_epoch, expected_seat_epoch):
    """A worker must present the full room and seat binding, not a partial guard."""
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch, required=room["status"] == "active")
    if room["status"] == "paused":
        raise RoomPaused()
    if seat_id is None:
        raise InvalidRoomInput("Missing seat ID")
    seat = get_seat(db, room_id, seat_id)
    _check_epoch(seat, expected_seat_epoch, required=True)
    if seat["status"] in ("removed", "dormant"):
        raise StaleEpoch()
    return room, seat


def assert_seat_dispatch_allowed(db, room_id, seat_id, *, expected_room_epoch, expected_seat_epoch,
                                 is_local_embedded=False, is_loopback_owner=False):
    """Read the live binding under the writer lock on every dispatch, including recovery."""
    _, seat = _work_binding(db, room_id, seat_id, expected_room_epoch, expected_seat_epoch)
    require_permission_allowed(seat["permission_tier"], is_local_embedded=is_local_embedded,
                               is_loopback_owner=is_loopback_owner)
    return seat


def record_tool_decision(db, room_id, seat_id, tool_name, *, request_id, expected_room_epoch,
                         expected_seat_epoch, summary=None, options=None, filtered=False, extra_redact=None,
                         turn_request_id=None, kind=None):
    """Gate ALWAYS_ASK_TOOLS before any tier policy. A decision row is not permission to run."""
    room, seat = _work_binding(db, room_id, seat_id, expected_room_epoch, expected_seat_epoch)
    if turn_request_id is None:
        if not isinstance(tool_name, str) or tool_name not in ALWAYS_ASK_TOOLS:
            raise InvalidRoomInput("Not a mandatory human decision")
        kind = "question" if tool_name == "AskUserQuestion" else "approval"
    elif kind not in ("question", "approval"):
        raise InvalidRoomInput("Not a mandatory human decision")
    # Native SSE and detail can describe the same prompt differently. Scope it to the
    # original dispatch, not a mutable display title or a reusable adapter request ID.
    scope = tool_name if turn_request_id is None else _identity(turn_request_id)
    digest = sha256(json.dumps([scope, _identity(request_id)], separators=(",", ":")).encode("utf-8")).hexdigest()
    if filtered:
        summary, options = "[redacted]", None
    row, created = inbox.upsert_pending(
        db, source="room", kind=kind,
        node_id=seat["node_id"], adapter_id=seat["adapter_id"],
        thread_id=seat["thread_id"] or f"room:{room_id}:{seat_id}", epoch=room["epoch"],
        request_id=f"rm:{room_id}:{seat_id}:{expected_seat_epoch}:{digest}",
        title=tool_name, summary=_text(summary) if summary is not None else None,
        options=options, filtered=filtered, extra_redact=extra_redact,
    )
    if filtered and not created and row is not None and row["status"] == "pending":
        db.execute(
            "UPDATE decision_items SET filtered=1, title=?, summary='[redacted]', options_json='[]' "
            "WHERE id=? AND status='pending'",
            (tool_name, row["id"]),
        )
        row = inbox.get_item(db, row["id"])
    return row, created


def _room_event(room, kind, **fields):
    return {"type": kind, "payload": {"room_id": room["id"], "epoch": room["epoch"], **fields}}


def _pause(db, room_id, now, cancelled_decision_ids):
    db.execute("UPDATE rooms SET status='paused', epoch=epoch+1, updated_at=? WHERE id=?", (now, room_id))
    # The old epoch's terminal callbacks may never arrive after a stop.
    db.execute("DELETE FROM room_stream_snapshots WHERE room_id=?", (room_id,))
    _cancel_decisions(db, room_id, cancelled_decision_ids)
    return get_room(db, room_id)


def reserve_unassisted_turn(db, room_id, *, expected_room_epoch, cancelled_decision_ids=None):
    """Consume a slot before dispatch. Only the first over-budget caller pauses the room."""
    _begin_write(db)
    epoch = expected_room_epoch
    if type(epoch) is not int or not 1 <= epoch < 2**63:
        epoch = None  # Never let SQLite coerce True or a numeric string to a matching epoch.
    changed = db.execute("""UPDATE rooms SET unassisted_turns=unassisted_turns+1
                            WHERE id=? AND status='active' AND epoch=? AND unassisted_turns<max_turns""",
                         (_identity(room_id, _ID), epoch))
    if changed.rowcount == 1:
        return {"reserved": True, "paused_now": False, "room": get_room(db, room_id)}
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch, required=True)
    if room["status"] == "paused":
        return {"reserved": False, "paused_now": False, "room": room, "event": None}
    now = time()
    room = _pause(db, room_id, now, cancelled_decision_ids)
    msg = append_message(db, room_id, root_id=f"pause:{room['epoch']}", kind="system",
                         body=f"Auto-paused: reached max_turns ({room['max_turns']}) without user input.",
                         expected_room_epoch=room["epoch"], now=now)
    return {"reserved": False, "paused_now": True, "room": room, "system_message": msg,
            "event": _room_event(room, "room.paused", reason="max_turns")}


def reset_unassisted_turns(db, room_id, *, expected_room_epoch=None, now=None):
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch)
    db.execute("UPDATE rooms SET unassisted_turns=0, updated_at=? WHERE id=?", (_now(now), room_id))
    return get_room(db, room_id)


def resume_room(db, room_id, *, reset_turns=True, expected_room_epoch=None, now=None,
                is_local_embedded=False, is_loopback_owner=False):
    """The Hub must attest to the full-access target again; two distinct nodes cannot both be local."""
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch)
    if room["status"] != "paused" or type(reset_turns) is not bool:
        raise InvalidRoomInput("Expected a paused room and boolean reset_turns")
    nodes = db.execute("""SELECT DISTINCT node_id FROM room_seats WHERE room_id=?
                          AND status!='removed' AND permission_tier='full_access'""", (room_id,)).fetchall()
    if nodes:
        require_permission_allowed("full_access", is_local_embedded=len(nodes) == 1 and is_local_embedded,
                                   is_loopback_owner=is_loopback_owner)
    db.execute("""UPDATE rooms SET status='active', epoch=epoch+1, unassisted_turns=?, updated_at=?
                  WHERE id=?""", (0 if reset_turns else room["unassisted_turns"], _now(now), room_id))
    return get_room(db, room_id)


def stop_seat(db, room_id, seat_id, *, pause_room=True, expected_room_epoch=None, now=None,
              cancelled_decision_ids=None):
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch)
    if type(pause_room) is not bool:
        raise InvalidRoomInput("Invalid pause flag")
    seat = _write_seat(db, room_id, seat_id, None)
    now = _now(now)
    seat = _change_seat(db, seat, now, epoch=seat["epoch"] + 1,
                        status="idle" if seat["status"] == "busy" else seat["status"])
    events = []
    if pause_room:
        room = _pause(db, room_id, now, cancelled_decision_ids)
        events.append(_room_event(room, "room.paused", reason="seat_stopped", seat_id=seat_id))
    else:
        _cancel_decisions(db, room_id, cancelled_decision_ids, seat_id=seat_id)
        room = get_room(db, room_id)
    events.append(_room_event(room, "room.updated", seat_id=seat_id))
    return {"room": room, "seat": seat, "events": events}


def _task(row):
    result = dict(row)
    result["needs"] = json.loads(result.pop("needs_json"))
    return result


def get_task(db, room_id, task_id):
    row = db.execute("SELECT * FROM room_tasks WHERE room_id=? AND id=?",
                     (_identity(room_id, _ID), _identity(task_id, _ID))).fetchone()
    if row is None:
        raise TaskNotFound()
    return _task(row)


def list_tasks(db, room_id, *, status=None):
    get_room(db, room_id)
    if status is None:
        rows = db.execute("SELECT * FROM room_tasks WHERE room_id=? ORDER BY rowid", (room_id,))
    elif status in TASK_STATUSES:
        rows = db.execute("SELECT * FROM room_tasks WHERE room_id=? AND status=? ORDER BY rowid", (room_id, status))
    else:
        raise InvalidRoomInput("Invalid task status")
    return [_task(row) for row in rows]


def _needs_json(db, room_id, task_id, needs):
    if not isinstance(needs, (list, tuple)) or any(not isinstance(key, str) for key in needs):
        raise InvalidRoomInput("Invalid dependencies")
    if not needs:
        return "[]"
    graph = {key: json.loads(raw) for key, raw in db.execute(
        "SELECT id, needs_json FROM room_tasks WHERE room_id=?", (room_id,))}
    graph[task_id] = needs
    # TopologicalSorter would implicitly add unknown predecessors as leaf nodes.
    if any(key not in graph for key in needs) or len(set(needs)) != len(needs):
        raise InvalidRoomInput("Invalid dependencies")
    try:
        TopologicalSorter(graph).prepare()  # Iterative DFS, including self-edges.
    except CycleError as exc:
        raise CyclicDependency() from exc
    return json.dumps(needs, separators=(",", ":"))


def _write_task(db, sql, values):
    # Both insertion and reopening can conflict with the partial review index.
    try:
        return db.execute(sql, values)
    except sqlite3.IntegrityError as exc:
        if str(exc) == "UNIQUE constraint failed: room_tasks.room_id":
            raise DuplicateReviewTask() from exc
        raise


def create_task(db, room_id, *, title, description="", kind="work", needs=(), now=None):
    _write_room(db, room_id)
    if kind not in ("work", "review"):
        raise InvalidRoomInput("Invalid task kind")
    now = _now(now)
    task_id = secrets.token_hex(12)
    _write_task(db, """INSERT INTO room_tasks(id, room_id, title, description, kind, needs_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (task_id, room_id, _title(title), _text(description), kind, _needs_json(db, room_id, task_id, needs), now))
    _touch_room(db, room_id, now)
    return get_task(db, room_id, task_id)


def claim_task(db, room_id, task_id, seat_id, *, expected_room_epoch, expected_seat_epoch,
               expected_task_epoch=None, now=None, is_local_embedded=False, is_loopback_owner=False):
    assert_seat_dispatch_allowed(db, room_id, seat_id, expected_room_epoch=expected_room_epoch,
                                 expected_seat_epoch=expected_seat_epoch, is_local_embedded=is_local_embedded,
                                 is_loopback_owner=is_loopback_owner)
    task = get_task(db, room_id, task_id)
    _check_epoch(task, expected_task_epoch)
    if task["status"] != "open":
        raise StaleEpoch()
    if task["needs"]:
        done = {row[0] for row in db.execute("SELECT id FROM room_tasks WHERE room_id=? AND status='done'", (room_id,))}
        if not done.issuperset(task["needs"]):
            raise UnmetDependencies()
    now = _now(now)
    changed = db.execute("""UPDATE room_tasks SET status='doing', owner_seat_id=?, epoch=epoch+1, updated_at=?
                            WHERE id=? AND room_id=? AND status='open' AND epoch=?""",
                         (seat_id, now, task_id, room_id, task["epoch"]))
    if changed.rowcount != 1:
        raise StaleEpoch()
    _touch_room(db, room_id, now)
    return get_task(db, room_id, task_id)


def update_task(db, room_id, task_id, *, status=None, result_summary=None, needs=None, seat_id=None,
                expected_room_epoch=None, expected_seat_epoch=None, expected_task_epoch=None, now=None,
                is_local_embedded=False, is_loopback_owner=False):
    """Only the owning seat may write back against its current task generation."""
    _, seat = _work_binding(db, room_id, seat_id, expected_room_epoch, expected_seat_epoch)
    task = get_task(db, room_id, task_id)
    _check_epoch(task, expected_task_epoch, required=True)
    if task["owner_seat_id"] != seat_id:
        raise StaleEpoch()
    if status == "doing":
        require_permission_allowed(seat["permission_tier"], is_local_embedded=is_local_embedded,
                                   is_loopback_owner=is_loopback_owner)
    return _apply_task_update(db, room_id, task_id, expected_task_epoch, status, result_summary, needs, now)


def admin_update_task(db, room_id, task_id, *, status=None, result_summary=None, needs=None,
                      expected_room_epoch=None, expected_task_epoch=None, now=None):
    """Explicit operator edits may reopen work but never start or resume it."""
    room = _write_room(db, room_id)
    _check_epoch(room, expected_room_epoch)
    if status == "doing":
        raise InvalidRoomInput("Only a seat may start or resume work")
    task = get_task(db, room_id, task_id)
    _check_epoch(task, expected_task_epoch)
    return _apply_task_update(db, room_id, task_id, task["epoch"], status, result_summary, needs, now)


def _apply_task_update(db, room_id, task_id, expected_task_epoch, status, result_summary, needs, now):
    if status is not None and status not in TASK_STATUSES:
        raise InvalidRoomInput("Invalid task status")
    now = _now(now)
    changed = _write_task(db, """UPDATE room_tasks SET status=coalesce(?, status),
                                 owner_seat_id=CASE WHEN ?='open' THEN NULL ELSE owner_seat_id END,
                                 result_summary=coalesce(?, result_summary), needs_json=coalesce(?, needs_json),
                                 epoch=epoch+1, updated_at=? WHERE id=? AND room_id=? AND epoch=?""",
                          (status, status, None if result_summary is None else _text(result_summary),
                           None if needs is None else _needs_json(db, room_id, task_id, needs),
                           now, task_id, room_id, expected_task_epoch))
    if changed.rowcount != 1:
        raise StaleEpoch()
    _touch_room(db, room_id, now)
    return get_task(db, room_id, task_id)


def _message_id(value):
    if type(value) is not int or not 1 <= value < 2**63:
        raise InvalidRoomInput("Invalid message ID")
    return value


def get_message(db, room_id, msg_id):
    row = db.execute("SELECT * FROM room_messages WHERE room_id=? AND id=?",
                     (_identity(room_id, _ID), _message_id(msg_id))).fetchone()
    if row is None:
        raise MessageNotFound()
    return dict(row)


def list_messages(db, room_id, *, before_id=None, limit=50):
    """Newest first, with an exclusive cursor (the previous page's last ID)."""
    get_room(db, room_id)
    limit = _bounded(limit, "limit")
    if before_id is None:
        rows = db.execute("SELECT * FROM room_messages WHERE room_id=? ORDER BY id DESC LIMIT ?", (room_id, limit))
    else:
        rows = db.execute("SELECT * FROM room_messages WHERE room_id=? AND id<? ORDER BY id DESC LIMIT ?",
                          (room_id, _message_id(before_id), limit))
    return [dict(row) for row in rows]


def append_message(db, room_id, *, root_id, kind, body, from_seat_id=None, to_seat_id=None,
                   reply_to_msg_id=None, expected_room_epoch=None, expected_seat_epoch=None, now=None):
    if isinstance(kind, str) and kind in SEAT_MESSAGE_KINDS and from_seat_id is not None:
        room, _ = _work_binding(db, room_id, from_seat_id, expected_room_epoch, expected_seat_epoch)
    else:
        room = _write_room(db, room_id)
        if not isinstance(kind, str) or kind not in HOST_MESSAGE_KINDS:
            raise InvalidRoomInput("Invalid message kind or missing seat sender")
        if from_seat_id is not None or expected_seat_epoch is not None:
            raise InvalidRoomInput("Host messages cannot have a seat sender")
        _check_epoch(room, expected_room_epoch)
    if to_seat_id is not None:
        get_seat(db, room_id, to_seat_id)
    if reply_to_msg_id is not None and not db.execute(
            "SELECT 1 FROM room_messages WHERE room_id=? AND id=?", (room_id, _message_id(reply_to_msg_id))).fetchone():
        raise InvalidRoomInput("Invalid reply target")
    body = _text(body)
    head_line = body[:200].splitlines()[0] if body else ""
    now = _now(now)
    cursor = db.execute("""INSERT INTO room_messages(room_id, root_id, from_seat_id, to_seat_id, reply_to_msg_id,
                              room_epoch, kind, head_line, body, char_len, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (room_id, _identity(root_id), from_seat_id, to_seat_id, reply_to_msg_id,
                         room["epoch"], kind, head_line, body, len(body), now))
    if kind == "user":
        db.execute("UPDATE rooms SET unassisted_turns=0, updated_at=? WHERE id=?", (now, room_id))
    else:
        _touch_room(db, room_id, now)
    return get_message(db, room_id, cursor.lastrowid)


def observe_logged_event(db, event, seq):
    """Project only a newly accepted Hub sequence, using its already grant-scrubbed payload."""
    if event["type"] not in _STREAM_EVENTS or not event.get("thread_id"):
        return
    seats = db.execute("""SELECT id, room_id FROM room_seats
                          WHERE node_id=? AND adapter_id=? AND thread_id=? AND status NOT IN ('removed','dormant')""",
                       (event.get("node_id"), event.get("adapter_id"), event["thread_id"])).fetchall()
    if seats:
        raw = db.execute("SELECT payload_json FROM events WHERE seq=?", (seq,)).fetchone()[0]
        stored = json.loads(raw)
        for seat in seats:
            observe_event(db, dict(seat), stored, seq)


def observe_event(db, seat, event, seq):
    """Compact one live stream, never the replay log. Ignore stale bindings and malformed frames."""
    if not isinstance(seat, dict) or not isinstance(event, dict) or type(seq) is not int or not 0 <= seq < 2**63:
        return
    kind, payload = event.get("type"), event.get("payload")
    if kind not in _STREAM_EVENTS or not isinstance(payload, dict):
        return
    try:
        room_id, seat_id = _identity(seat.get("room_id"), _ID), _identity(seat.get("id"), _ID)
        turn = _identity(payload.get("turn_id") or payload.get("turnId"))
    except InvalidRoomInput:
        return
    _begin_write(db)
    current = db.execute("""SELECT s.* FROM room_seats s JOIN rooms r ON r.id=s.room_id
                            WHERE s.room_id=? AND s.id=? AND r.status='active'
                              AND s.status NOT IN ('removed','dormant')""", (room_id, seat_id)).fetchone()
    if not current or seat.get("epoch", current["epoch"]) != current["epoch"]:
        return
    for key in ("node_id", "adapter_id", "thread_id"):
        if key in seat and seat[key] != current[key]:
            return
        if key in event and current[key] is not None and event[key] != current[key]:
            return
    prefix = f"turn:{len(turn)}:{turn}:"
    if kind != "turn.delta":
        # Bound the LIKE pattern for long IDs; instr checks the entire case-sensitive prefix.
        pattern = prefix[:1024].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        db.execute(r"""DELETE FROM room_stream_snapshots WHERE room_id=? AND seat_id=?
                       AND stream_key LIKE ? ESCAPE '\' AND instr(stream_key, ?)=1 AND last_seq<=?""",
                   (room_id, seat_id, pattern, prefix, seq))
        return
    item = payload.get("item_id") or payload.get("itemId") or ""
    delta = payload.get("delta") or payload.get("text") or ""
    if (not isinstance(item, str) or _SURROGATE.search(item) or _CONTROL.search(item)
            or not isinstance(delta, str) or _SURROGATE.search(delta)):
        return
    key = (room_id, seat_id, prefix + item)
    row = db.execute("""SELECT last_seq, length(CAST(text_buf AS BLOB)) AS size, meta_json FROM room_stream_snapshots
                        WHERE room_id=? AND seat_id=? AND stream_key=?""", key).fetchone()
    if row and row["last_seq"] >= seq:
        return
    if row and json.loads(row["meta_json"]).get("truncated"):
        db.execute("""UPDATE room_stream_snapshots SET last_seq=?, updated_at=?
                      WHERE room_id=? AND seat_id=? AND stream_key=?""", (seq, time(), *key))
        return
    remaining = MAX_SNAPSHOT_BYTES - (row["size"] if row else 0)
    data = strip_artifacts(delta).encode("utf-8")
    truncated = len(data) > remaining
    # The input is valid UTF-8, so only a partial trailing scalar can be ignored.
    text = data[:remaining].decode("utf-8", errors="ignore")
    db.execute("""INSERT INTO room_stream_snapshots(room_id, seat_id, stream_key, last_seq, text_buf, meta_json, updated_at)
                  VALUES (?, ?, ?, ?, ?, ?, ?)
                  ON CONFLICT(room_id, seat_id, stream_key) DO UPDATE SET
                    last_seq=excluded.last_seq, text_buf=text_buf || excluded.text_buf,
                    meta_json=excluded.meta_json, updated_at=excluded.updated_at
                  WHERE last_seq<excluded.last_seq""",
               (*key, seq, text, '{"truncated":true}' if truncated else '{}', time()))


def list_active_snapshots(db, room_id):
    if get_room(db, room_id)["status"] != "active":
        return []
    rows = db.execute("""SELECT * FROM room_stream_snapshots WHERE room_id=? ORDER BY seat_id, stream_key""",
                      (room_id,))
    snapshots = []
    for row in rows:
        snapshot = dict(row)
        snapshot["meta"] = json.loads(snapshot.pop("meta_json"))
        snapshots.append(snapshot)
    return snapshots
