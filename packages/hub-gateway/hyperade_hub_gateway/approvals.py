"""Bounded in-memory store and HTTP routing for external (MCP) approvals."""

from collections import OrderedDict, deque
from contextlib import suppress
import re
import secrets
from threading import Condition
import time
from unicodedata import category

from hyperade_adapter_base import AdapterError, utc_now

from .inbox_service import ApprovalSettlementError, cancel_external_approval, sanitize_approval_payload
from .local import object_body
from .remote import reply

APPROVALS_PREFIX = "/api/approvals/external"
APPROVAL_LIMIT = 16 << 10
MAX_PENDING = 64
MAX_HISTORY = 256
MAX_WAIT_SECONDS = 25.0
RISK_LEVELS = frozenset(("low", "medium", "high", "critical"))
_DECISIONS = {"approve": "approved", "deny": "denied"}
_ID = re.compile(r"ext-[0-9a-f]{24}")
_LIMITS = {"title": 200, "summary": 4000, "command": 2000}


def _clean_text(value, key, *, multiline=False):
    if not isinstance(value, str):
        raise ValueError(f"Expected string for {key}")
    allowed = ("\n", "\t") if multiline else ()
    if any(ch == "\x00" or (category(ch) in ("Cc", "Cs") and ch not in allowed) for ch in value):
        raise ValueError(f"Invalid control character in {key}")
    text = value.strip()
    if not 1 <= len(text) <= _LIMITS[key]:
        raise ValueError(f"Invalid length for {key}")
    return text


def _valid_id(approval_id):
    if not isinstance(approval_id, str) or not _ID.fullmatch(approval_id):
        raise AdapterError(404, "not_found", "Approval not found")
    return approval_id


