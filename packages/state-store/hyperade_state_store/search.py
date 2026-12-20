"""Best-effort search projection of Hub reads and live turns."""

import json
import logging
import re
import sqlite3
from collections import Counter
from itertools import groupby

from .artifacts import clean_payload, mask_chunk, strip_artifacts

logger = logging.getLogger(__name__)
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")
_KEY = "node_id=? AND adapter_id=? AND thread_id=?"
_PUT = """INSERT INTO messages_index(thread, slot, body, seq) VALUES (?, ?, ?, ?)
          ON CONFLICT(thread, slot) DO UPDATE SET body=excluded.body, seq=excluded.seq
          WHERE body != excluded.body"""
_INSERT = "INSERT INTO messages_fts(rowid, body) VALUES (new.id, fts_text(new.body));"
_DELETE = "INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, fts_text(old.body));"
_FTS_TRIGGERS = {
    "messages_ai": f"CREATE TRIGGER messages_ai AFTER INSERT ON messages_index BEGIN {_INSERT} END",
    "messages_ad": f"CREATE TRIGGER messages_ad AFTER DELETE ON messages_index BEGIN {_DELETE} END",
    "messages_au": f"CREATE TRIGGER messages_au AFTER UPDATE OF body ON messages_index BEGIN {_DELETE} {_INSERT} END",
}
_FTS_DDL = {
    "search_content": """CREATE VIEW search_content AS
                  SELECT id, fts_text(body) AS body FROM messages_index""",
    "messages_fts": """CREATE VIRTUAL TABLE messages_fts
                  USING fts5(body, content='search_content', content_rowid='id', tokenize='unicode61')""",
    **_FTS_TRIGGERS,
}
_FTS_SHADOWS = tuple("messages_fts_" + suffix for suffix in ("data", "idx", "docsize", "config"))
_FTS_NAMES = (*_FTS_DDL, *_FTS_SHADOWS)
_FTS_SCHEMA = "SELECT name, type, sql FROM sqlite_master WHERE name IN (" + ",".join("?" for _ in _FTS_NAMES) + ")"


def fts_text(text):
    # Split adjoining Han and Latin tokens with ASCII unit separators (31) in FTS only.
    return text if text.isascii() else _CJK.sub(r"\037\g<0>\037", text)


def _check_fts_schema(db):
    """Never leave partial triggers attached to writes by flush()."""
    objects = {name: (kind, sql) for name, kind, sql in db.execute(_FTS_SCHEMA, _FTS_NAMES)}
    if (all(name in objects and objects[name][1] == ddl for name, ddl in _FTS_DDL.items())
            and all(name in objects and objects[name][0] == "table" for name in _FTS_SHADOWS)):
        return True
    if _FTS_TRIGGERS.keys() & objects.keys():
        detach_fts(db)
    return False


def detach_fts(db):
    for name in _FTS_TRIGGERS:
        db.execute("DROP TRIGGER IF EXISTS " + name)


def _rebuild_fts(db):
    try:
        db.execute("DROP TABLE IF EXISTS messages_fts")
    except sqlite3.DatabaseError:
        if not db.in_transaction:
            raise
        # A damaged shadow can prevent FTS5 from opening the table for DROP.
        # Preserve FTS5's PRIMARY KEY and WITHOUT ROWID clauses, lost with CREATE TABLE AS.
        db.execute("CREATE VIRTUAL TABLE temp.fresh_fts USING fts5(body)")
        shadow_ddl = dict(db.execute(
            "SELECT name, sql FROM temp.sqlite_master WHERE type='table' AND name LIKE 'fresh_fts_%'"))
        for name in _FTS_SHADOWS:
            temp_name = "fresh_fts_" + name.removeprefix("messages_fts_")
            sql = shadow_ddl.get(temp_name)
            if not sql:
                raise sqlite3.DatabaseError("Missing FTS5 shadow definition")
            db.execute("DROP TABLE IF EXISTS " + name)
            db.execute(sql.replace(temp_name, name, 1))
            db.execute(f"INSERT INTO {name} SELECT * FROM temp.{temp_name}")
        db.execute("DROP TABLE temp.fresh_fts")
        db.execute("DROP TABLE messages_fts")
    for name in _FTS_SHADOWS:  # An absent virtual table can leave orphan shadows.
        db.execute("DROP TABLE IF EXISTS " + name)
    db.execute("DROP VIEW IF EXISTS search_content")
    for ddl in _FTS_DDL.values():
        db.execute(ddl)
    db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")


