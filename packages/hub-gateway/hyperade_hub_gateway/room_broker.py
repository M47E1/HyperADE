"""Hub-only Room MCP capabilities, message budgets and interruptible waits."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import math
import secrets
import select
import sqlite3
from sys import float_info
from threading import Condition
from time import monotonic, time

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.room_projection import RoomRedactor
from hyperade_protocol import decode_json
from hyperade_state_store import made, rooms

from .made_service import prepare_room_artifacts
from .remote import reply

ROOM_MCP = "/api/rooms/mcp/"
_FIELDS = {
    "peers": (set(), set()),
    "send": ({"to_seat_id", "message"}, {"expect_reply", "reply_to_msg_id"}),
    "wait": ({"msg_ids"}, {"timeout_s"}),
    "read": ({"msg_id"}, {"offset", "limit"}),
    "work": ({"action"}, {"task_id", "summary", "made_paths", "expected_task_epoch"}),
}
_DEMO = ("room_disabled_in_demo", 409, "Room MCP is disabled in demo mode")
_ANSWER = """r.room_id=q.room_id AND r.reply_to_msg_id=q.id AND r.kind='answer'
             AND r.from_seat_id=q.to_seat_id AND r.to_seat_id=q.from_seat_id"""


@dataclass(frozen=True)
class _Scope:
    room_id: str
    seat_id: str
    seat_epoch: int
    room_epoch: int
    expires: float
    guard: RoomRedactor = field(compare=False, repr=False)
    task_epochs: dict[str, int] = field(default_factory=dict, compare=False, repr=False)

    def text(self, value):
        return self.guard.final_text(value, mask="[redacted]")


def _live(db, room_id, seat_id, seat_epoch, room_epoch):
    try:
        room = rooms.get_room(db, room_id)
        seat = rooms.get_seat(db, room_id, seat_id)
    except (rooms.RoomNotFound, rooms.SeatNotFound):
        raise rooms.StaleEpoch() from None
    if (room["status"] != "active" or seat["status"] in ("removed", "dormant")
            or type(seat_epoch) is not int or seat["epoch"] != seat_epoch
            or room_epoch is not None and (type(room_epoch) is not int or room["epoch"] != room_epoch)):
        raise rooms.StaleEpoch()
    return room, seat


def _require_visible(room):
    if room["mode"] == "independent" and room["phase"] == "blind_collect":
        raise AdapterError(403, "blind_phase_isolated", "Peer messages are isolated during blind collection")


def effective_seat(seat):
    """A read-only seat uses its source even for legacy rows with a checkout."""
    if seat["permission_tier"] == "read_only":
        return dict(seat, worktree_task_id=None, worktree_branch=None)
    return seat


def _peers(db, room_id):
    now = time()
    peers = []
    for seat in rooms.list_seats(db, room_id):
        if seat["status"] == "removed":
            continue
        last = seat["last_activity_at"]
        peers.append({"seat_id": seat["id"], "nickname": seat["nickname"], "adapter_id": seat["adapter_id"],
                      "node_id": seat["node_id"], "status": seat["status"], "permission_tier": seat["permission_tier"],
                      "still": seat["status"] == "busy" and last is not None and now - last >= 90})
    return {"peers": peers}


def _delivery(msg):
    body, mid = msg["body"], msg["id"]
    head = body[:200].splitlines()[0] if body else ""
    text = body
    if len(body) > 4000:
        suffix = f"\n\n[truncated; call hyperade_room_read(msg_id={mid}) for full {len(body)} chars]"
        prefix = head + "\n"
        text = prefix + body[:max(0, 4000 - len(prefix) - len(suffix))] + suffix
    return {"msg_id": mid, "truncated": len(body) > 4000, "head_line": head, "delivered_text": text}


def _received(scope, msg):
    body = scope.text(msg["body"])
    return dict(_delivery(dict(msg, body=body)), reply_to_msg_id=msg["reply_to_msg_id"],
                from_seat_id=msg["from_seat_id"], char_len=len(body))


def _send(db, room, scope, to_seat_id, message, expect_reply=True, reply_to_msg_id=None):
    rid = scope.room_id
    if not isinstance(message, str) or type(expect_reply) is not bool or to_seat_id == scope.seat_id:
        raise rooms.InvalidRoomInput()
    if len(message.encode("utf-8")) > 256 * 1024:
        raise AdapterError(413, "payload_too_large", "Message exceeds 256 KiB")
    _require_visible(room)
    if rooms.get_seat(db, rid, to_seat_id)["status"] == "removed":
        raise rooms.SeatNotFound()
    parent = rooms.get_message(db, rid, reply_to_msg_id) if reply_to_msg_id is not None else None
    kind = "question" if expect_reply else "answer" if parent else "peer"
    if kind == "answer":
        root = parent["root_id"]
    else:
        # A question cannot select an old (or system-generated) budget via reply_to_msg_id.
        row = db.execute("""SELECT root_id FROM room_messages WHERE room_id=? AND kind='user'
                            ORDER BY id DESC LIMIT 1""", (rid,)).fetchone()
        if not row:
            raise AdapterError(409, "no_active_root", "No user message in this room")
        root = row[0]
    if expect_reply:
        now = time()
        db.execute("""INSERT OR IGNORE INTO room_budgets(root_id, room_id, used_count, max_count, updated_at)
                      VALUES (?, ?, 0, 20, ?)""", (root, rid, now))
        charged = db.execute("""UPDATE room_budgets SET used_count=used_count+1, updated_at=?
                                WHERE root_id=? AND room_id=? AND used_count<max_count""", (now, root, rid))
        if not charged.rowcount:
            raise AdapterError(429, "question_budget_exhausted", "Question budget exhausted")
    saved = rooms.append_message(db, rid, root_id=root, kind=kind, body=scope.text(message),
                                 from_seat_id=scope.seat_id,
                                 to_seat_id=to_seat_id, reply_to_msg_id=reply_to_msg_id,
                                 expected_room_epoch=scope.room_epoch, expected_seat_epoch=scope.seat_epoch)
    return _delivery(saved)


def _read(db, room, scope, msg_id, offset=0, limit=16000):
    if type(offset) is not int or offset < 0 or type(limit) is not int:
        raise rooms.InvalidRoomInput()
    try:
        msg = rooms.get_message(db, scope.room_id, msg_id)
    except rooms.MessageNotFound:
        raise AdapterError(403, "forbidden", "Message unavailable in this room") from None
    if msg["from_seat_id"] not in (None, scope.seat_id) and msg["kind"] != "user":
        _require_visible(room)
    body = scope.text(msg["body"])  # Also project older rows before applying offsets.
    text = body[offset:offset + max(1, min(16000, limit))]
    return {"msg_id": msg_id, "total_chars": len(body), "offset": offset, "text": text,
            "has_more": offset + len(text) < len(body)}


def _wait_args(msg_ids, timeout_s=150):
    if (not isinstance(msg_ids, list) or not msg_ids
            or any(type(mid) is not int or not 1 <= mid < 2**63 for mid in msg_ids)
            or type(timeout_s) not in (float, int) or isinstance(timeout_s, float) and not math.isfinite(timeout_s)):
        raise rooms.InvalidRoomInput()
    ids = list(dict.fromkeys(msg_ids))
    if len(ids) > 64:
        raise rooms.InvalidRoomInput()
    return ids, max(1, min(150, timeout_s))


def _poll(db, scope, ids):
    # Select IDs, not potentially large message bodies, until the whole batch is ready.
    marks = ",".join("?" for _ in ids)
    rows = db.execute(f"""SELECT q.id, q.to_seat_id, max(r.id) FROM room_messages q
                          LEFT JOIN room_messages r ON {_ANSWER}
                          WHERE q.room_id=? AND q.from_seat_id=? AND q.kind='question'
                            AND q.to_seat_id IS NOT NULL AND q.id IN ({marks}) GROUP BY q.id""",
                      (scope.room_id, scope.seat_id, *ids))
    found = {mid: (target, answer) for mid, target, answer in rows}
    if len(found) != len(ids):
        raise AdapterError(403, "forbidden", "Only your own directed questions can be awaited")
    pending = {mid: found[mid][0] for mid in ids if found[mid][1] is None}
    if not pending:
        answers = [_received(scope, rooms.get_message(db, scope.room_id, found[mid][1])) for mid in ids]
        return pending, {"kind": "replied", "answers": answers}
    incoming = db.execute(f"""SELECT q.* FROM room_messages q
                              JOIN room_seats s ON s.id=q.from_seat_id AND s.room_id=q.room_id AND s.status!='removed'
                              WHERE q.room_id=? AND q.to_seat_id=? AND q.kind='question'
                                AND NOT EXISTS (SELECT 1 FROM room_messages r WHERE {_ANSWER})
                              ORDER BY q.id DESC LIMIT 1""",
                          (scope.room_id, scope.seat_id)).fetchone()
    if incoming:
        return pending, {"kind": "incoming_question", "question": _received(scope, incoming)}
    return pending, None


def _cycle(db, scope, targets, now):
    """Iterative DFS rooted only at this call's targets, not unrelated cycles."""
    graph = {}
    for src, dst in db.execute("""SELECT waiter_seat_id, target_seat_id FROM room_wait_edges
                                  WHERE room_id=? AND expires_at>?""", (scope.room_id, now)):
        graph.setdefault(src, []).append(dst)
    start = scope.seat_id
    parent = {target: start for target in targets}
    stack = list(parent)
    while stack:
        src = stack.pop()
        for dst in graph.get(src, ()):
            if dst == start:
                path = [start, src]
                while path[-1] != start:
                    path.append(parent[path[-1]])
                return path[::-1]
            if dst not in parent:
                parent[dst] = src
                stack.append(dst)


