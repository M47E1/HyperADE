"""Hub-side decision inbox filtering, ingestion, and two-phase settlement."""

from contextlib import nullcontext, suppress
import json
import logging
import sqlite3
from urllib.parse import quote, unquote

from hyperade_adapter_base import AdapterError, utc_now
from hyperade_adapter_base.blocks import redact
from hyperade_adapter_codex.approvals import blocked_prompt, has_prompt_content, has_secret
from hyperade_protocol import decode_json, encode_json
from hyperade_state_store import inbox, rooms, tasks

from .local import UnavailableNode
from .remote import JSON, JSON_LIMIT, PREFIX, reply

logger = logging.getLogger(__name__)
gateway_logger = logging.getLogger("hyperade_hub_gateway.gateway")

_DECISIONS = ("accept", "decline", "cancel", "answer")
_TERMINAL = {"accept": "accepted", "decline": "declined", "cancel": "cancelled", "answer": "accepted"}
_EXT_TERMINAL = {"approved": "accepted", "denied": "declined", "cancelled": "cancelled"}
_APPROVAL_EVENTS = frozenset({"turn.approval_required", "turn.question"})
_TURN_ENDS = frozenset({"turn.completed", "turn.failed", "turn.stopped"})
_FINISHED = ("DONE", "ABORTED")


class ApprovalSettlementError(AdapterError):
    """Carry the inbox receipt through the external approval HTTP boundary."""

    def __init__(self, status, payload):
        super().__init__(status, payload["error"], payload["error"])
        self.payload = payload


class _ProjectionFailed(Exception):
    """Dispatch succeeded. A local error must never reopen the claim."""


def _in_progress(status):
    return {"ok": False, "error": "approval_in_progress", "status": status,
            "in_progress": True, "already_settled": False}


def _inbox_unavailable():
    return {"ok": False, "error": "inbox_unavailable", "action_completed": False,
            "projection_confirmed": False, "already_settled": False}


def _native_prompt(payload):
    # Distinguish actual prompts from legacy ID-only references and POST receipts.
    return bool(payload.get("filtered") or payload.get("truncated") or payload.get("has_secret")
                or "method" in payload or "itemId" in payload or "questions" in payload or "command" in payload)


def sanitize_approval_payload(payload):
    """Sanitize an approval/question payload dict; return (payload, filtered)."""
    if not isinstance(payload, dict):
        return payload, False
    cleaned, hit = inbox.sanitize_value(payload, extra_redact=redact)
    if hit or (_native_prompt(payload) and blocked_prompt(payload)):
        return dict(cleaned, filtered=True), True
    return payload, False


def sanitize_event(event):
    """Sanitize approval/question events before entering SSE, SQLite, outbox, or search."""
    if not isinstance(event, dict):
        return event, False
    kind = event.get("type")
    payload = event.get("payload")
    if (kind in _APPROVAL_EVENTS or kind == "approval.external") and isinstance(payload, dict):
        clean, filtered = sanitize_approval_payload(payload)
        if clean is not payload or filtered:
            return dict(event, payload=clean), filtered
        return event, False
    if kind == "thread.updated" and isinstance(payload, dict) and isinstance(payload.get("pending_approvals"), list):
        updated, changed = _sanitize_pending_list(payload["pending_approvals"])
        if changed:
            return dict(event, payload=dict(payload, pending_approvals=updated)), True
    return event, False


def _sanitize_pending_list(items):
    changed = False
    out = []
    for entry in items:
        clean, hit = sanitize_approval_payload(entry)
        if hit or clean is not entry:
            changed = True
        out.append(clean)
    return out, changed


def sanitize_thread_detail(result, data):
    """Sanitize pending_approvals in GET thread detail before returning or indexing."""
    if not isinstance(data, dict) or not isinstance(data.get("pending_approvals"), list):
        return result, data
    updated, changed = _sanitize_pending_list(data["pending_approvals"])
    if not changed:
        return result, data
    clean_data = dict(data, pending_approvals=updated)
    raw = encode_json(clean_data)
    headers = dict(result[1])
    for key in list(headers):
        if key.lower() == "content-length":
            headers[key] = str(len(raw))
    return (result[0], headers, raw), clean_data