def configure_fts(db):
    if not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
        detach_fts(db)
        return
    if _check_fts_schema(db):
        try:
            # Also compare the external content: intact objects can contain stale postings.
            db.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")
            return
        except sqlite3.DatabaseError:
            if not db.in_transaction:
                raise
            detach_fts(db)
    # Roll back a failed rebuild without reconnecting broken triggers. The
    # authoritative rows and SSH ownership are outside this derived index.
    db.execute("SAVEPOINT rebuild_fts")
    try:
        _rebuild_fts(db)
    except sqlite3.DatabaseError:
        db.execute("ROLLBACK TO rebuild_fts")
        logger.warning("Search index unavailable; using literal search")
    db.execute("RELEASE rebuild_fts")


def update(store, project, *args):
    # Never roll back a command receipt or a forwarded event for an optional index.
    try:
        with store.transaction() as db:
            project(db, *args)
    except (sqlite3.Error, TypeError, ValueError, AttributeError, KeyError):
        logger.warning("Could not update the search index")


def valid_rows(rows):
    return isinstance(rows, list) and all(isinstance(row, dict) for row in rows)


def valid_detail(data):
    return (isinstance(data, dict) and valid_rows(data.get("messages", []))
            and valid_rows(data.get("pending_approvals") or [])
            and all(valid_rows(m.get("blocks") or []) for m in data.get("messages", [])))


def _string(row, field):
    value = row.get(field)
    return value if isinstance(value, str) else ""


def _text(row, field):
    return strip_artifacts(_string(row, field))


def _workspace_key(value):
    # Codex can report a cwd rather than the registered workspace ID.
    if re.match(r"^[a-zA-Z]:[\\/]", value):
        return value.replace("\\", "/").rstrip("/").casefold()
    return value


def _header(db, thread, title, workspace, name, workspace_version):
    db.execute("UPDATE search_threads SET title=?, workspace_id=?, workspace_name=?, workspace_version=? WHERE id=?",
               (title, workspace, name, workspace_version, thread))
    db.execute(_PUT, (thread, "meta", "\n".join(filter(None, (title, name))), 0))


def index_workspaces(db, node, adapter, workspaces, version=0):
    for ws in workspaces:
        name = _text(ws, "name")
        if not name:
            continue
        for value in {_text(ws, "id"), _text(ws, "path")} - {""}:
            key = node, adapter, _workspace_key(value)
            changed = db.execute("""INSERT INTO search_workspaces VALUES (?, ?, ?, ?, ?)
                                    ON CONFLICT DO UPDATE SET name=excluded.name, read_version=excluded.read_version
                                    WHERE read_version<=excluded.read_version""", (*key, name, version))
            if not changed.rowcount:
                continue
            for row in db.execute("""SELECT id, title FROM search_threads
                                     WHERE node_id=? AND adapter_id=? AND workspace_id=? AND workspace_version<=?""",
                                  (*key, version)).fetchall():
                _header(db, row["id"], row["title"], key[2], name, version)


def has_index(db, node):
    return db.execute("""SELECT 1 FROM search_threads WHERE node_id=?1
                         UNION ALL SELECT 1 FROM search_workspaces WHERE node_id=?1 LIMIT 1""",
                      (node,)).fetchone() is not None


def ssh_owner(db, node):
    """A live reservation protects the registration even before its first index write."""
    row = db.execute("""SELECT registration_id, stamp FROM ssh_search_owners o WHERE node_id=?1
                        AND NOT EXISTS (SELECT 1 FROM revoked_generations
                                        WHERE node_id=?1 AND node_generation=o.registration_id)
                        AND NOT EXISTS (SELECT 1 FROM ssh_search_retirements WHERE node_id=?1)""",
                     (node,)).fetchone()
    return tuple(row) if row else None


