"""Best-effort search projection of Hub reads and live turns."""

import logging
import re
import sqlite3
from collections import Counter
from itertools import groupby

logger = logging.getLogger(__name__)
_ARTIFACT = re.compile(
    r"""(?i)(?:https?://[^/\s"\\]+)?/api/nodes/[^/\s"\\]+/artifacts/[^/\s"\\]+/(?:\[attachment\]|[^\s<>"'\\)\]]+)"""
    r"|\[attachment\][0-9a-f]{32}"
)
_GRANT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}_[0-9a-f]{32}\b")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")
_KEY = "node_id=? AND adapter_id=? AND thread_id=?"
_PUT = """INSERT INTO messages_index(thread, slot, body, seq) VALUES (?, ?, ?, ?)
          ON CONFLICT(thread, slot) DO UPDATE SET body=excluded.body, seq=excluded.seq
          WHERE body != excluded.body"""


def strip_artifacts(text):
    return _ARTIFACT.sub("[attachment]", text) if "/" in text or "[attachment]" in text else text


def stream_grant(event):
    """A frame boundary can fall between an artifact path and its grant."""
    payload = event.get("payload")
    if isinstance(payload, dict) and event["type"] == "turn.block":
        payload = payload.get("block")
    if isinstance(payload, dict):
        text = payload.get("delta") or payload.get("text")
        if isinstance(text, str):
            return _GRANT.match(text)


def fts_text(text):
    # Split adjoining Han and Latin tokens with ASCII unit separators (31) in FTS only.
    return text if text.isascii() else _CJK.sub(r"\037\g<0>\037", text)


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


def _text(row, field):
    value = row.get(field)
    return strip_artifacts(value) if isinstance(value, str) else ""


def _workspace_key(value):
    # Codex can report a cwd rather than the registered workspace ID.
    if re.match(r"^[a-zA-Z]:[\\/]", value):
        return value.replace("\\", "/").rstrip("/").casefold()
    return value


def _header(db, thread, title, workspace, name):
    db.execute("UPDATE search_threads SET title=?, workspace_id=?, workspace_name=? WHERE id=?",
               (title, workspace, name, thread))
    db.execute(_PUT, (thread, "meta", "\n".join(filter(None, (title, name))), 0))


def index_workspaces(db, node, adapter, workspaces, version=0):
    for ws in workspaces:
        name = _text(ws, "name")
        for value in {_text(ws, "id"), _text(ws, "path")} - {""}:
            key = node, adapter, _workspace_key(value)
            changed = db.execute("""INSERT INTO search_workspaces VALUES (?, ?, ?, ?, ?)
                                    ON CONFLICT DO UPDATE SET name=excluded.name, read_version=excluded.read_version
                                    WHERE read_version<=excluded.read_version""", (*key, name, version))
            if not changed.rowcount:
                continue
            for row in db.execute("""SELECT id, title FROM search_threads
                                     WHERE node_id=? AND adapter_id=? AND workspace_id=? AND workspace_name IS NOT ?
                                     AND (workspace_name IS NULL OR metadata_version<=?)""",
                                  (*key, name, version)).fetchall():
                _header(db, row["id"], row["title"], key[2], name)


def purge_nodes(db, nodes):
    for node in nodes:
        db.execute("DELETE FROM search_threads WHERE node_id=?", (node,))
        db.execute("DELETE FROM search_workspaces WHERE node_id=?", (node,))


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
        _header(db, dst, old["title"], old["workspace_id"], old["workspace_name"])
    db.execute("""UPDATE search_threads SET read_version=max(read_version, ?),
                  metadata_version=max(metadata_version, ?) WHERE id=?""",
               (old["read_version"], old["metadata_version"], dst))
    db.execute("DELETE FROM search_threads WHERE id=?", (src,))


def _thread(db, key, fields, version=None):
    row = db.execute("""SELECT * FROM search_threads WHERE node_id=? AND adapter_id=?
                        AND (thread_id=? OR initial_thread_id=?)""", (*key, key[2])).fetchone()
    initial = _text(fields, "initial_thread_id")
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
    if version is not None:
        if row["metadata_version"] > version:
            return row
        db.execute("UPDATE search_threads SET metadata_version=? WHERE id=?", (version, thread))
    title = _text(fields, "title") if "title" in fields else row["title"]
    workspace = _workspace_key(_text(fields, "workspace_id")) if "workspace_id" in fields else row["workspace_id"]
    name = _text(fields, "workspace_name")
    if not name and workspace == row["workspace_id"]:
        name = row["workspace_name"]
    if workspace:
        ws = db.execute("SELECT name, read_version FROM search_workspaces WHERE node_id=? AND adapter_id=? AND workspace_id=?",
                        (*key[:2], workspace)).fetchone()
        if ws and (not name or version is not None and ws["read_version"] > version):
            name = ws["name"]
    _header(db, thread, title, workspace, name)
    return row


def index_list(db, node, adapter, rows, version=None):
    for row in rows:
        if tid := _text(row, "id"):
            _thread(db, (node, adapter, tid), row, version)


