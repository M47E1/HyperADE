"""Unified decision inbox persistence and stdlib-only sensitive prompt filtering."""

from copy import deepcopy
import json
import re
import secrets
from time import time

from .artifacts import strip_artifacts

SOURCES = ("adapter", "mcp", "room")
KINDS = ("approval", "question")
STATUSES = ("pending", "resolving", "accepted", "declined", "cancelled", "needs_reconcile")
TERMINAL_STATUSES = ("accepted", "declined", "cancelled", "needs_reconcile")
FILTERED_PLACEHOLDER = "[Filtered: sensitive credential or login prompt]"

_SENSITIVE_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"refresh[_-]?token|private[_-]?key|passphrase|authorization|cookie|set[_-]?cookie|"
    r"credential|client[_-]?secret|session[_-]?key|session[_-]?id|oauth|otp|mfa|pin)(?:$|[_-])"
)

_SENSITIVE_TEXT = re.compile(
    r"""(?ix)
    -----BEGIN[ A-Z]*PRIVATE[ ]KEY-----[\s\S]*?(?:-----END[ A-Z]*PRIVATE[ ]KEY-----|\Z)
    | \b(?:bearer|basic)\s+[^\s,'";]+
    | \b(?:sk-[\w-]{6,}|gh[pousr]_\w+|github_pat_\w+|xox[baprs]-[\w-]+|AKIA[A-Z0-9]{16})
    | \beyJ[\w-]+\.[\w-]+\.[\w-]+
    | (?<=://)[^:/\s@]*:[^/\s@]+@
    | \b(?:authorization|(?:set-)?cookie)[ \t]*[:=][^\r\n]+
    | (?:(?<![\w-])[\w-]*(?:(?:api|private|access|refresh|session)[_-]?key|token|secret(?:[_-]?key)?
        |password|passwd|pwd|passphrase|authorization|cookie)\b
        ["']?\s*[:=]\s*|--(?:password|token|api[_-]key|secret)\s+)
      (?:"(?:\\.|[^"\\])*(?:"|\Z)|'[^']*(?:'|\Z)|(?:(?:bearer|basic)\s+)?[^\s,'";&]+)
    | (?:/oauth2?/(?:authorize|token|login|device)\b
        |/auth/(?:login|authorize|callback|device)\b
        |/(?:login|signin|sign-in)(?:\?|[#/\s]|$)
        |[?&](?:client_secret|access_token|id_token|refresh_token|api_key|apikey
              |oauth_token|password|passwd|code_verifier|auth_token)=)
    | \b(?:paste|enter|provide|input|type|submit|supply|share|send|give\s+me)\s+
      (?:your|the|an?|new|my)?\s*(?:[\w-]+\s+){0,2}
      (?:api[\s_-]?key|access[\s_-]?token|refresh[\s_-]?token|auth[\s_-]?token|bearer[\s_-]?token
        |personal\s+access\s+token|token|secret(?:[\s_-]?key)?|password|passwd|passphrase
        |credentials?|private[\s_-]?key|cookie|otp|one[\s-]time[\s-](?:code|password|pin)
        |verification\s+code|login\s+code|2fa|mfa|session[\s_-]?key|client[\s_-]?secret)\b
    | \b(?:please\s+(?:sign\s+in|log\s+in)\s+(?:at|via|to|with|here)
        |sign\s+in\s+with\s+(?:google|github|oauth|sso|microsoft|apple)
        |open\s+(?:this\s+)?(?:url|link)\s+to\s+(?:sign\s+in|log\s+in|authenticate|authorize)
        |device\s+activation\s+code)\b
    """
)


def contains_sensitive(text, *, extra_redact=None):
    """Return True if text looks like a secret, credential, or login/OAuth solicitation."""
    if not isinstance(text, str) or not text:
        return False
    if _SENSITIVE_TEXT.search(text):
        return True
    return extra_redact is not None and extra_redact(text) != text


def sanitize_text(text, *, extra_redact=None):
    """Replace sensitive text with the fixed placeholder; return (cleaned, filtered)."""
    if not isinstance(text, str):
        return text, False
    if contains_sensitive(text, extra_redact=extra_redact):
        return FILTERED_PLACEHOLDER, True
    return text, False