def _extract_fields(payload):
    is_question = payload.get("method") == "item/tool/requestUserInput" or bool(payload.get("questions"))
    kind = "question" if is_question else "approval"
    tool = payload.get("tool_call")
    title = (
        payload.get("title")
        or (tool.get("title") if isinstance(tool, dict) else None)
        or payload.get("method")
    )
    summary = None
    for key in ("summary", "message", "reason", "text", "body", "grantRoot"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            summary = val
            break
    if summary is None:
        cmd = payload.get("command")
        if isinstance(cmd, str) and cmd.strip():
            summary = cmd
        elif isinstance(cmd, list) and all(isinstance(part, str) for part in cmd) and cmd:
            summary = " ".join(cmd)
    if summary is None and isinstance(payload.get("questions"), list):
        for q in payload["questions"]:
            if isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"].strip():
                summary = q["question"]
                break
    options = payload.get("questions") if is_question and isinstance(payload.get("questions"), list) else (
        payload.get("options") if isinstance(payload.get("options"), list) else []
    )
    risk = payload.get("risk_level") if isinstance(payload.get("risk_level"), str) else "normal"
    return kind, title, summary, options, risk


def broadcast_inbox_updated(hub, count=None):
    """Publish inbox.updated with current pending_count. Never call while holding DB lock."""
    try:
        with hub.lock:
            if hub.demo_mode or hub.closed.is_set() or hub.store is None:
                return
            if count is None:
                with hub.store.transaction() as db:
                    count = inbox.pending_count(db)
            hub.log.add({
                "type": "inbox.updated", "ts": utc_now(), "node_id": "hub",
                "adapter_id": "system", "payload": {"pending_count": int(count)},
            })
    except sqlite3.Error:
        logger.warning("Could not persist inbox.updated event")


def _task_run(db, key, generation):
    return db.execute(
        """SELECT t.id AS task_id, state, t.turn_count, c.turn_id, t.turn_seq, t.node_instance_id,
                  t.created_at, updated_at, approval_ids, resolved_ids, started_seq,
                  r.request_id AS dispatch_id, r.task_id IS NOT NULL AS confirmed
           FROM tasks t JOIN task_runs c ON c.task_id=t.id
           LEFT JOIN task_receipts r ON r.task_id=t.id AND r.turn_count=t.turn_count
           WHERE node_id=? AND adapter_id=? AND thread_id=? AND node_generation=? AND revoked=0""",
        (*key, generation),
    ).fetchone()


_UNSET = object()
_EVIDENCE_FIELDS = ("turn_seq", "node_instance_id", "epoch", "turn_count", "room_epoch", "seat_epoch", "node_generation")


def turn_evidence(payload, turn_count=None):
    """Validate optional wire fields once; return a canonical hashable vector, or None."""
    if (any(k in payload and type(payload[k]) is not int for k in ("turn_seq", "epoch", "turn_count", "room_epoch", "seat_epoch"))
            or turn_count and payload.get("epoch", turn_count) != turn_count
            or any(k in payload and (not isinstance(payload[k], str) or not payload[k].strip())
                   for k in ("turn_id", "turnId", "node_instance_id"))
            or "turn_id" in payload and "turnId" in payload and payload["turn_id"] != payload["turnId"]
            or "node_generation" in payload and not isinstance(payload["node_generation"], str)):
        return None
    tid = payload["turn_id"] if "turn_id" in payload else payload.get("turnId", _UNSET)
    return (tid, *(payload.get(k, _UNSET) for k in _EVIDENCE_FIELDS))


def valid_turn_evidence(payload, turn_count=None):
    """Validate optional wire fields before coalescing IDs or merging approval filters."""
    return turn_evidence(payload, turn_count) is not None


def _matches_run(run, payload):
    ev = turn_evidence(payload, run["turn_count"] if run is not None else None)
    if ev is None or run is None:
        return ev is not None
    tid, seq, instance = ev[:3]
    seq = run["turn_seq"] if seq is _UNSET else seq
    # Native steer advances the node sequence without starting a new turn.
    return not (tid is not _UNSET and run["turn_id"] and tid != run["turn_id"]
                or instance is not _UNSET and run["node_instance_id"] and instance != run["node_instance_id"]
                or type(seq) is not int or seq < run["turn_seq"])


def _current_epoch(run, payload):
    ep = payload.get("epoch")
    return max(1, run["turn_count"]) if run else (ep if type(ep) is int and ep > 0 else 1)


def _upsert_adapter(db, key, epoch, req_id, payload, *, filtered=False):
    item_kind, title, summary, options, risk = _extract_fields(payload)
    return inbox.upsert_pending(
        db, source="adapter", kind=item_kind, node_id=key[0], adapter_id=key[1],
        thread_id=key[2], epoch=epoch, request_id=req_id, title=title, summary=summary,
        options=options, risk_level=risk, filtered=filtered or blocked_prompt(payload), extra_redact=redact,
    )


def _redact_room_prompts(db, item_ids):
    """Mask pending and claimed prompts without changing their status or handlers."""
    tools = rooms.ALWAYS_ASK_TOOLS
    names = ",".join("?" for _ in tools)
    return db.executemany(
        f"""UPDATE decision_items SET filtered=1, summary='[redacted]', options_json='[]',
                   title=CASE WHEN title IN ({names}) THEN title ELSE 'Filtered approval' END
            WHERE id=? AND source='room' AND status IN ('pending', 'resolving') AND filtered=0""",
        ((*tools, item_id) for item_id in item_ids),
    ).rowcount > 0


def _blocked_when_filtered(decision, reason, answer, structured):
    has_answer = answer is not None and answer != "" and answer != {}
    return (decision in ("accept", "answer") or structured or has_answer
            or bool(reason and inbox.contains_sensitive(reason, extra_redact=redact)))


def _room_prompt(hub, turn, key, req_id, payload, *, filtered=False):
    """Register after the ingestion transaction closes. Keep native IDs off the Room ledger."""
    kind, title, summary, options, _ = _extract_fields(payload)
    tool = payload.get("tool_call")
    name = (payload.get("tool_name") or payload.get("tool") or
            (tool.get("name") if isinstance(tool, dict) else None) or title)
    if name == "AskUserQuestion":
        kind = "question"
    if not isinstance(name, str) or not name.strip():
        name = "Question" if kind == "question" else "Tool approval"
    filtered = filtered or turn.is_filtered(req_id) or blocked_prompt(payload)

    def forward(item, decision, reason, answer):
        def check_filter():
            with hub.lock:
                if turn.is_filtered(req_id) and _blocked_when_filtered(
                        decision, reason, answer, item.get("_structured_decision", False)):
                    raise AdapterError(403, "filtered_decision_blocked", "Filtered Room decision")

        check_filter()
        wire = _map_adapter_decision(item, decision, answer)
        terminal = _adapter_terminal(item, wire, decision)
        # The guard just reverified the receipt; the native thread may have been renamed since registration.
        live_key = (*key[:2], turn.task_thread_id or key[2])
        target = "threads/" + quote(live_key[2], safe="") + "/approve"
        # Do not recurse through task_request: the Room item already owns the claim.
        with hub.log.command((live_key, req_id)) as since:
            receipt = hub.room_runner._request(turn.seat, "POST", target, {"request_id": req_id, "decision": wire},
                                               node=turn.node, before_send=check_filter)
            if _negative_receipt(receipt):
                return receipt

            def project(db):
                run = _task_run(db, live_key, turn.generation)
                if run and run["dispatch_id"] == turn.request_id:
                    tasks.answer(db, live_key, req_id, since=since, node_generation=turn.generation)

            try:
                with hub.lock:
                    hub.log.project(project, node_id=live_key[0], node_generation=turn.generation)
                    hub.room_runner._submit(turn)
            except Exception as exc:
                logger.warning("Room approval succeeded but its projection failed")
                raise _ProjectionFailed from exc
        return {"terminal": terminal}

    item = hub.request_room_tool_decision(
        *turn.key, name if not filtered or name in rooms.ALWAYS_ASK_TOOLS else "Filtered approval",
        **turn.guards, turn=turn, request_id=req_id, kind=kind, summary=summary,
        options=options, filtered=filtered, handler=forward)
    turn.decisions[req_id] = item["id"]
    return item


def sync_thread_detail(hub, key, generation, detail, read_started, *, replay=False):
    """Project only a sanitized, explicit list from the same live thread and turn."""
    pending = detail.get("pending_approvals")
    if not isinstance(pending, list) or detail.get("id", key[2]) != key[2]:
        return
    prompts, cancelled_room = [], []
    try:
        with hub.store.transaction() as db:
            run = _task_run(db, key, generation)
            if not replay and run and run["updated_at"] > read_started:
                return
            if hub.room_runner.starting_turn(db, key, generation, run):
                meta = {k: v for k, v in detail.items() if k not in ("messages", "pending_approvals")}
                for entry in pending:
                    req_id = entry.get("request_id") or entry.get("approval_id")
                    if isinstance(req_id, str) and req_id:
                        def replay_entry(confirmed, filtered, entry=entry):
                            prompt = dict(entry, filtered=True) if filtered else entry
                            tid = confirmed.task_thread_id
                            sync_thread_detail(hub, (*key[:2], tid), generation,
                                               dict(meta, id=tid, pending_approvals=[prompt]),
                                               read_started, replay=True)
                        hub.room_runner.defer_prompt(key, generation, req_id, replay_entry,
                                                     blocked_prompt(entry), meta, entry, db=db, run=run)
                return
            turn = hub.room_runner.decision_turn(key, generation, run, detail)
            if replay and (not turn or run["state"] in _FINISHED):
                return
            epoch = _current_epoch(run, detail)
            known = {}
            if run and run["state"] in _FINISHED:
                # Another Hub may have started the current turn. Retain the instance and
                # sequence fence, but don't bind new prompts to our finished task.
                # Reuse known epochs so repeated reads cannot resurrect settled IDs.
                known = dict(db.execute(
                    """SELECT request_id, MAX(epoch) FROM decision_items WHERE source='adapter'
                       AND node_id=? AND adapter_id=? AND thread_id=? AND epoch>=? GROUP BY request_id""",
                    (*key, epoch),
                ))
                epoch = max(known.values(), default=epoch) + 1
                run = dict(run, turn_id=detail.get("turn_id") or detail.get("turnId"), turn_count=0)
                resolved = ()
            else:
                resolved = json.loads(run["resolved_ids"] or "[]") if run else ()
            if not _matches_run(run, detail):
                return
            ids = set()
            changed = False
            complete = not replay  # An early snapshot can prove presence, never absence.
            for entry in pending:
                req_id = entry.get("request_id") or entry.get("approval_id")
                if (not isinstance(req_id, str) or not req_id or not _matches_run(run, entry)
                        or replay and not turn.matches_receipt(detail, entry)):
                    complete = False  # A mismatched/unnamed prompt is not evidence of absence.
                    continue
                if req_id not in resolved:
                    ids.add(req_id)
                    # An ID-only reference must not replace a known turn's original prompt.
                    if not run or _native_prompt(entry) or has_prompt_content(entry) or (
                            turn and (entry.get("tool_name") or entry.get("tool"))):
                        if turn:
                            hub.room_runner.decision_turn(key, generation, run, entry)
                            prompts.append((req_id, entry))
                            continue
                        _, created = _upsert_adapter(db, key, known.get(req_id, epoch), req_id, entry)
                        changed |= created
            if complete and turn:
                cancelled_room = turn.cancel_prompts(db, turn.decisions.keys() - ids, "resolved_upstream", read_started)
            cancelled = complete and inbox.cancel_missing_adapter(
                db, *key, epoch, "resolved_upstream", ids, before=read_started,
            )
        discard_decision_handlers(hub, cancelled_room)
        for req_id, entry in prompts:
            _room_prompt(hub, turn, key, req_id, entry)
    except (rooms.RoomError, AdapterError):
        return
    except sqlite3.Error:
        logger.warning("Could not reconcile decision inbox from thread detail")
        return
    if changed or cancelled or cancelled_room:
        broadcast_inbox_updated(hub)


def observe_published(hub, event, node_generation, *, filtered=False):
    """Project an already-appended live event into decision_items and emit inbox.updated."""
    kind = event.get("type")
    if kind not in _APPROVAL_EVENTS and kind not in _TURN_ENDS and kind != "thread.updated":
        return
    node_id = event.get("node_id")
    adapter_id = event.get("adapter_id")
    thread_id = event.get("thread_id")
    payload = event.get("payload")
    if not (node_id and adapter_id and thread_id and isinstance(payload, dict)):
        return
    if event.get("node_generation", node_generation) != node_generation:
        return
    key = node_id, adapter_id, thread_id
    count = None
    room_turn, cancelled_room = None, []
    try:
        with hub.store.transaction() as db:
            run = _task_run(db, key, node_generation or "")
            if kind in _APPROVAL_EVENTS:
                if hub.room_runner.starting_turn(db, key, node_generation, run):
                    req_id = payload.get("request_id") or payload.get("approval_id")
                    if isinstance(req_id, str):
                        def replay_event(confirmed, blocked):
                            observe_published(hub, dict(event, thread_id=confirmed.task_thread_id),
                                              node_generation, filtered=blocked)
                        hub.room_runner.defer_prompt(key, node_generation, req_id, replay_event,
                                                     filtered or blocked_prompt(payload), payload,
                                                     db=db, run=run, require_identity=False)
                    return
            matches = _matches_run(run, payload)
            if not matches and kind != "thread.updated":
                return
            epoch = _current_epoch(run, payload)
            if kind in _APPROVAL_EVENTS:
                req_id = payload.get("request_id") or payload.get("approval_id")
                if not isinstance(req_id, str) or not req_id:
                    return
                room_turn = hub.room_runner.decision_turn(key, node_generation, run, payload)
                if kind == "turn.approval_required":
                    if not run or run["state"] != "WAITING_APPROVAL" or req_id not in json.loads(run["approval_ids"]):
                        return
                    if (not room_turn and payload.keys() <= {"request_id", "turn_id"}
                            and _legacy_stub(db, hub._peek_node(node_id), run, None)):
                        return  # Leave a proven legacy acknowledgement to the early-receipt path.
                if not room_turn and _upsert_adapter(db, key, epoch, req_id, payload, filtered=filtered)[1]:
                    count = inbox.pending_count(db)
            elif kind in _TURN_ENDS:
                turn = payload.get("turn_id") or payload.get("turnId")
                if run is None or (turn and turn != run["turn_id"]):
                    return  # An unbound end cannot identify a detail-only prompt's turn.
                if inbox.cancel_missing_adapter(db, *key, epoch, kind):
                    count = inbox.pending_count(db)
            else:
                # The new ID can have its own provisional task. Match the rename to the original Room turn.
                if payload.get("initial_thread_id") and _redact_room_prompts(
                        db, hub.room_runner.renamed_prompt_ids(event, node_generation)):
                    count = inbox.pending_count(db)
                resolved = payload.get("resolved_approval_id") if matches else None
                if isinstance(resolved, str) and resolved:
                    # A stale resolution on the same frame must not roll back the alias redaction.
                    with suppress(rooms.StaleEpoch):
                        bound = hub.room_runner.decision_turn(key, node_generation, run, payload)
                        if bound:
                            cancelled_room = bound.cancel_prompts(db, [resolved], "resolved_upstream")
                        if inbox.cancel_by_request(
                            db, "adapter", node_id, adapter_id, thread_id, resolved,
                            reason="resolved_upstream", epoch=epoch, include_resolving=False,
                        ) or cancelled_room:
                            count = inbox.pending_count(db)
        discard_decision_handlers(hub, cancelled_room)
        if room_turn:
            _room_prompt(hub, room_turn, key, req_id, payload, filtered=filtered)
    except (rooms.RoomError, AdapterError):
        return
    except sqlite3.Error:
        logger.warning("Could not update decision inbox from event")
        return
    if count is not None:
        broadcast_inbox_updated(hub, count)


def list_inbox(hub, filters):
    if filters.keys() - {"status", "limit"}:
        raise ValueError("Unexpected inbox filter")
    status = filters.get("status", "pending")
    if status != "all" and status not in inbox.STATUSES:
        raise ValueError("Invalid inbox status")
    raw_limit = filters.get("limit", "50")
    if isinstance(raw_limit, bool):
        raise ValueError("Invalid inbox limit")
    limit = max(1, min(200, int(raw_limit)))
    with hub.lock:
        if hub.demo_mode or hub.store is None:
            return {"items": [], "pending_count": 0}
        with hub.store.transaction() as db:
            return {
                "items": inbox.list_items(db, status=status, limit=limit),
                "pending_count": inbox.pending_count(db),
            }


def record_decision(hub, *, source, kind, node_id, adapter_id, thread_id, request_id,
                    epoch=1, title=None, summary=None, options=None, risk_level="normal",
                    filtered=False, reason="", handler=None):
    with hub.lock:
        if hub.demo_mode or hub.store is None:
            raise AdapterError(409, "inbox_disabled_in_demo", "Decision inbox is disabled in demo mode")
        store = hub.store
    with hub._decision_handlers_lock:
        with store.transaction() as db:
            item, created = inbox.upsert_pending(
                db, source=source, kind=kind, node_id=node_id, adapter_id=adapter_id,
                thread_id=thread_id, epoch=epoch, request_id=request_id, title=title,
                summary=summary, options=options, risk_level=risk_level, filtered=filtered,
                reason=reason, extra_redact=redact,
            )
            count = inbox.pending_count(db) if created else None
        if handler is not None and item["status"] == "pending":
            # Generic callers still supply four-argument callbacks, not a Room binding guard.
            def local_handler(item, decision, reason, answer, *, owner_on_loopback):
                return handler(item, decision, reason, answer)

            hub._decision_handlers[item["id"]] = local_handler if source == "room" else handler
    if created:
        broadcast_inbox_updated(hub, count)
    return item


def discard_decision_handlers(hub, item_ids):
    """Call after commit: registration and claim rollback take the handler lock before SQLite."""
    if item_ids:
        with hub._decision_handlers_lock:
            for item_id in item_ids:
                hub._decision_handlers.pop(item_id, None)


def cancel_decision(hub, item_id=None, *, source=None, node_id=None, adapter_id=None,
                    thread_id=None, request_id=None, reason="cancelled", include_resolving=False):
    if hub.store is None:
        return 0
    popped_ids = []
    with hub.store.transaction() as db:
        if item_id is not None:
            changed, _ = inbox.finalize(db, item_id, "cancelled", reason=reason, extra_redact=redact)
            cancelled = 1 if changed else 0
            popped_ids.append(item_id)
        else:
            if source is None or not all((node_id, adapter_id, thread_id, request_id)):
                raise ValueError("Expected item_id or full decision request identity")
            statuses = "('pending','resolving')" if include_resolving else "('pending')"
            popped_ids = [
                r["id"] for r in db.execute(
                    f"""SELECT id FROM decision_items
                        WHERE source=? AND node_id=? AND adapter_id=? AND thread_id=? AND request_id=?
                          AND status IN {statuses}""",
                    (source, node_id, adapter_id, thread_id, request_id),
                ).fetchall()
            ]
            cancelled = inbox.cancel_by_request(
                db, source, node_id, adapter_id, thread_id, request_id,
                reason=reason, include_resolving=include_resolving,
            )
        count = inbox.pending_count(db) if cancelled else None
    discard_decision_handlers(hub, popped_ids)
    if cancelled:
        broadcast_inbox_updated(hub, count)
    return cancelled


def _canonical_decision(raw):
    if raw in ("accept", "decline", "cancel"):
        return raw
    if isinstance(raw, dict):
        if isinstance(raw.get("optionId"), str) and raw["optionId"]:
            return "answer"
        if "approved" in raw and type(raw["approved"]) is bool:
            return "accept" if raw["approved"] else "decline"
        return "answer"
    raise AdapterError(400, "invalid_request", "Expected a valid approval decision")


def _map_adapter_decision(item, decision, answer):
    adapter = item["adapter_id"]
    options = item.get("options") or []
    if decision == "answer":
        if isinstance(answer, dict):
            if isinstance(answer.get("optionId"), str) and answer["optionId"]:
                return {"optionId": answer["optionId"]}
            if answer and all(
                isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("answers"), list)
                and all(isinstance(a, str) for a in v["answers"]) for k, v in answer.items()
            ):
                return {k: {"answers": list(v["answers"])} for k, v in answer.items()}
            if isinstance(answer.get("answers"), dict):
                return answer["answers"] if adapter == "codex" else answer
            raise AdapterError(400, "invalid_request", "Invalid structured answer payload")
        if isinstance(answer, str) and answer.strip():
            if item["kind"] == "question" and adapter == "codex":
                qid = next((o["id"] for o in options if isinstance(o, dict) and isinstance(o.get("id"), str) and o["id"]), "answer")
                return {qid: {"answers": [answer]}}
            if any(isinstance(o, dict) and isinstance(o.get("optionId"), str) for o in options):
                return {"optionId": answer}
            return {"answers": [answer]}
        raise AdapterError(400, "invalid_request", "Expected non-empty answer string or object")
    if decision == "accept" and isinstance(answer, dict) and "optionId" in answer:
        return {"optionId": answer["optionId"]}
    # Only the native adapter can safely turn an explicit denial into empty Codex answers.
    return decision