def _snapshot(messages, turn):
    # One live turn may span multiple assistant messages interleaved with tools.
    start = len(messages)
    if turn is not None:
        start = next((i for i in reversed(range(start)) if messages[i].get("role") == "user"), 0)
    pending = {}
    reply = []
    for i, message in enumerate(messages):
        role = message.get("role")
        blocks = message.get("blocks") or []
        text = ""
        if role in ("user", "assistant"):
            text = _text(message, "text") or strip_artifacts(
                "".join(_text(b, "text") for b in blocks if b.get("kind") == "text"))
        tools = [(_text(b, "call_id"), summary) for b in blocks
                 if b.get("kind") == "tool_call" and (summary := _text(b, "summary"))]
        if i < start:
            # Match live reply and tool slots independently, including on a partial read.
            for body in (text, *(summary for _, summary in tools)):
                if body:
                    pending[str(len(pending))] = body
            continue
        if role == "user" and text:
            pending["user:" + turn] = text
        elif text and not (blocks and re.fullmatch(r"[\w ]+ × \d+(?: · [\w ]+ × \d+)*", text)):
            reply.append(text)  # Don't splice block-count placeholders into the stream.
        for call_id, summary in tools:
            pending[f"tool:{turn}:{call_id}"] = summary
    if reply:
        pending["reply:" + turn] = strip_artifacts("".join(reply))
    return pending


def index_thread(db, node, adapter, detail, since=None, version=None):
    tid = _text(detail, "id")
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
    pending = _snapshot(detail["messages"], turn)
    existing = db.execute("""SELECT slot, body, seq, ahead FROM messages_index
                             WHERE thread=? AND slot!='meta'""", (thread,)).fetchall()
    reply = "reply:" + turn if turn is not None else None
    observed = 0
    truncated = detail.get("truncated")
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
        db.execute("UPDATE messages_index SET ahead=? WHERE thread=? AND slot=?",
                   (len(pending[reply]) - observed, thread, reply))


def flush(db):
    """Fold buffered frames into one FTS update per turn, in arrival order."""
    rows = db.execute("SELECT * FROM search_fragments ORDER BY thread, turn, rowid").fetchall()
    if not rows:
        return
    for (thread, turn), frames in groupby(rows, lambda r: (r["thread"], r["turn"])):
        slot = "reply:" + turn
        previous = db.execute("SELECT body, echo, ahead FROM messages_index WHERE thread=? AND slot=?",
                              (thread, slot)).fetchone()
        body, echo, ahead = previous or ("", None, 0)
        observed = len(body) - ahead
        parts = [body]
        # Adapters emit a rich block followed by its legacy delta. Remember the
        # unmatched suffix across checkpoints: the last block may have been clipped.
        mirror = body[observed - echo:observed] if echo else ""
        for frame in frames:
            kind, text = frame["kind"], frame["body"]
            if kind == "turn.block":
                repeated = echo is None and "".join(parts) == text
                mirror, echo = text, len(text)
                if repeated:
                    observed = len(body)
                    continue
            elif kind == "turn.delta":
                text = text.removeprefix(mirror)
                mirror = ""
                if echo:
                    echo = 0
            else:
                parts, echo, mirror, observed = [text], None, "", len(body)
                continue
            if observed < len(body):
                if body.startswith(text, observed):
                    observed += len(text)
                    continue
                # The first snapshot can include history from before we subscribed.
                offset = body.rfind(text, observed) if observed == 0 else -1
                if offset >= 0:
                    observed = offset + len(text)
                    continue
                text = text.removeprefix(body[observed:])
                observed = len(body)
            parts.append(text)
        db.execute(_PUT, (thread, slot, strip_artifacts("".join(parts)), frame["seq"]))
        db.execute("UPDATE messages_index SET echo=?, ahead=?, seq=? WHERE thread=? AND slot=?",
                   (echo, len(body) - observed, frame["seq"], thread, slot))
    db.execute("DELETE FROM search_fragments")


def index_event(db, event, seq, version=None):
    kind, payload = event["type"], event.get("payload", {})
    if kind not in ("thread.updated", "turn.started", "turn.delta", "turn.block", "turn.completed"):
        return
    key = tuple(_text(event, k) for k in ("node_id", "adapter_id", "thread_id"))
    if not all(key) or not isinstance(payload, dict):
        return
    row = _thread(db, key, payload, version)
    thread = row["id"]
    if kind == "thread.updated":
        return
    turn = _text(payload, "turn_id") or _text(payload, "turnId")
    if kind == "turn.started":
        turn = turn or _text(payload, "request_id") or f"seq:{seq}"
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
            db.execute(_PUT, (thread, f"tool:{turn}:{_text(block, 'call_id')}", summary, seq))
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
        text = _GRANT.sub("[attachment]", text)
        db.execute("INSERT INTO search_fragments VALUES (?, ?, ?, ?, ?)", (thread, turn, kind, text, seq))


def query(db, q, *, node_id=None, adapter_id=None, limit=30, nodes=None):
    q = q.replace("\0", " ").strip()
    if not q:
        return []
    flush(db)
    # One quoted FTS phrase, never a user-supplied expression. unicode61 treats
    # whole CJK runs as tokens, so use literal substring matching for those.
    fts = not _CJK.search(q) and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='messages_ai'").fetchone()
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