def _work_target(db, scope, args):
    task_id, expected = args.get("task_id"), args.get("expected_task_epoch")
    if task_id is not None and not isinstance(task_id, str):
        raise rooms.InvalidRoomInput()
    if args["action"] == "claim":
        if task_id is None:
            # v14 room_tasks has no created_at. list_tasks uses insertion order, not mutable updated_at.
            done = {row[0] for row in db.execute("SELECT id FROM room_tasks WHERE room_id=? AND status='done'",
                                                (scope.room_id,))}
            for task in rooms.list_tasks(db, scope.room_id, status="open"):
                if done.issuperset(task["needs"]):
                    return task["id"], expected
            raise AdapterError(404, "no_open_task", "No ready room task")
        return task_id, expected
    if task_id is None:
        live = db.execute("SELECT id FROM room_tasks WHERE room_id=? AND status NOT IN ('done','cancelled')",
                          (scope.room_id,))
        leased = [tid for tid, in live if tid in scope.task_epochs]
        if len(leased) != 1:
            raise AdapterError(400, "task_id_required", "Specify the task to update")
        task_id, = leased
        leased_epoch = scope.task_epochs[task_id]
        if expected is not None and (type(expected) is not int or expected != leased_epoch):
            raise rooms.StaleEpoch("Stale task lease")
        expected = leased_epoch
    elif expected is None:
        expected = scope.task_epochs.get(task_id)
        if expected is None:
            raise AdapterError(409, "task_epoch_required", "Claim first or pass the latest task.epoch")
    return task_id, expected