def _adapter_terminal(item, wire, decision):
    default = _TERMINAL[decision]
    if not isinstance(wire, dict) or "optionId" not in wire:
        if decision == "accept":
            kinds = [o["kind"] for o in item["options"]
                     if isinstance(o, dict) and "optionId" in o and "kind" in o]
            if kinds and "allow_once" not in kinds:
                raise AdapterError(403, "permanent_approval_forbidden", "No one-time approval available")
        return default
    choice = wire["optionId"]
    if item["adapter_id"] == "codex" and item["kind"] == "question" and isinstance(choice, dict):
        return default  # A Codex question can itself be named "optionId".
    option = next((o for o in item["options"] if isinstance(o, dict) and o.get("optionId") == choice), None)
    if not isinstance(choice, str) or not choice or option is None:
        raise AdapterError(400, "invalid_request", "Unknown permission option")
    kind = option.get("kind")
    if kind in ("allow_always", "allow_forever", "always"):
        raise AdapterError(403, "permanent_approval_forbidden", "Permanent approval is forbidden")
    return "declined" if kind == "deny" or (isinstance(kind, str) and kind.startswith("reject")) else "accepted"


def _release(hub, item, handler=None, *, redact_room=False):
    item_id = item["id"]
    try:
        # A new claimant must not pop the handler between rollback and restoration.
        with hub._decision_handlers_lock:
            if item["source"] == "mcp" and (hub.closed.is_set()
                    or hub.approvals.get(item["request_id"])["status"] != "pending"):
                return False
            with hub.store.transaction() as db:
                released = inbox.release_claim(db, item_id)
                if released and redact_room:
                    _redact_room_prompts(db, (item_id,))
                # A late alias may have filtered the row after the claim snapshot was taken.
                notify = released and item["source"] == "room" and inbox.get_item(db, item_id)["filtered"]
            if released and handler is not None:
                hub._decision_handlers[item_id] = handler
    except (sqlite3.Error, AdapterError):
        logger.warning("Could not release resolving claim for %s", item_id)
        return False
    if notify:
        broadcast_inbox_updated(hub)
    return released