def owns_ssh(db, node, registration, stamp):
    return ssh_owner(db, node) == (registration, stamp)


def ssh_revoked(db, node, registration):
    return db.execute("SELECT 1 FROM revoked_generations WHERE node_id=? AND node_generation=?",
                      (node, registration)).fetchone() is not None


def _bind_ssh(db, node, registration, stamp):
    cursor = db.execute("""
        INSERT OR IGNORE INTO ssh_search_owners(node_id, registration_id, stamp)
        SELECT ?1, ?2, ?3 WHERE NOT EXISTS (
            SELECT 1 FROM search_quarantine WHERE node_id=?1
            UNION ALL SELECT 1 FROM ssh_search_retirements WHERE node_id=?1
            UNION ALL SELECT 1 FROM revoked_generations WHERE node_id=?1 AND node_generation=?2
            UNION ALL SELECT 1 FROM node_generations WHERE node_id=?1)""", (node, registration, stamp))
    return cursor.rowcount == 1


def migrate_ssh_owners(db, candidates):
    """Consume the pre-upgrade allowlist on the first complete registry, even if empty."""
    pending = {row[0] for row in db.execute("SELECT node_id FROM ssh_search_upgrade")}
    if not pending:
        return
    for node, registration, stamp in candidates:
        if node in pending and has_index(db, node):
            _bind_ssh(db, node, registration, stamp)
    db.execute("DELETE FROM ssh_search_upgrade")


def claim_ssh(db, node, registration, stamp):
    """A new registration may bind only a clean, unreserved index."""
    if has_index(db, node) or db.execute("""
            SELECT 1 FROM events WHERE node_id=?1 AND node_generation<>?2
            UNION ALL SELECT 1 FROM tasks WHERE node_id=?1 AND revoked=0 AND node_generation<>?2
            LIMIT 1""", (node, registration)).fetchone():
        return False
    return _bind_ssh(db, node, registration, stamp)


def recover_ssh(db, registrations, verified):
    """Recheck the exact pair at release, even if revocation raced the file snapshot."""
    active = {node for node in verified if (owner := ssh_owner(db, node)) and owner[0] == registrations[node]}
    db.executemany("DELETE FROM search_quarantine WHERE node_id=?", ((node,) for node in active))
    return active


def quarantine_nodes(db, nodes):
    db.executemany("INSERT OR IGNORE INTO search_quarantine(node_id) VALUES (?)", ((node,) for node in nodes))


def purge_nodes(db, nodes, registration=None):
    for node in nodes:
        # Mesh cleanup has no SSH registration. Even a stale cleanup cannot purge a new owner.
        if db.execute("SELECT 1 FROM search_quarantine WHERE node_id=?", (node,)).fetchone():
            continue
        if registration is not None:
            owner = ssh_owner(db, node)
            if not owner or owner[0] != registration:
                continue
        elif db.execute("SELECT 1 FROM ssh_search_owners WHERE node_id=?", (node,)).fetchone():
            continue
        db.execute("DELETE FROM search_threads WHERE node_id=?", (node,))
        db.execute("DELETE FROM search_workspaces WHERE node_id=?", (node,))
        db.execute("DELETE FROM artifact_streams WHERE node_id=?", (node,))
        db.execute("DELETE FROM ssh_search_owners WHERE node_id=?", (node,))
        db.execute("DELETE FROM ssh_search_upgrade WHERE node_id=?", (node,))


def _set_turn(db, row, turn):
    thread = row["id"]
    db.execute("UPDATE search_threads SET active_turn=? WHERE id=?", (turn, thread))
    if not row["active_turn"]:
        # A running snapshot can arrive before the first event with a turn ID.
        db.execute("UPDATE search_fragments SET turn=? WHERE thread=? AND turn=''", (turn, thread))
        for item in db.execute("""SELECT id, slot FROM messages_index WHERE thread=?
                                  AND (slot IN ('reply:', 'user:') OR slot LIKE 'tool::%')""", (thread,)).fetchall():
            slot = item["slot"].replace(":", ":" + turn, 1)
            db.execute("UPDATE messages_index SET slot=? WHERE id=?", (slot, item["id"]))