def sanitize_value(value, *, extra_redact=None):
    """Check every subtree, including protocol IDs; benign scalars pass unchanged."""
    if isinstance(value, str):
        return sanitize_text(value, extra_redact=extra_redact)
    if isinstance(value, list):
        if value and all(isinstance(item, str) for item in value):
            joined = " ".join(value)
            if contains_sensitive(joined, extra_redact=extra_redact):
                return FILTERED_PLACEHOLDER, True
        changed = False
        out = []
        for item in value:
            clean, hit = sanitize_value(item, extra_redact=extra_redact)
            if hit:
                changed = True
            out.append(clean)
        return (out, True) if changed else (value, False)
    if isinstance(value, dict):
        changed = bool(value.get("isSecret") is True)
        secret_question = value.get("isSecret") is True
        out = None
        for key, item in value.items():
            key_str = str(key)
            if secret_question and key_str in ("question", "header", "placeholder", "title", "summary") and isinstance(item, str) and item:
                clean, hit = FILTERED_PLACEHOLDER, True
            elif _SENSITIVE_KEY.search(key_str) and isinstance(item, str) and item and item != FILTERED_PLACEHOLDER:
                clean, hit = FILTERED_PLACEHOLDER, True
            else:
                clean, hit = sanitize_value(item, extra_redact=extra_redact)
            if hit or clean is not item:
                if out is None:
                    out = deepcopy(value)
                out[key] = clean
                if hit:
                    changed = True
        if changed and out is None:
            out = deepcopy(value)
        return (out if out is not None else value), changed
    return value, False


def _display_text(value):
    if not isinstance(value, str) or not value.strip():
        return "N/A"
    return value