def _finish(hub, item_id, status, reason):
    count = None
    try:
        with hub.store.transaction() as db:
            changed, row = inbox.finalize(db, item_id, status, reason=reason, extra_redact=redact)
            if changed:
                count = inbox.pending_count(db)
    except sqlite3.Error:
        logger.warning("Could not finalize decision item %s", item_id)
        return
    if count is not None:
        broadcast_inbox_updated(hub, count)
    return row["status"] if row else None


def _unconfirmed(hub, item_id, *, completed=True):
    # Only the projection may be repaired. Never release the claim or repeat dispatch.
    state = _finish(hub, item_id, "needs_reconcile", "projection_unconfirmed")
    return reply({"ok": False, "error": "needs_reconcile", "id": item_id,
                  "status": state or "needs_reconcile", "action_completed": completed,
                  "projection_confirmed": False, "already_settled": False}, 503)


def _negative_receipt(receipt):
    return receipt is False or isinstance(receipt, dict) and receipt.get("ok") is False


def _reject_receipt(hub, item, receipt, handler=None):
    # A negative acknowledgement alone does not prove that nothing ran.
    if isinstance(receipt, dict):
        if receipt.get("action_completed") is True:
            return _unconfirmed(hub, item["id"])
        if receipt.get("executed") is False:
            return _dispatch_error(hub, item, 409, "decision_rejected", "", handler)
    return _unconfirmed(hub, item["id"], completed=None)