def _has_prior_binding(db, task_id, seat):
    # For a different node or adapter the old row is already known to be incompatible.
    return db.execute("""SELECT 1 FROM task_artifacts WHERE scope='room_task' AND task_id=?
                         AND node_id=? AND adapter_id=? LIMIT 1""",
                      (task_id, seat["node_id"], seat["adapter_id"])).fetchone() is not None


def _pin_artifact_epoch(db, scope, task_id, expected, claim):
    task = rooms.get_task(db, scope.room_id, task_id)
    if claim:
        if task["status"] != "open":
            raise rooms.StaleEpoch()
        if expected is None:
            return task["epoch"]  # Detect a claim/reopen while the files are being hashed.
    elif task["owner_seat_id"] != scope.seat_id:
        raise rooms.StaleEpoch()
    if type(expected) is not int or task["epoch"] != expected:
        raise rooms.StaleEpoch()
    return expected


class RoomBroker:
    """Hub lock serializes transactions and revocation. CV is a leaf for admission and wakeups only."""

    def __init__(self, hub):
        self._hub = hub
        self.guard = RoomRedactor(root=hub.data / ".hyperade-private")
        self._cv = Condition()
        self._tokens = {}
        self._waiting = {}
        self._revision = 0
        self._closed = False

    def _open(self):
        if self._closed or self._hub.closed.is_set():
            raise AdapterError(503, "hub_closing", "Hub is shutting down")
        if self._hub.demo_mode:
            raise AdapterError(409, "room_disabled_in_demo", _DEMO[2])

    def _scope(self, token):
        self._open()
        scope = self._tokens.get(token)
        if scope is None or scope.expires <= monotonic():
            self._tokens.pop(token, None)
            raise AdapterError(401, "invalid_room_token", "Missing, expired or revoked Room token")
        return scope

    def issue_seat_scope(self, room_id, seat_id, seat_epoch, ttl_s=86400, *, room_epoch=None):
        if type(ttl_s) not in (float, int) or not 0 < ttl_s <= float_info.max:
            raise ValueError("Invalid Room token lifetime")
        # Keep the store alive if shutdown exhausts its Hub lock budget.
        with self._hub.write_scope(demo_error=_DEMO), self._hub._hold_instance(), self._hub.lock:
            with self._hub.store.transaction() as db:
                db.execute("BEGIN")
                room, _ = _live(db, room_id, seat_id, seat_epoch, room_epoch)
            token = "rmtok-" + secrets.token_hex(32)
            with self._cv:
                self._open()
                now = monotonic()
                self._tokens = {key: value for key, value in self._tokens.items() if value.expires > now}
                self._tokens[token] = _Scope(room_id, seat_id, seat_epoch, room["epoch"], now + ttl_s, self.guard)
                return token

    def revoke_seat_scope(self, token):
        with self._hub.lock, self._cv:
            removed = self._tokens.pop(token, None)
            self._cv.notify_all()
            return removed is not None

    def revoke_room_scopes(self, room_id):
        with self._hub.lock, self._cv:
            before = len(self._tokens)
            self._tokens = {k: v for k, v in self._tokens.items() if v.room_id != room_id}
            self._cv.notify_all()
            return before - len(self._tokens)

    def enter_demo(self):
        with self._cv:
            self._tokens.clear()
            self._cv.notify_all()

    def close(self, *, deadline=None):
        with self._cv:
            self._closed = True
            self._tokens.clear()
            self._cv.notify_all()
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            self._cv.wait_for(lambda: not self._waiting, timeout=remaining)

    @contextmanager
    def _bound(self, token, *, write=False):
        with self._cv:
            self._scope(token)
        with self._hub.lock, self._hub.store.transaction() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with self._cv:
                scope = self._scope(token)  # A busy writer may have outlived the token.
            room, seat = _live(db, scope.room_id, scope.seat_id, scope.seat_epoch, scope.room_epoch)
            yield db, scope, room, seat
            with self._cv:
                self._scope(token)  # Roll back if shutdown won during a blocking operation.

    def call(self, token, operation, args, *, expected_epoch=None, owner_on_loopback=False, cancel_event=None,
             seat_epoch=None, room_epoch=None):
        if operation not in _FIELDS:
            raise AdapterError(404, "not_found", "Unknown Room tool")
        required, optional = _FIELDS[operation]
        if (not isinstance(args, dict) or not required <= args.keys() or args.keys() - required - optional
                or any(value is None for value in args.values())):
            raise AdapterError(400, "invalid_request", "Missing or unexpected Room tool fields")
        try:
            # Optional V1 headers can narrow, never supply or change, the immutable token binding.
            if seat_epoch is not None or room_epoch is not None:
                with self._cv:
                    scope = self._scope(token)
                    if (seat_epoch is not None and seat_epoch != str(scope.seat_epoch)
                            or room_epoch is not None and room_epoch != str(scope.room_epoch)):
                        raise rooms.StaleEpoch()
            if operation == "wait":
                with self._hub._hold_instance():
                    return self._wait(token, *_wait_args(**args), cancel_event)
            if operation == "work":
                return self._work(token, args, expected_epoch, owner_on_loopback)
            with self._hub.write_scope(expected_epoch=expected_epoch, demo_error=_DEMO), self._hub._hold_instance():
                with self._bound(token, write=operation == "send") as (db, scope, room, seat):
                    if operation == "peers":
                        return _peers(db, scope.room_id)
                    if operation == "read":
                        return _read(db, room, scope, **args)
                    result = _send(db, room, scope, **args)
                with self._cv:
                    self._revision += 1
                    self._cv.notify_all()
                self._hub.room_runner.updated(scope.room_id, "message.sent")
                return result
        except rooms.RoomError as exc:
            raise AdapterError(exc.status, exc.code, str(exc)) from None
        except made.ArtifactLimitReached:
            raise AdapterError(409, "artifact_limit_reached", "Task artifact limit reached") from None
        except made.BindingChanged:
            raise AdapterError(403, "workspace_unavailable", "Workspace unavailable") from None
        except sqlite3.Error:
            raise AdapterError(503, "room_store_unavailable", "Room store unavailable") from None
        except ValueError:
            raise AdapterError(400, "invalid_request", "Invalid Room tool arguments") from None

    def _work(self, token, args, epoch, owner):
        action, paths, summary = args["action"], args.get("made_paths"), args.get("summary")
        if action not in ("claim", "update", "done", "need") or not isinstance(args.get("summary", ""), str):
            raise rooms.InvalidRoomInput()
        claim = action == "claim"
        prepared = None
        # Usually one transaction. Only file/binding checks require a second pass.
        while True:
            with self._hub.write_scope(expected_epoch=epoch, demo_error=_DEMO), self._hub._hold_instance(), self._hub.lock:
                with self._bound(token, write=True) as (db, scope, room, seat):
                    _require_visible(room)
                    guards = dict(expected_room_epoch=scope.room_epoch, expected_seat_epoch=scope.seat_epoch)
                    context = self._hub.room_permission_context(seat["node_id"], owner_on_loopback=owner)
                    if prepared is None:
                        task_id, task_epoch = _work_target(db, scope, args)
                    elif local is not self._hub.local or any(seat[k] != original[k] for k in (
                            "node_id", "adapter_id", "workspace_id", "worktree_task_id", "worktree_branch",
                            "permission_tier")):
                        raise made.BindingChanged()
                    check_files = prepared is None and (paths is not None or (
                        claim and context["is_local_embedded"] and _has_prior_binding(db, task_id, seat)))
                    if check_files:
                        local, original = self._hub.local, seat
                        if not context["is_local_embedded"] or local.node_id != seat["node_id"]:
                            raise AdapterError(501, "use_drop_v2_or_handoff", "Remote artifacts require Drop v2 or handoff")
                        if claim:
                            rooms.assert_seat_dispatch_allowed(db, scope.room_id, scope.seat_id, **guards, **context)
                        task_epoch = _pin_artifact_epoch(db, scope, task_id, task_epoch, claim)
                    else:
                        guards["expected_task_epoch"] = task_epoch
                        if claim:
                            task = rooms.claim_task(db, scope.room_id, task_id, scope.seat_id, **guards, **context)
                            root = prepared[0].workspace_root_real if prepared else None
                            db.execute("""DELETE FROM task_artifacts WHERE scope='room_task' AND task_id=?
                                          AND (node_id!=? OR adapter_id!=? OR workspace_root_real!=?)""",
                                       (task_id, seat["node_id"], seat["adapter_id"], root))
                        else:
                            task = rooms.update_task(db, scope.room_id, task_id, seat_id=scope.seat_id,
                                                     status=None if action == "update" else action,
                                                     result_summary=scope.text(summary) if summary is not None else None,
                                                     **guards)
                        artifacts = made.register(db, *prepared) if paths is not None else []
                if not check_files:
                    # Publish a lease only after both task and artifacts have committed, still under the Hub lock.
                    if action == "done" or task["status"] in ("done", "cancelled"):
                        scope.task_epochs.pop(task_id, None)
                    else:
                        scope.task_epochs[task_id] = task["epoch"]
                    self._hub.room_runner.work_committed(scope, action, task, task_epoch)
                    for key in ("title", "description", "result_summary"):
                        if task.get(key):
                            task[key] = scope.text(task[key])
                    return {"task": task, "artifacts": artifacts}
            prepared = prepare_room_artifacts(local, effective_seat(original), task_id, paths)

    def _edges(self, db, ticket, scope, ids, pending, expires):
        # The DDL shares an edge across concurrent calls waiting for the same message.
        # Removing one call must not delete or shorten another call's lease.
        with self._cv:
            if pending:
                self._waiting[ticket] = (scope, pending, expires)
            else:
                self._waiting.pop(ticket, None)
        key = scope.room_id, scope.seat_id
        active = {}
        for other, targets, until in self._waiting.values():
            if (other.room_id, other.seat_id) == key:
                for mid in targets.keys() & ids:
                    if mid not in active or until > active[mid][1]:
                        active[mid] = (targets[mid], until)
        db.executemany("DELETE FROM room_wait_edges WHERE room_id=? AND waiter_seat_id=? AND msg_id=?",
                       ((*key, mid) for mid in ids if mid not in active))
        db.executemany("""INSERT OR REPLACE INTO room_wait_edges
                          (room_id, waiter_seat_id, target_seat_id, msg_id, expires_at) VALUES (?,?,?,?,?)""",
                       ((*key, target, mid, until) for mid, (target, until) in active.items()))

    def _wait(self, token, ids, timeout, cancel_event):
        ticket = object()
        deadline, expires = monotonic() + timeout, time() + timeout
        with self._cv:
            scope = self._scope(token)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise AdapterError(499, "cancelled", "Room wait cancelled")
                with self._cv:
                    revision = self._revision
                with self._bound(token, write=True) as (db, _, room, _):
                    _require_visible(room)
                    now = time()
                    db.execute("DELETE FROM room_wait_edges WHERE expires_at<=?", (now,))
                    pending, result = _poll(db, scope, ids)
                    if result is None and monotonic() >= deadline:
                        result = {"kind": "timeout", "pending": list(pending)}
                    if result is None and (ticket not in self._waiting or self._waiting[ticket][1] != pending):
                        self._edges(db, ticket, scope, ids, pending, expires)
                    if pending and (result is None or result["kind"] == "incoming_question"):
                        cycle = _cycle(db, scope, pending.values(), now)
                        if cycle:
                            result = result or {"kind": "incoming_question", "question": {"cycle": cycle}}
                            result["cycle"] = cycle
                    if result is not None:
                        return result
                # A commit between poll and sleep must not cost a missed notification.
                with self._cv:
                    self._scope(token)
                    if revision == self._revision:
                        remaining = min(deadline, scope.expires) - monotonic()
                        self._cv.wait(min(0.25, remaining))
        finally:
            with self._hub.lock:
                try:
                    if ticket in self._waiting:
                        with self._hub.store.transaction() as db:
                            self._edges(db, ticket, scope, ids, {}, expires)
                finally:
                    with self._cv:
                        self._waiting.pop(ticket, None)
                        if self._closed and not self._waiting:
                            self._cv.notify_all()