def _merge(db, old, current):
    """The temporary session and its canonical ID were both seen before the redirect."""
    src, dst = old["id"], current["id"]
    turn = current["active_turn"] or old["active_turn"]
    for row in (old, current):
        if turn and not row["active_turn"]:
            _set_turn(db, row, turn)
    flush(db)
    db.execute("UPDATE OR IGNORE messages_index SET thread=? WHERE thread=? AND slot!='meta'", (dst, src))
    # A conflicting position may be a different historical message, or two
    # partial copies of the same running reply. Keep the more complete copy.
    for item in db.execute("""SELECT a.*, b.body AS other FROM messages_index a JOIN messages_index b
                              ON a.slot=b.slot WHERE a.thread=? AND b.thread=? AND a.slot!='meta'""",
                           (src, dst)).fetchall():
        slot, body = item["slot"], item["body"]
        if slot.isdigit() and body != item["other"]:
            slot = f"alias:{item['id']}"
        elif len(body) <= len(item["other"]):
            continue
        db.execute(_PUT, (dst, slot, body, item["seq"]))
    if not current["title"] and old["title"]:
        _header(db, dst, old["title"], old["workspace_id"], old["workspace_name"], old["workspace_version"])
    db.execute("""UPDATE search_threads SET read_version=max(read_version, ?),
                  metadata_version=max(metadata_version, ?) WHERE id=?""",
               (old["read_version"], old["metadata_version"], dst))
    db.execute("DELETE FROM search_threads WHERE id=?", (src,))


def _thread(db, key, fields, version=None):
    row = db.execute("""SELECT * FROM search_threads WHERE node_id=? AND adapter_id=?
                        AND (thread_id=? OR initial_thread_id=?)""", (*key, key[2])).fetchone()
    initial = _string(fields, "initial_thread_id")
    # Keep resolving the old ID even when a Claude receipt arrives after the rename.
    if initial and initial != key[2] and (not row or row["initial_thread_id"] != initial):
        old = db.execute("SELECT * FROM search_threads WHERE " + _KEY, (*key[:2], initial)).fetchone()
        if old and row:
            _merge(db, old, row)
        elif old:
            db.execute("UPDATE search_threads SET thread_id=? WHERE id=?", (key[2], old["id"]))
        db.execute("""INSERT INTO search_threads(node_id, adapter_id, thread_id, initial_thread_id) VALUES (?,?,?,?)
                      ON CONFLICT(node_id, adapter_id, thread_id) DO UPDATE SET initial_thread_id=excluded.initial_thread_id""",
                   (*key, initial))
        row = db.execute("SELECT * FROM search_threads WHERE " + _KEY, key).fetchone()
    if not row:
        db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id) VALUES (?, ?, ?)", key)
        row = db.execute("SELECT * FROM search_threads WHERE " + _KEY, key).fetchone()
    thread = row["id"]
    if not fields.keys() & {"title", "workspace_id", "workspace_name"}:
        return row
    workspace = _workspace_key(_text(fields, "workspace_id")) if "workspace_id" in fields else row["workspace_id"]
    given = _text(fields, "workspace_name")
    if version is not None and row["metadata_version"] > version:
        if given and workspace == row["workspace_id"] and version >= row["workspace_version"]:
            _header(db, thread, row["title"], workspace, given, version)
        return row
    if version is not None:
        db.execute("UPDATE search_threads SET metadata_version=? WHERE id=?", (version, thread))
    title = _text(fields, "title") if "title" in fields else row["title"]
    # A thread list often carries only a workspace ID. It cannot date the name.
    name, stamp = (row["workspace_name"], row["workspace_version"]) if workspace == row["workspace_id"] else (None, -1)
    if given and (version is None or version >= stamp):
        name = given
        if version is not None:
            stamp = version
    if workspace and workspace != row["workspace_id"]:
        ws = db.execute("SELECT name, read_version FROM search_workspaces WHERE node_id=? AND adapter_id=? AND workspace_id=?",
                        (*key[:2], workspace)).fetchone()
        if ws and (not name or version is not None and ws["read_version"] > stamp):
            name, stamp = ws
    _header(db, thread, title, workspace, name, stamp)
    return row