def _dispatch_error(hub, item, status, code, reason, handler=None):
    blocked = item["source"] == "room" and code == "filtered_decision_blocked"
    if status in (400, 403, 409, 422) and _release(hub, item, handler, redact_room=blocked):
        state = "pending"
    elif status == 404 and item["source"] == "adapter":
        state = _finish(hub, item["id"], "cancelled", "approval_not_found")
    else:
        terminal = "needs_reconcile"
        if item["source"] == "mcp":
            # The authority can be ahead of its queued cancellation callback.
            try:
                snap = hub.approvals.get(item["request_id"])
                terminal = _EXT_TERMINAL.get(snap["status"], terminal)
            except AdapterError:
                pass
        state = _finish(hub, item["id"], terminal, reason or code)
    if state == "needs_reconcile":
        code = state
    return reply({"ok": False, "error": code, "status": state, "reason_forwarded": False},
                 status if 400 <= status <= 599 else 502)


def _error_receipt(raw):
    try:
        body = decode_json(raw, max_bytes=JSON_LIMIT)
        if isinstance(body, dict):
            code = body.get("error")
            completed = body.get("action_completed") is True or body.get("executed") is True
            return (code if isinstance(code, str) and code else "node_rejected"), completed
    except ValueError:
        pass
    return "node_rejected", False


def resolve_inbox_request(hub, item_id, payload, *, expected_epoch=None, owner_on_loopback=False):
    if payload.keys() - {"decision", "reason", "answer"} or "decision" not in payload:
        raise ValueError("Expected decision and optional reason/answer")
    decision = payload["decision"]
    reason = payload.get("reason", "")
    answer = payload.get("answer")
    if decision not in _DECISIONS:
        raise ValueError("Invalid decision")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 1000):
        raise ValueError("reason must be a string up to 1000 characters")
    if answer is not None and not isinstance(answer, (str, dict)):
        raise ValueError("answer must be a string or object")
    return resolve_decision(
        hub, item_id, decision, reason=reason or "", answer=answer, expected_epoch=expected_epoch,
        owner_on_loopback=owner_on_loopback,
    )


def _recover_adapter_prompt(db, key, generation, run, req_id):
    # The task projection and event commit together, before the inbox mirror.
    # Recover filtering and ACP choices from that event, never from the POST.
    rows = db.execute(
        """SELECT type, payload_json FROM events WHERE node_id=? AND adapter_id=? AND thread_id=?
           AND node_generation=? AND seq>=? AND type IN ('turn.approval_required','turn.question','thread.updated')
           ORDER BY seq DESC""",
        (*key, generation, run["started_seq"] or 0),
    )
    prompt = None
    bare_event = False
    has_list = False
    for kind, raw in rows:
        payload = json.loads(raw).get("payload")
        if not isinstance(payload, dict) or not _matches_run(run, payload):
            continue
        if kind == "thread.updated" and isinstance(payload.get("pending_approvals"), list):
            has_list = True
        entries = (payload,) if kind in _APPROVAL_EVENTS else payload.get("pending_approvals") or ()
        for entry in entries:
            if (isinstance(entry, dict) and (entry.get("request_id") or entry.get("approval_id")) == req_id
                    and _matches_run(run, entry)):
                clean, filtered = sanitize_approval_payload(entry)
                if not filtered and not has_prompt_content(clean):
                    if kind == "turn.approval_required" and entry.keys() <= {"request_id", "turn_id"}:
                        bare_event = True
                    continue
                if filtered or kind in _APPROVAL_EVENTS:
                    return clean, False
                # A later thread summary may contain only the ID. Do not let it
                # mask the original prompt's filtered flag or permission choices.
                if not prompt:
                    prompt = clean
    return prompt, bare_event and not has_list  # The retained task may outlive its event.


def _legacy_stub(db, node, run, detail):
    """Only the unadvertised local stub can acknowledge a bare event without a pending list."""
    if (not isinstance(node, UnavailableNode) or node.adapters or not run["turn_id"]
            or run["node_instance_id"] or run["turn_seq"] or run["started_seq"] is None):
        return False
    if detail is not None:
        return detail == {"ok": True}  # A bare acknowledgement, not thread detail.
    # Skip the read only for a confirmed pre-instance start receipt on this turn.
    return db.execute(
        """SELECT 1 FROM task_receipts WHERE task_id=? AND turn_count=?
           AND turn_id=? AND node_instance_id='' AND turn_seq IS NULL""",
        (run["task_id"], run["turn_count"], run["turn_id"]),
    ).fetchone() is not None