def _normalize_options(options, options_json, *, extra_redact=None):
    filtered = False
    if options is not None:
        raw = options
    elif options_json is not None:
        if isinstance(options_json, str):
            try:
                raw = json.loads(options_json)
            except ValueError:
                _, hit = sanitize_text(options_json, extra_redact=extra_redact)
                return "[]", hit
        else:
            raw = []
    else:
        raw = []
    if not isinstance(raw, list):
        _, hit = sanitize_value(raw, extra_redact=extra_redact)
        return "[]", hit
    cleaned, hit = sanitize_value(raw, extra_redact=extra_redact)
    if hit:
        filtered = True
    if not isinstance(cleaned, list):
        cleaned = [FILTERED_PLACEHOLDER]
    return strip_artifacts(json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"), allow_nan=False)), filtered


def _project(row):
    if row is None:
        return None
    data = dict(row)
    for field in ("node_id", "adapter_id", "thread_id", "title", "summary"):
        data[field] = _display_text(data.get(field))
    data["filtered"] = bool(data.get("filtered"))
    if data.get("reason") is None:
        data["reason"] = ""
    if data.get("settled_at") is None:
        data["settled_at"] = "N/A"
    raw_opts = data.get("options_json") or "[]"
    try:
        parsed = json.loads(raw_opts)
    except ValueError:
        parsed = []
    data["options"] = parsed if isinstance(parsed, list) else []
    return data


def _clean_reason(reason, *, extra_redact=None):
    if reason is None:
        return "", False
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    if len(reason) > 1000:
        raise ValueError("reason exceeds 1000 characters")
    clean, hit = sanitize_text(reason, extra_redact=extra_redact)
    return strip_artifacts(clean), hit


def get_item(db, item_id):
    row = db.execute("SELECT * FROM decision_items WHERE id=?", (item_id,)).fetchone()
    return _project(row)


def get_by_request(db, *, source, node_id, adapter_id, thread_id, request_id, epoch=1):
    row = db.execute(
        """SELECT * FROM decision_items
           WHERE source=? AND node_id=? AND adapter_id=? AND thread_id=? AND epoch=? AND request_id=?""",
        (source, node_id, adapter_id, thread_id, epoch, request_id),
    ).fetchone()
    return _project(row)


def find_adapter_item(db, node_id, adapter_id, thread_id, request_id):
    row = db.execute(
        """SELECT * FROM decision_items
           WHERE source='adapter' AND node_id=? AND adapter_id=? AND thread_id=? AND request_id=?
           ORDER BY epoch DESC LIMIT 1""",
        (node_id, adapter_id, thread_id, request_id),
    ).fetchone()
    return _project(row)


def upsert_pending(db, *, source, kind, node_id, adapter_id, thread_id, request_id,
                   epoch=1, title=None, summary=None, options=None, options_json=None,
                   risk_level="normal", filtered=False, reason="", created_at=None,
                   item_id=None, extra_redact=None):
    """Idempotently insert a pending decision item without reverting settled rows."""
    if source not in SOURCES:
        raise ValueError("Invalid decision source")
    if kind not in KINDS:
        raise ValueError("Invalid decision kind")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be a non-empty string")
    if type(epoch) is not int or epoch < 1:
        raise ValueError("epoch must be a positive integer")
    node_id = _display_text(node_id)
    adapter_id = _display_text(adapter_id)
    thread_id = _display_text(thread_id)
    clean_title, hit_title = sanitize_text(title or "", extra_redact=extra_redact)
    clean_summary, hit_summary = sanitize_text(summary or "", extra_redact=extra_redact)
    clean_opts, hit_opts = _normalize_options(options, options_json, extra_redact=extra_redact)
    clean_reason, hit_reason = _clean_reason(reason, extra_redact=extra_redact)
    is_filtered = int(bool(filtered or hit_title or hit_summary or hit_opts or hit_reason))
    norm_title = strip_artifacts(_display_text(clean_title))
    norm_summary = strip_artifacts(_display_text(clean_summary))
    norm_risk = risk_level if isinstance(risk_level, str) and risk_level.strip() else "normal"
    row_id = item_id if isinstance(item_id, str) and item_id else secrets.token_hex(16)
    now = time() if created_at is None else float(created_at)

    cur = db.execute(
        """INSERT OR IGNORE INTO decision_items(
               id, source, kind, node_id, adapter_id, thread_id, epoch, request_id,
               title, summary, options_json, risk_level, filtered, status, reason, created_at, settled_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL)""",
        (row_id, source, kind, node_id, adapter_id, thread_id, epoch, request_id,
         norm_title, norm_summary, clean_opts, norm_risk, is_filtered, clean_reason, now),
    )
    if cur.rowcount == 1:
        return get_item(db, row_id), True
    existing = db.execute(
        """SELECT * FROM decision_items
           WHERE source=? AND node_id=? AND adapter_id=? AND thread_id=? AND epoch=? AND request_id=?""",
        (source, node_id, adapter_id, thread_id, epoch, request_id),
    ).fetchone()
    if existing is not None and existing["status"] == "pending" and is_filtered and not existing["filtered"]:
        db.execute(
            """UPDATE decision_items SET filtered=1, title=?, summary=?, options_json=?, reason=?
               WHERE id=? AND status='pending'""",
            (norm_title, norm_summary, clean_opts, clean_reason, existing["id"]),
        )
        return get_item(db, existing["id"]), False
    return _project(existing), False


def claim_resolving(db, item_id):
    """Atomically claim a pending decision item for phase-2 dispatch."""
    cur = db.execute(
        "UPDATE decision_items SET status='resolving' WHERE id=? AND status='pending'",
        (item_id,),
    )
    row = get_item(db, item_id)
    if row is None:
        return False, None
    return cur.rowcount == 1, row


def release_claim(db, item_id):
    """Revert a resolving claim back to pending after a definite pre-apply 4xx rejection."""
    cur = db.execute(
        "UPDATE decision_items SET status='pending' WHERE id=? AND status='resolving'",
        (item_id,),
    )
    return cur.rowcount == 1


def finalize(db, item_id, status, reason="", *, settled_at=None, extra_redact=None):
    """Transition a decision item into a terminal status with a timestamp."""
    if status not in TERMINAL_STATUSES:
        raise ValueError("Invalid terminal decision status")
    clean_reason, hit_reason = _clean_reason(reason, extra_redact=extra_redact)
    now = time() if settled_at is None else float(settled_at)
    allowed = ("resolving",) if status in ("accepted", "declined") else ("pending", "resolving", "needs_reconcile")
    placeholders = ",".join("?" for _ in allowed)
    cur = db.execute(
        f"""UPDATE decision_items
            SET status=?, reason=?, settled_at=?, filtered=CASE WHEN ? THEN 1 ELSE filtered END
            WHERE id=? AND status IN ({placeholders})""",
        (status, clean_reason, now, int(hit_reason), item_id, *allowed),
    )
    return cur.rowcount == 1, get_item(db, item_id)


def list_items(db, status="pending", limit=50):
    """Read-only projection of decision items ordered newest first."""
    if status not in (None, "all") and status not in STATUSES:
        raise ValueError("Invalid decision status")
    if isinstance(limit, bool):
        raise ValueError("Invalid decision limit")
    bounded = max(1, min(200, int(limit)))
    if status in (None, "all"):
        rows = db.execute(
            "SELECT * FROM decision_items ORDER BY created_at DESC, id DESC LIMIT ?",
            (bounded,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM decision_items WHERE status=? ORDER BY created_at DESC, id DESC LIMIT ?",
            (status, bounded),
        ).fetchall()
    return [_project(row) for row in rows]


def pending_count(db):
    return int(db.execute("SELECT count(*) FROM decision_items WHERE status='pending'").fetchone()[0])


def cancel_stale_mcp(db, reason="hub_restarted", *, settled_at=None):
    """Cancel leftover MCP approvals across Hub restarts so they never resurrect."""
    clean_reason, _ = _clean_reason(reason)
    now = time() if settled_at is None else float(settled_at)
    return db.execute(
        """UPDATE decision_items SET status='cancelled', reason=?, settled_at=?
           WHERE source='mcp' AND status IN ('pending','resolving')""",
        (clean_reason, now),
    ).rowcount


def _cancel_room(db, prefix, reason):
    # Use a literal prefix, not LIKE: underscores and other pattern characters are data.
    where = """source='room' AND status IN ('pending','resolving')
               AND (? IS NULL OR instr(request_id, ?)=1)"""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    ids = [row[0] for row in db.execute(f"SELECT id FROM decision_items WHERE {where}", (prefix, prefix))]
    if ids:
        db.execute(f"UPDATE decision_items SET status='cancelled', reason=?, settled_at=? WHERE {where}",
                   (_clean_reason(reason)[0], time(), prefix, prefix))
    return ids


def cancel_room_decisions(db, room_id, *, seat_id=None, reason="room_state_changed") -> list[str]:
    """Return handler IDs for disposal only after the caller's transaction commits."""
    prefix = f"rm:{room_id}:" if seat_id is None else f"rm:{room_id}:{seat_id}:"
    return _cancel_room(db, prefix, reason)


def cancel_stale_room(db, *, reason="hub_restarted") -> list[str]:
    """No Room callback survives restart or demo entry, including legacy request IDs."""
    return _cancel_room(db, None, reason)


def mark_stale_resolving(db, reason="hub_restarted"):
    """An interrupted dispatch has no confirmed receipt and must not be retried."""
    return db.execute(
        """UPDATE decision_items SET status='needs_reconcile', reason=?, settled_at=?
           WHERE source!='mcp' AND status='resolving'""",
        (_clean_reason(reason)[0], time()),
    ).rowcount


def cancel_missing_adapter(db, node_id, adapter_id, thread_id, epoch, reason, pending_ids=(), *, before=None):
    """Expire only pending prompts covered by this thread snapshot or turn end."""
    keep = " AND request_id NOT IN (" + ",".join("?" for _ in pending_ids) + ")" if pending_ids else ""
    return db.execute(
        f"""UPDATE decision_items SET status='cancelled', reason=?, settled_at=?
            WHERE source='adapter' AND node_id=? AND adapter_id=? AND thread_id=?
              AND epoch<=? AND status='pending' AND (? IS NULL OR created_at<=?){keep}""",
        (_clean_reason(reason)[0], time(), node_id, adapter_id, thread_id, epoch, before, before, *pending_ids),
    ).rowcount


def cancel_by_request(db, source, node_id, adapter_id, thread_id, request_id,
                      reason="", *, epoch=None, include_resolving=False, settled_at=None):
    """Cancel matching pending items (excluding in-flight resolving unless requested)."""
    clean_reason, _ = _clean_reason(reason)
    now = time() if settled_at is None else float(settled_at)
    statuses = "('pending','resolving')" if include_resolving else "('pending')"
    params = [clean_reason, now, source, node_id, adapter_id, thread_id, request_id]
    epoch_sql = ""
    if epoch is not None:
        epoch_sql = " AND epoch=?"
        params.append(epoch)
    return db.execute(
        f"""UPDATE decision_items SET status='cancelled', reason=?, settled_at=?
            WHERE source=? AND node_id=? AND adapter_id=? AND thread_id=? AND request_id=?{epoch_sql}
              AND status IN {statuses}""",
        params,
    ).rowcount


def cancel_node(db, node_id, reason="node_removed", *, settled_at=None):
    """Cancel all unsettled decision items belonging to a removed mesh/SSH node."""
    clean_reason, _ = _clean_reason(reason)
    now = time() if settled_at is None else float(settled_at)
    return db.execute(
        """UPDATE decision_items SET status='cancelled', reason=?, settled_at=?
           WHERE node_id=? AND status IN ('pending','resolving','needs_reconcile')""",
        (clean_reason, now, node_id),
    ).rowcount