class _Disconnect:
    """A wait is the last request on this socket. MCP cancellation closes it."""

    def __init__(self, sock):
        self.sock = sock

    def is_set(self):
        try:
            ready, _, errors = select.select([self.sock], [], [self.sock], 0)
            return bool(ready or errors)
        except (OSError, ValueError):
            return True


def handle_room_mcp(handler, hub, operation, *, epoch, owner, on_work=None):
    token = handler._one("X-HyperADE-Room-Token")
    if not token:
        raise AdapterError(401, "invalid_room_token", "Room token required")
    handler._require_json()
    # Escaped JSON may be much larger than the UTF-8 message itself.
    limit = 2 << 20 if operation == "send" else 1 << 20
    if handler._length() > limit:
        raise AdapterError(413, "payload_too_large", "Room request too large")
    args = decode_json(handler._body(limit), max_bytes=limit)
    cancel = None
    if operation == "wait":
        handler.close_connection = True
        cancel = _Disconnect(handler.connection)
    data = hub.room_broker.call(token, operation, args, expected_epoch=epoch,
                                seat_epoch=handler._one("X-HyperADE-Seat-Epoch"),
                                room_epoch=handler._one("X-HyperADE-Room-Epoch"),
                                owner_on_loopback=owner, cancel_event=cancel)
    if operation == "work" and on_work is not None:
        on_work(data["task"]["room_id"])
    return reply(data)