def index_list(db, node, adapter, rows, version=None):
    for row in rows:
        if tid := _string(row, "id"):
            _thread(db, (node, adapter, tid), row, version)


def _snapshot(messages, turn, combined):
    # One live turn may span multiple assistant messages interleaved with tools.
    start = len(messages)
    if turn is not None:
        start = next((i for i in reversed(range(start)) if messages[i].get("role") == "user"), 0)
    pending = {}
    reply = []
    prefix, remaining = "", 0
    for i, message in enumerate(messages):
        role = message.get("role")
        blocks = message.get("blocks") or []
        text = ""
        if role in ("user", "assistant"):
            # A grant can span blocks or adjacent messages in a live reply.
            text = _string(message, "text") or "".join(_string(b, "text") for b in blocks if b.get("kind") == "text")
        if role == "user":
            prefix, remaining = "", 0
        elif i < start:
            text, prefix, remaining = mask_chunk(text, prefix, remaining)
        tools = [(_string(b, "call_id"), summary) for b in blocks
                 if b.get("kind") == "tool_call" and (summary := _text(b, "summary"))]
        bodies = tuple(filter(None, (strip_artifacts(text), *(summary for _, summary in tools))))
        # A v5 partial history may still have the whole message in one slot.
        if combined and len(bodies) > 1:
            merged = "\n".join(bodies)
            if combined[merged]:
                combined[merged] -= 1
                continue
        if i < start:
            for body in bodies:
                pending[str(len(pending))] = body
            continue
        if role == "user" and text:
            pending["user:" + turn] = strip_artifacts(text)
        elif text and not (blocks and re.fullmatch(r"[\w ]+ × \d+(?: · [\w ]+ × \d+)*", text)):
            reply.append(text)  # Don't splice block-count placeholders into the stream.
        for call_id, summary in tools:
            pending[f"tool:{turn}:{call_id}"] = summary
    if reply:
        pending["reply:" + turn] = strip_artifacts("".join(reply))
    return pending


def index_thread(db, node, adapter, detail, since=None, version=None):
    tid = _string(detail, "id")
    if not tid:
        return
    version = since if version is None else version
    row = _thread(db, (node, adapter, tid), detail, version)
    if "messages" not in detail:
        return
    thread = row["id"]
    if version is not None:
        if row["read_version"] > version:
            return
        db.execute("UPDATE search_threads SET read_version=? WHERE id=?", (version, thread))
    flush(db)
    turn = row["active_turn"] if detail.get("running") else None
    existing = db.execute("""SELECT slot, body, seq, ahead FROM messages_index
                             WHERE thread=? AND slot!='meta'""", (thread,)).fetchall()
    truncated = detail.get("truncated")
    combined = Counter(r["body"] for r in existing if "\n" in r["body"]) if truncated else None
    pending = _snapshot(detail["messages"], turn, combined)
    reply = "reply:" + turn if turn is not None else None
    observed = 0
    # A read can already contain a live frame that raced it. A truncated suffix
    # has no absolute offsets, so match all retained occurrences in that case.
    retained = Counter()
    obsolete = []
    for slot, body, seq, ahead in existing:
        if slot == reply and pending.get(slot, "").startswith(body):
            observed = len(body) - ahead
        newer = since is not None and seq > since
        if newer or truncated:
            retained[body] += 1
            if not slot.isdigit() and (newer or not pending.get(slot, "").startswith(body)):
                pending.pop(slot, None)
            continue
        if slot == reply and body.startswith(pending.get(slot, "")):
            pending.pop(slot, None)
        elif slot not in pending:
            if turn is not None and (slot == "user:" + turn or slot.startswith(f"tool:{turn}:")):
                continue
            obsolete.append((thread, slot))
        elif pending[slot] == body:
            del pending[slot]
    if retained:
        for slot in reversed(list(pending)):
            if not slot.isdigit():
                continue
            body = pending[slot]
            if retained[body]:
                retained[body] -= 1
                del pending[slot]
            elif truncated:
                pending[f"partial:{len(existing)}:{slot}"] = pending.pop(slot)
    db.executemany("DELETE FROM messages_index WHERE thread=? AND slot=?", obsolete)
    db.executemany(_PUT, ((thread, slot, body, 0) for slot, body in pending.items()))
    if reply in pending:
        # Detail may see a suffix before its SSE frames reach the Hub.
        db.execute("UPDATE messages_index SET ahead=?, overlap=0 WHERE thread=? AND slot=?",
                   (len(pending[reply]) - observed, thread, reply))