def resolve_approve_route(hub, node_id, node, target, headers, body, request, *, expected_epoch=None,
                          owner_on_loopback=False):
    """Only a legacy node without a pending-list contract may take an early receipt."""
    if hub.store is None:
        return reply({"error": "inbox_unavailable"}, 503)
    req_id = request.get("request_id")
    if not isinstance(req_id, str) or not req_id.strip() or inbox.contains_sensitive(req_id, extra_redact=redact):
        return reply({"error": "not_found"}, 404)
    raw_decision = request.get("decision")
    canonical = _canonical_decision(raw_decision)
    _, adapter, _, thread, _ = target.removeprefix(PREFIX + "/").split("/")
    key = node_id, adapter, unquote(thread)

    def lookup(detail=None):
        with hub.lock:
            hub._ensure_node(node_id, node)
            generation = hub._node_generation(node_id)
            if generation is None:
                raise AdapterError(409, "node_changed", "Target node is no longer active")
            with hub.store.transaction() as db:
                run = _task_run(db, key, generation)
                if hub.room_runner.starting_turn(db, key, generation, run):
                    raise AdapterError(409, "unconfirmed_receipt", "Room turn not yet confirmed")
                try:
                    turn = hub.room_runner.decision_turn(key, generation, run, {})
                except rooms.FullAccessLocalOnly as exc:
                    raise AdapterError(403, exc.code, "Local owner required") from None
                except rooms.RoomError:
                    raise AdapterError(409, "stale_epoch", "Room turn is no longer active") from None
                if turn:
                    if req_id in turn.decisions:
                        return inbox.get_item(db, turn.decisions[req_id]), False
                    if detail is None:
                        return None, False  # Live detail must also enter through the Room gate.
                    raise AdapterError(404, "not_found", "No pending Room approval")
                row = inbox.find_adapter_item(db, *key, req_id)
                if not run or (row and row["epoch"] == run["turn_count"]):
                    return row, False
                if run["state"] in _FINISHED:
                    if (row and row["epoch"] > run["turn_count"]) or (not row and detail is None):
                        return row, False
                elif run["state"] == "RUNNING" and not row:
                    # tasks.answer can itself create an unbound run for a legacy receipt.
                    if detail is None or (run["started_seq"] is None and not run["turn_id"]
                                          and not run["node_instance_id"] and not run["turn_seq"]
                                          and req_id in json.loads(run["resolved_ids"])):
                        return None, False
                elif run["state"] == "WAITING_APPROVAL" and req_id in json.loads(run["approval_ids"]):
                    prompt, bare = _recover_adapter_prompt(db, key, generation, run, req_id)
                    if prompt is not None:
                        return _upsert_adapter(db, key, run["turn_count"], req_id, prompt)[0], False
                    if bare and _legacy_stub(db, node, run, detail):
                        return None, True
                    if detail is None:
                        return None, False
                raise AdapterError(404, "not_found", "No pending approval")

    row, stub = lookup()
    if row is None and not stub:
        # An early answer can precede SSE. Check live detail outside all locks,
        # then recheck the mirror in case an approval arrived during that read.
        detail = None
        try:
            result, detail = hub.read_agent(node_id, node, target.removesuffix("/approve"))
            status = result[0]
        except AdapterError as exc:
            status = exc.status
        except TimeoutError:
            status = 504
        except (OSError, ValueError):
            status = 502
        if status in (408, 504):
            return reply({"error": "node_timeout"}, 504)
        if status not in (200, 404):
            return reply({"error": "request_failed"}, 502)
        if status == 404 or detail is None:
            return reply({"error": "not_found"}, 404)
        row, _ = lookup(detail)
        if row is None and ("pending_approvals" in detail or detail.get("id", key[2]) != key[2]):
            return reply({"error": "not_found"}, 404)
        # NodeApp.get_thread always adds envelope turn_seq/node_instance_id; NodeApp._check_approval
        # inspects raw adapter.get_thread() for adapter-level turn_seq without blocking legacy stubs.
        meta = {k: v for k, v in detail.items() if k != "messages"}
        bound_turn = bool(detail.get("turn_id") or detail.get("turnId"))
        native_or_flag = (any(detail.get(k) for k in ("filtered", "truncated", "has_secret"))
                          or any(k in detail for k in ("questions", "method", "command", "tool_call", "options")))
        if (row is None and raw_decision not in ("decline", "cancel")
                and (bound_turn or has_secret(meta) or native_or_flag or (_native_prompt(detail) and blocked_prompt(detail)))):
            return reply({"error": "filtered_decision_blocked"}, 403)
    if row is None:
        if isinstance(raw_decision, dict) and "optionId" in raw_decision:
            return reply({"error": "not_found"}, 404)
        if sanitize_approval_payload(request)[1]:
            return reply({"error": "filtered_decision_blocked"}, 403)
        with hub.log.ready:
            if hub.log.approving.count((key, req_id)) > 1:
                return reply({"error": "approval_in_progress"}, 409)
        return None
    return resolve_decision(
        hub, row["id"], canonical, expected_epoch=expected_epoch, raw_decision=raw_decision,
        raw_body=body, node=node, target=target, headers=headers, allow_legacy_response=True,
        owner_on_loopback=owner_on_loopback, answer=raw_decision if canonical == "answer" else None,
    )


def resolve_decision(hub, item_id, decision, *, reason="", answer=None, expected_epoch=None,
                     raw_decision=None, raw_body=None, node=None, target=None, headers=None,
                     allow_legacy_response=False, owner_on_loopback=False):
    """Unified two-phase settlement shared by /approve, /api/inbox/{id}/resolve, and MCP."""
    if not isinstance(item_id, str) or not item_id:
        raise ValueError("Invalid decision item ID")
    if decision not in _DECISIONS:
        raise ValueError("Invalid decision")
    if reason is None:
        reason = ""
    if not isinstance(reason, str) or len(reason) > 1000:
        raise ValueError("reason must be a string up to 1000 characters")
    if answer is not None and not isinstance(answer, (str, dict)):
        raise ValueError("answer must be a string or object")
    terminal = _TERMINAL[decision]

    with hub.write_scope(expected_epoch=expected_epoch, allow_demo=False,
                         demo_error=("inbox_disabled_in_demo", 409, "Decision inbox is disabled in demo mode")):
        if hub.store is None:
            return reply(_inbox_unavailable(), 503)
        # Phase 1: short SQLite transaction ONLY (no Hub lock, no network I/O).
        wire_decision = raw_decision
        try:
            with hub.store.transaction() as db:
                existing = inbox.get_item(db, item_id)
                if existing is None:
                    return reply({"error": "not_found"}, 404)
                if existing["status"] != "pending":
                    claimed, item = False, existing
                else:
                    if existing["source"] == "mcp":
                        if decision == "answer":
                            return reply({"error": "invalid_request"}, 400)
                        if decision == "cancel" and not owner_on_loopback:
                            return reply({"error": "local_approvals_only"}, 403)
                    if existing["filtered"] and _blocked_when_filtered(
                            decision, reason, answer, isinstance(raw_decision, dict)):
                        return reply({"error": "filtered_decision_blocked"}, 403)
                    if existing["source"] == "adapter":
                        if raw_decision is None:
                            wire_decision = _map_adapter_decision(existing, decision, answer)
                        terminal = _adapter_terminal(existing, wire_decision, decision)
                    claimed, item = inbox.claim_resolving(db, item_id)
        except sqlite3.Error:
            return reply(_inbox_unavailable(), 503)
        if not claimed:
            if item is None:
                return reply({"error": "not_found"}, 404)
            if item["status"] not in inbox.TERMINAL_STATUSES:
                return reply(_in_progress(item["status"]), 409)
            if item["source"] == "room" and item["status"] == "cancelled":
                discard_decision_handlers(hub, [item_id])
                return _missing_room_handler()
            if item["status"] == "needs_reconcile":
                return reply({"ok": False, "error": "needs_reconcile", "status": "needs_reconcile",
                              "already_settled": True, "projection_confirmed": False},
                             503 if allow_legacy_response else 200)
            return reply({"ok": True, "already_settled": True, "status": item["status"]}, 200)

        # Phase 2 & 3: strictly outside DB lock and Hub lock during dispatch.
        try:
            if item["source"] == "adapter":
                return _settle_adapter(
                    hub, item, terminal, reason, wire_decision,
                    raw_body=raw_body, node=node, target=target, headers=headers,
                    allow_legacy_response=allow_legacy_response,
                )
            if item["source"] == "room" and isinstance(raw_decision, dict):
                item["_structured_decision"] = True  # Preserve only the wire shape across the handler guard.
            return _settle_local_source(hub, item, decision, terminal, reason, answer,
                                        owner_on_loopback=owner_on_loopback)
        except _ProjectionFailed:
            return _unconfirmed(hub, item_id, completed=True)
        except Exception as exc:
            timeout = isinstance(exc, TimeoutError)
            return _dispatch_error(hub, item, 504 if timeout else 502,
                                   "node_timeout" if timeout else "dispatch_failed", reason)