class ExternalApprovalStore:
    """In-memory human approval gate. Wait timeout never auto-approves."""

    def __init__(self, *, on_change=None, clock=time.monotonic, paused: bool = False):
        self._cv = Condition()
        self._draining = False
        self._items: OrderedDict[str, dict] = OrderedDict()
        self._by_client: dict[str, str] = {}
        self._client_of: dict[str, str] = {}
        self._outbox: deque[tuple[dict, bool, int]] = deque()
        self._epoch = 0
        self._closed = False
        self._paused = bool(paused)
        self._on_change = on_change
        self._clock = clock

    def can_emit(self, approval_id: str, *, epoch: int, notify: bool = False) -> bool:
        with self._cv:
            if self._closed or self._paused or self._epoch != epoch:
                return False
            if notify:
                item = self._items.get(approval_id)
                return item is not None and item["status"] == "pending"
            return True

    def _emit(self, snapshot, *, notify=False, epoch=None):
        # Recheck after dequeue. The gateway also checks the epoch at publication.
        with self._cv:
            if self._closed or self._paused or self._epoch != epoch:
                return
            if notify:
                status = self._items.get(snapshot["id"], {}).get("status")
                if status in (None, "cancelled"):
                    return
                notify = status == "pending"
        self._on_change(snapshot, notify=notify, epoch=epoch)

    def _drain(self) -> None:
        with self._cv:
            if self._draining or not self._outbox:
                return
            self._draining = True
        failure = None
        while True:
            with self._cv:
                if not self._outbox:
                    # Release ownership atomically with observing the empty queue.
                    self._draining = False
                    break
                snapshot, notify, epoch = self._outbox.popleft()
            try:
                self._emit(snapshot, notify=notify, epoch=epoch)
            except BaseException as exc:
                # Concurrent and reentrant producers already handed us their events.
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure

    def set_paused(self, paused: bool) -> None:
        with self._cv:
            self._paused = bool(paused)
            if self._paused:
                self._epoch += 1
                self._cancel_all_locked(silent=True)

    def create(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("Expected an approval object")
        required = {"title", "summary", "risk_level"}
        if not required <= data.keys() or data.keys() - required - {"command", "client_id"}:
            raise ValueError("Invalid approval fields")
        client_id = None
        if "client_id" in data:
            raw_cid = data["client_id"]
            if not isinstance(raw_cid, str) or not _ID.fullmatch(raw_cid):
                raise ValueError("Invalid approval client_id")
            client_id = raw_cid
        risk = data["risk_level"]
        if not isinstance(risk, str) or risk not in RISK_LEVELS:
            raise ValueError("Invalid risk_level")
        item = {
            "id": "",
            "title": _clean_text(data["title"], "title"),
            "summary": _clean_text(data["summary"], "summary", multiline=True),
            "risk_level": risk,
            "status": "pending",
            "created_at": utc_now(),
        }
        if data.get("command") is not None:
            item["command"] = _clean_text(data["command"], "command", multiline=True)
        with self._cv:
            if self._closed:
                raise AdapterError(503, "closing", "Gateway is closing")
            if self._paused:
                raise AdapterError(409, "approvals_disabled_in_demo", "External approvals are disabled in demo mode")
            if client_id is not None and (client_id in self._by_client or client_id in self._items):
                raise AdapterError(409, "duplicate_approval_id", "Approval ID already exists")
            if sum(row["status"] == "pending" for row in self._items.values()) >= MAX_PENDING:
                raise AdapterError(429, "too_many_approvals", "Too many pending external approvals")
            for _ in range(16):
                aid = "ext-" + secrets.token_hex(12)
                if aid not in self._items and aid not in self._by_client and aid != client_id:
                    break
            else:
                raise AdapterError(503, "approval_id_unavailable", "Could not allocate approval ID")
            item["id"] = aid
            self._items[aid] = item
            if client_id is not None:
                self._by_client[client_id] = aid
                self._client_of[aid] = client_id
            if len(self._items) > MAX_HISTORY:
                for key, row in list(self._items.items()):
                    if len(self._items) <= MAX_HISTORY:
                        break
                    if row["status"] != "pending":
                        self._items.pop(key, None)
                        old_cid = self._client_of.pop(key, None)
                        if old_cid is not None:
                            self._by_client.pop(old_cid, None)
            snapshot = dict(item)
            if self._on_change is not None:
                self._outbox.append((dict(item), True, self._epoch))
            self._cv.notify_all()
        self._drain()
        return snapshot

    def list_pending(self) -> list[dict]:
        with self._cv:
            return [dict(row) for row in self._items.values() if row["status"] == "pending"]

    def get(self, approval_id: str, *, wait: bool = False, timeout: float = MAX_WAIT_SECONDS) -> dict:
        aid = _valid_id(approval_id)
        with self._cv:
            item = self._items.get(aid)
            if item is None:
                raise AdapterError(404, "not_found", "Approval not found")
            if wait and item["status"] == "pending" and not self._closed:
                deadline = self._clock() + max(0.0, min(MAX_WAIT_SECONDS, float(timeout)))
                while item["status"] == "pending" and not self._closed:
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        break
                    self._cv.wait(remaining)
            return dict(item)

    def _resolve(self, approval_id: str, status: str, *, allow_client_id: bool = False) -> tuple[dict, bool]:
        aid = _valid_id(approval_id)
        with self._cv:
            if self._paused:
                raise AdapterError(409, "approvals_disabled_in_demo", "External approvals are disabled in demo mode")
            item = self._items.get(aid)
            if item is None and allow_client_id:
                mapped = self._by_client.get(aid)
                item = self._items.get(mapped) if mapped is not None else None
            if item is None:
                raise AdapterError(404, "not_found", "Approval not found")
            if item["status"] != "pending":
                return dict(item), False
            item["status"] = status
            item["resolved_at"] = utc_now()
            snapshot = dict(item)
            if self._on_change is not None:
                self._outbox.append((dict(item), False, self._epoch))
            self._cv.notify_all()
        self._drain()
        return snapshot, True

    def respond(self, approval_id: str, decision: str) -> dict:
        target = _DECISIONS.get(decision) if isinstance(decision, str) else None
        if target is None:
            raise ValueError("Expected decision 'approve' or 'deny'")
        snapshot, changed = self._resolve(approval_id, target)
        if not changed:
            raise AdapterError(409, "approval_already_resolved", "Approval is already resolved")
        return snapshot

    def cancel(self, approval_id: str) -> dict:
        snapshot, _ = self._resolve(approval_id, "cancelled", allow_client_id=True)
        return snapshot

    def _cancel_all_locked(self, *, close: bool = False, silent: bool = True) -> bool:
        if close:
            self._closed = True
            self._epoch += 1
        now = utc_now()
        cancelled = []
        cancelled_ids = set()
        for aid, item in self._items.items():
            if item["status"] == "pending":
                item["status"] = "cancelled"
                item["resolved_at"] = now
                cancelled.append(dict(item))
                cancelled_ids.add(aid)
        queued = False
        if self._on_change is not None:
            if silent:
                if close or self._paused:
                    self._outbox.clear()
                elif cancelled_ids:
                    self._outbox = deque(
                        (snap, False if snap["id"] in cancelled_ids else flag, ep)
                        for snap, flag, ep in self._outbox
                        if not (snap["id"] in cancelled_ids and snap["status"] == "pending")
                    )
            elif cancelled:
                for snapshot in cancelled:
                    self._outbox.append((snapshot, False, self._epoch))
                queued = True
        if close or cancelled:
            self._cv.notify_all()
        return queued

    def cancel_all(self, *, close: bool = False, silent: bool = True) -> None:
        with self._cv:
            queued = self._cancel_all_locked(close=close, silent=silent)
        if queued:
            self._drain()

    def close(self) -> None:
        self.cancel_all(close=True, silent=True)


def _err(handler, method, status, code):
    if method == "POST":
        with suppress(OSError, ValueError):
            if 0 < handler._length() <= APPROVAL_LIMIT:
                handler._body(APPROVAL_LIMIT)
    handler.close_connection = True
    return reply({"error": code}, status)


_DEMO_ERROR = ("approvals_disabled_in_demo", 409, "External approvals are disabled in demo mode")


def _run_write(handler, hub, epoch, fn, status=200):
    if hub.demo_mode:
        return _err(handler, "GET", 409, "approvals_disabled_in_demo")
    try:
        with hub.write_scope(expected_epoch=epoch, allow_demo=False, demo_error=_DEMO_ERROR):
            return reply(sanitize_approval_payload(fn())[0], status)
    except ApprovalSettlementError as exc:
        return reply(exc.payload, exc.status)
    except AdapterError as exc:
        if exc.code == "demo_mode_changed" and hub.demo_mode:
            return _err(handler, "GET", 409, "approvals_disabled_in_demo")
        raise


def handle_approval_route(handler, hub, method, path, url, *, owner_on_loopback, scoped, epoch=None):
    if scoped is not None:
        return _err(handler, method, 403, "forbidden")
    if url.path != path:
        return _err(handler, method, 400, "invalid_request")
    tail = path[len(APPROVALS_PREFIX) + 1:].split("/") if len(path) > len(APPROVALS_PREFIX) else []
    if "" in tail:
        return _err(handler, method, 404, "not_found")
    if not tail:
        if method == "GET":
            if hub.demo_mode:
                return _err(handler, method, 409, "approvals_disabled_in_demo")
            if url.query:
                return _err(handler, method, 400, "invalid_request")
            return reply({"approvals": [sanitize_approval_payload(row)[0] for row in hub.approvals.list_pending()]})
        if method == "POST":
            if not owner_on_loopback:
                return _err(handler, method, 403, "local_approvals_only")
            if hub.demo_mode:
                return _err(handler, method, 409, "approvals_disabled_in_demo")
            if url.query:
                return _err(handler, method, 400, "invalid_request")
            handler._require_json()
            payload = object_body(handler._body(APPROVAL_LIMIT))
            return _run_write(handler, hub, epoch, lambda: hub.approvals.create(payload), 201)
        return _err(handler, method, 405, "method_not_allowed")
    if len(tail) == 1:
        if method != "GET":
            return _err(handler, method, 405, "method_not_allowed")
        if hub.demo_mode:
            return _err(handler, method, 409, "approvals_disabled_in_demo")
        if url.query not in ("", "wait=0", "wait=1"):
            return _err(handler, method, 400, "invalid_request")
        return reply(sanitize_approval_payload(hub.approvals.get(tail[0], wait=url.query == "wait=1"))[0])
    if len(tail) == 2 and tail[1] in ("respond", "cancel"):
        aid, action = tail
        if method != "POST":
            return _err(handler, method, 405, "method_not_allowed")
        if action == "cancel" and not owner_on_loopback:
            return _err(handler, method, 403, "local_approvals_only")
        if hub.demo_mode:
            return _err(handler, method, 409, "approvals_disabled_in_demo")
        if url.query:
            return _err(handler, method, 400, "invalid_request")
        if action == "cancel":
            if handler._length():
                handler._require_json()
                if object_body(handler._body(1024)):
                    return _err(handler, "GET", 400, "invalid_request")
            return _run_write(handler, hub, epoch, lambda: cancel_external_approval(hub, aid))
        handler._require_json()
        data = object_body(handler._body(APPROVAL_LIMIT))
        if data.keys() != {"decision"}:
            return _err(handler, "GET", 400, "invalid_request")
        return _run_write(handler, hub, epoch, lambda: hub.resolve_external_approval(
            aid, data["decision"], expected_epoch=epoch, owner_on_loopback=owner_on_loopback))
    return _err(handler, method, 404, "not_found")