def _suffix_overlap(body, text):
    """Longest prefix of text at the end of body, linear even for repeated tokens."""
    size = min(len(body), len(text))
    suffix = body[len(body) - size:]
    if text.startswith(suffix):
        return size
    fallback = [0] * size

    def advance(k, char):
        while k and text[k] != char:
            k = fallback[k - 1]
        return k + 1 if text[k] == char else 0

    for i in range(1, size):
        fallback[i] = advance(fallback[i - 1], text[i])
    k = 0
    for char in suffix:
        k = advance(k, char)
    return k


def flush(db):
    """Fold buffered frames into one FTS update per turn, in Hub sequence order."""
    rows = db.execute("SELECT * FROM search_fragments ORDER BY thread, turn, seq, rowid").fetchall()
    if not rows:
        return
    for (thread, turn), frames in groupby(rows, lambda r: (r["thread"], r["turn"])):
        slot = "reply:" + turn
        previous = db.execute("SELECT body, mirror, ahead, overlap FROM messages_index WHERE thread=? AND slot=?",
                              (thread, slot)).fetchone()
        body, mirror, ahead, overlap = previous or ("", None, 0, 0)
        # An unanchored match is provisional: keep it searchable until the
        # incoming sequence reaches the snapshot boundary, even across flushes.
        body, tail = body[:len(body) - overlap], body[len(body) - overlap:]
        observed = len(body) - ahead
        parts = [body]
        # Keep the unmatched rich block itself: collapsing a split attachment
        # changes the length of the indexed suffix before its legacy delta.
        for frame in frames:
            kind, text = frame["kind"], frame["body"]
            if kind == "turn.block":
                repeated = mirror is None and "".join(parts) + tail == text
                mirror = text
                if repeated:
                    parts.append(tail)
                    observed, tail = len(body), ""
                    continue
            elif kind == "turn.delta" and mirror is not None:
                text = text.removeprefix(mirror)
                mirror = ""
            elif kind == "turn.completed":
                parts, mirror, observed, tail = [text], None, len(body), ""
                continue
            if observed < len(body):
                if observed and body.startswith(text, observed):
                    observed += len(text)
                    continue
                if not observed:
                    text = tail + text
                    if body.endswith(text) and (len(text) > 1 or text == body):
                        observed, tail = len(body), ""
                        continue
                    if text in body:
                        tail = text
                        continue
                    # A delayed chunk can cross the snapshot boundary. A lone
                    # unanchored character may instead be new text.
                    k = _suffix_overlap(body, text)
                    if k > 1 or (tail and k == len(body)):
                        text = text[k:]
                    tail = ""
                else:
                    text = text.removeprefix(body[observed:])
                observed = len(body)
            parts.append(text)
        db.execute(_PUT, (thread, slot, strip_artifacts("".join(parts) + tail), frame["seq"]))
        db.execute("UPDATE messages_index SET mirror=?, ahead=?, overlap=?, seq=? WHERE thread=? AND slot=?",
                   (mirror, len(body) - observed, len(tail), frame["seq"], thread, slot))
    db.execute("DELETE FROM search_fragments")