def _settle_adapter(hub, item, terminal, reason, wire_decision, *,
                    raw_body, node, target, headers, allow_legacy_response):
    item_id = item["id"]
    node_id, adapter, thread, req_id = item["node_id"], item["adapter_id"], item["thread_id"], item["request_id"]
    with hub.lock:
        if node is None:
            route_path = f"/api/nodes/{node_id}/agents/{adapter}/threads/{quote(thread, safe='')}/approve"
            node, target = hub.route_node("POST", route_path, "")
        node_gen = hub._node_generation(node_id)
    if node is None or node_gen is None:
        return _dispatch_error(hub, item, 502, "node_unavailable", reason)
    try:
        hub._ensure_node(node_id, node)
        # Even a previously mirrored adapter item must not bypass an unresolved Room dispatch.
        with hub.lock:
            if hub.room_runner._isolated:
                key = node_id, adapter, thread
                with hub.store.transaction() as db:
                    run = _task_run(db, key, node_gen)
                    if hub.room_runner.starting_turn(db, key, node_gen, run):
                        raise AdapterError(409, "unconfirmed_receipt", "Room turn not yet confirmed")
    except AdapterError as exc:
        status = 409 if exc.code == "unconfirmed_receipt" else 502
        failure = _dispatch_error(hub, item, status, exc.code, reason)
        return reply({"error": exc.code}, exc.status) if allow_legacy_response else failure

    body = raw_body if raw_body is not None else encode_json({"request_id": req_id, "decision": wire_decision})
    hdrs = dict(headers) if headers is not None else {"Content-Type": JSON, "Content-Length": str(len(body))}
    approval = ((node_id, adapter, thread), req_id)
    # The thread route has already registered this command during its lookup.
    with (nullcontext(hub.log.cursor()) if allow_legacy_response else hub.log.command(approval)) as since:
        try:
            result = node.request("POST", target, hdrs, body)
        except AdapterError as exc:
            failure = _dispatch_error(hub, item, exc.status, exc.code, reason)
            return reply({"error": exc.code}, exc.status) if allow_legacy_response else failure

        status = result[0]
        if 200 <= status < 300:
            receipt = decode_json(result[2], max_bytes=JSON_LIMIT)
            if _negative_receipt(receipt):
                return _reject_receipt(hub, item, receipt)
            projected_status = None
            with hub.lock:
                same_node = (
                    not hub.demo_mode and not hub.closed.is_set()
                    and hub._node(node_id, False) is node and hub._node_generation(node_id) == node_gen
                )
                if same_node:
                    def project(db):
                        nonlocal projected_status
                        tasks.answer(db, *approval, since=since, node_generation=node_gen)
                        if settle_approval:
                            _, row = inbox.finalize(db, item_id, terminal, reason=reason, extra_redact=redact)
                            projected_status = row["status"] if row else None

                    try:
                        # EventLog.add can replay even without hub.lock. Disarm settlement
                        # under the queue lock so retries project only the task receipt.
                        with hub.log.ready:
                            settle_approval = True
                            try:
                                hub.log.project(project, node_id=node_id, node_generation=node_gen)
                            finally:
                                settle_approval = False
                    except Exception as exc:
                        if isinstance(exc, sqlite3.Error):
                            gateway_logger.warning("Node command succeeded; retrying its task projection")
                            hub._wake_reconciler()
                        raise _ProjectionFailed from exc
            if same_node:
                settled = projected_status
                broadcast_inbox_updated(hub)
            else:
                settled = _finish(hub, item_id, terminal, reason)
            if settled != terminal:
                return _unconfirmed(hub, item_id)
            if allow_legacy_response:
                return result
            return reply({"ok": True, "id": item_id, "status": terminal, "already_settled": False, "reason_forwarded": False}, 200)
        code, completed = _error_receipt(result[2])
        if completed:
            return _unconfirmed(hub, item_id)
        if not 400 <= status < 500:
            code = f"node_http_{status}"
        failure = _dispatch_error(hub, item, status, code, reason)
        return result if allow_legacy_response else failure


def _missing_room_handler():
    return reply({"ok": False, "error": "decision_handler_missing", "status": "cancelled",
                  "already_settled": True, "reason_forwarded": False}, 409)