def index_event(db, event, seq, version=None):
    kind, payload = event["type"], event.get("payload", {})
    if kind not in ("thread.updated", "turn.started", "turn.delta", "turn.block", "turn.completed"):
        return
    key = tuple(_string(event, k) for k in ("node_id", "adapter_id", "thread_id"))
    if not all(key) or not isinstance(payload, dict):
        return
    if kind in ("turn.delta", "turn.block"):
        # The durable frame already consumed the stream boundary. Standalone
        # projections (without an event log) use the same filter exactly once.
        saved = db.execute("SELECT payload_json FROM events WHERE seq=? AND type=? AND " + _KEY,
                           (seq, kind, *key)).fetchone()
        payload = json.loads(saved[0])["payload"] if saved else clean_payload(db, event)
    row = _thread(db, key, payload, version)
    thread = row["id"]
    if kind == "thread.updated":
        return
    turn = _string(payload, "turn_id") or _string(payload, "turnId")
    if kind == "turn.started":
        turn = turn or _string(payload, "request_id") or f"seq:{seq}"
        _set_turn(db, row, turn)
        if version is not None:
            db.execute("UPDATE search_threads SET read_version=max(read_version, ?) WHERE id=?", (version, thread))
        if prompt := _text(payload, "prompt"):
            db.execute(_PUT, (thread, "user:" + turn, prompt, seq))
        return
    if turn and not row["active_turn"]:
        _set_turn(db, row, turn)
    turn = turn or row["active_turn"]
    block = payload.get("block") if kind == "turn.block" else None
    if isinstance(block, dict) and block.get("kind") == "tool_call":
        if summary := _text(block, "summary"):
            db.execute(_PUT, (thread, f"tool:{turn}:{_string(block, 'call_id')}", summary, seq))
        return
    if kind == "turn.block":
        if not isinstance(block, dict) or block.get("kind") != "text":
            return
        text = _text(block, "text")
    elif kind == "turn.delta":
        if payload.get("sessionUpdate") not in (None, "agent_message_chunk"):
            return
        text = _text(payload, "delta") or _text(payload, "text")
    else:
        text = _text(payload, "text")
    if text:
        db.execute("INSERT INTO search_fragments VALUES (?, ?, ?, ?, ?)", (thread, turn, kind, text, seq))


def query(db, q, *, node_id=None, adapter_id=None, limit=30, nodes=None):
    q = q.replace("\0", " ").strip()
    if not q:
        return []
    ready = _check_fts_schema(db)
    flush(db)
    # One quoted FTS phrase, never a user-supplied expression. unicode61 treats
    # whole CJK runs as tokens, so use literal substring matching for those.
    fts = ready and not _CJK.search(q)
    if fts:
        source = "messages_fts JOIN messages_index m ON m.id=messages_fts.rowid"
        where = "messages_fts MATCH ?"
        params = ['"' + q.replace('"', '""') + '"']
        # Locate the actual FTS hit even when punctuation or diacritics differ.
        # Strip the inserted token separators before measuring the original offset.
        position = "instr(replace(highlight(messages_fts, 0, char(1), ''), char(31), ''), char(1))"
        order = "messages_fts.rowid"
    else:
        source = "messages_index m"
        where = "m.body LIKE ? ESCAPE '!'"
        params = [q, "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"]
        position = "instr(lower(m.body), lower(?))"
        order = "m.id"
    for field, value in (("node_id", node_id), ("adapter_id", adapter_id)):
        if value:
            where += f" AND t.{field}=?"
            params.append(value)
    if nodes is not None:
        permitted = []
        for node, adapters in nodes.items():
            if adapters is None:
                permitted.append("t.node_id=?")
                params.append(node)
            elif adapters:
                marks = ",".join("?" for _ in adapters)
                permitted.append(f"(t.node_id=? AND t.adapter_id IN ({marks}))")
                params.extend((node, *adapters))
        if not permitted:
            return []
        where += " AND (" + " OR ".join(permitted) + ")"
    margin = max(0, (240 - len(q)) // 2)
    rows = db.execute(f"""SELECT t.node_id, t.adapter_id, t.thread_id, t.title, t.workspace_name,
                                 substr(m.body, max(1, min(length(m.body)-239, {position} - {margin})), 240) AS snippet
                          FROM {source} JOIN search_threads t ON t.id=m.thread
                          WHERE {where} ORDER BY {order} DESC LIMIT ?""", (*params, limit))
    return [dict(row) for row in rows]