def _settle_local_source(hub, item, decision, terminal, reason, answer, *, owner_on_loopback=False):
    item_id = item["id"]
    with hub._decision_handlers_lock:
        handler = hub._decision_handlers.pop(item_id, None)
    if handler is None:
        if item["source"] == "mcp":
            return _dispatch_error(hub, item, 503, "mcp_handler_missing", reason)
        if _finish(hub, item_id, "cancelled", "decision_handler_missing") != "cancelled":
            return _unconfirmed(hub, item_id, completed=False)
        return _missing_room_handler()
    try:
        if item["source"] == "room":
            outcome = handler(item, decision, reason, answer, owner_on_loopback=owner_on_loopback)
        else:
            outcome = handler(item, decision, reason, answer)
    except rooms.RoomError as exc:
        if isinstance(exc, rooms.FullAccessLocalOnly) and owner_on_loopback is not True:
            # The local owner can retry. Denial for the owner means the seat is no longer local.
            return _dispatch_error(hub, item, 403, exc.code, reason, handler)
        state = _finish(hub, item_id, "cancelled", exc.code)
        if state != "cancelled":
            return _unconfirmed(hub, item_id, completed=False)
        return reply({"ok": False, "error": exc.code, "status": state,
                      "already_settled": True, "reason_forwarded": False}, exc.status)
    except AdapterError as exc:
        return _dispatch_error(hub, item, exc.status, exc.code, reason, handler)
    if _negative_receipt(outcome):
        return _reject_receipt(hub, item, outcome, handler)
    outcome = outcome if isinstance(outcome, dict) else {}
    reason_forwarded = bool(outcome.get("reason_forwarded", False))
    final_status = outcome.get("terminal", terminal)
    if final_status == "needs_reconcile":
        return _unconfirmed(hub, item_id, completed=outcome.get("action_completed"))
    settled = _finish(hub, item_id, final_status, reason)
    if settled != final_status:
        return _unconfirmed(hub, item_id, completed=not outcome.get("already_settled"))
    if outcome.get("already_settled"):
        return reply({"ok": True, "already_settled": True, "status": final_status}, 200)
    return reply({"ok": True, "id": item_id, "status": final_status, "already_settled": False, "reason_forwarded": reason_forwarded}, 200)


def _mcp_already_settled(hub, approval_id):
    cur = hub.approvals.get(approval_id)
    return {"already_settled": True, "terminal": _EXT_TERMINAL[cur["status"]]}


def sync_external_approval(hub, item):
    """Mirror ExternalApprovalStore lifecycle into decision_items; return (clean_item, filtered)."""
    clean, filtered = sanitize_approval_payload(item)
    if hub.store is None:
        return clean, filtered
    aid = item["id"]
    status = item["status"]
    try:
        if status == "pending":
            summary = clean.get("summary") or ""
            cmd = clean.get("command")
            if isinstance(cmd, str) and cmd:
                summary = f"{summary}\n{cmd}" if summary else cmd

            def _handler(_row, decision, _reason, _answer):
                try:
                    if decision == "cancel":
                        status = hub.approvals.cancel(aid)["status"]
                        if status != "cancelled":
                            return {"already_settled": True, "terminal": _EXT_TERMINAL[status]}
                    else:
                        hub.approvals.respond(aid, "approve" if decision == "accept" else "deny")
                except AdapterError as exc:
                    if exc.code == "approval_already_resolved":
                        return _mcp_already_settled(hub, aid)
                    raise
                return {"reason_forwarded": False}

            record_decision(
                hub, source="mcp", kind="approval", node_id="hub", adapter_id="mcp",
                thread_id="mcp", request_id=aid, title=clean.get("title"), summary=summary,
                risk_level=clean.get("risk_level") or "normal", filtered=filtered, handler=_handler,
            )
        else:
            terminal = _EXT_TERMINAL.get(status, "cancelled")
            if terminal == "cancelled":
                cancel_decision(hub, source="mcp", node_id="hub", adapter_id="mcp",
                                thread_id="mcp", request_id=aid, reason="cancelled", include_resolving=True)
            else:
                count = None
                pop_id = None
                with hub.store.transaction() as db:
                    row = inbox.get_by_request(db, source="mcp", node_id="hub", adapter_id="mcp",
                                               thread_id="mcp", request_id=aid)
                    if row is not None and row["status"] == "pending":
                        claimed, _ = inbox.claim_resolving(db, row["id"])
                        if claimed:
                            changed, _ = inbox.finalize(db, row["id"], terminal, reason=status)
                            if not changed:
                                inbox.finalize(db, row["id"], "needs_reconcile", reason="projection_unconfirmed")
                            count = inbox.pending_count(db)
                            pop_id = row["id"]
                if pop_id is not None:
                    with hub._decision_handlers_lock:
                        hub._decision_handlers.pop(pop_id, None)
                if count is not None:
                    broadcast_inbox_updated(hub, count)
    except (sqlite3.Error, AdapterError):
        logger.warning("Could not sync external approval %s to decision inbox", aid)
    return clean, filtered


def _external_mirror(hub, snap):
    """Check the canonical server ID, also when cancellation used a client ID."""
    def read():
        with hub.store.transaction() as db:
            return inbox.get_by_request(db, source="mcp", node_id="hub", adapter_id="mcp",
                                        thread_id="mcp", request_id=snap["id"])

    expected = _EXT_TERMINAL.get(snap["status"], "pending")
    row = None
    if hub.store is not None:
        try:
            row = read()
            if (row is None and expected == "pending"
                    or row and row["status"] == "pending" and expected != "pending"):
                sync_external_approval(hub, snap)
                row = read()
        except sqlite3.Error:
            logger.warning("Could not read external approval mirror")
            row = None
    if row is None and expected == "pending":
        raise ApprovalSettlementError(503, dict(_inbox_unavailable(), status="pending"))
    if row and row["status"] == "resolving":
        raise ApprovalSettlementError(409, _in_progress("resolving"))
    if not row or row["status"] != expected:
        raise ApprovalSettlementError(503, {
            "ok": False, "error": "needs_reconcile", "status": "needs_reconcile",
            "action_completed": expected != "pending", "projection_confirmed": False,
            "already_settled": bool(row and row["status"] == "needs_reconcile"),
        })
    return row


def cancel_external_approval(hub, approval_id):
    # A lost client must revoke a pending grant before any wait on the mirror.
    snap = hub.approvals.cancel(approval_id)
    with hub.lock:
        _external_mirror(hub, snap)
    return snap


def resolve_external_approval(hub, approval_id, decision, *, expected_epoch=None, owner_on_loopback=False):
    """Route POST /api/approvals/external/{id}/respond through unified settlement."""
    with hub.lock:
        snap = hub.approvals.get(approval_id)
        row = _external_mirror(hub, snap)
        if snap["status"] != "pending":
            raise ApprovalSettlementError(409, {"ok": False, "error": "approval_already_resolved",
                                                 "status": row["status"], "already_settled": True})
        if decision not in ("approve", "deny"):
            raise ValueError("Expected decision 'approve' or 'deny'")

    canonical = "accept" if decision == "approve" else "decline"
    status, _, raw = resolve_decision(hub, row["id"], canonical, expected_epoch=expected_epoch,
                                      owner_on_loopback=owner_on_loopback)
    result = decode_json(raw)
    if status != 200:
        raise ApprovalSettlementError(status, result)
    if result["status"] == "needs_reconcile":
        raise ApprovalSettlementError(503, result)
    if result.get("already_settled"):
        raise ApprovalSettlementError(409, dict(result, ok=False, error="approval_already_resolved"))
    return hub.approvals.get(approval_id)
