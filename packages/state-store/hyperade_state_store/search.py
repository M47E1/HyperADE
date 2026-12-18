"""Best-effort search projection of Hub reads and live turns."""

import logging
import re
import sqlite3
from collections import Counter
from itertools import groupby

logger = logging.getLogger(__name__)
_KEY = "node_id=? AND adapter_id=? AND thread_id=?"
_PUT = """INSERT INTO messages_index(thread, slot, body, seq) VALUES (?, ?, ?, ?)
          ON CONFLICT(thread, slot) DO UPDATE SET body=excluded.body, seq=excluded.seq
          WHERE body != excluded.body"""


def update(store, project, *args):
    # Never roll back a command receipt or a forwarded event for an optional index.
    try:
        with store.transaction() as db:
            project(db, *args)
    except sqlite3.Error:
        logger.warning("Could not update the search index")


def _text(row, field):
    value = row.get(field)
    return value if isinstance(value, str) else ""


def _workspace_key(value):
    # Codex can report a cwd rather than the registered workspace ID.
    if re.match(r"^[a-zA-Z]:[\\/]", value):
        return value.replace("\\", "/").rstrip("/").casefold()
    return value


def _header(db, thread, title, workspace, name):
    db.execute("UPDATE search_threads SET title=?, workspace_id=?, workspace_name=? WHERE id=?",
               (title, workspace, name, thread))
    db.execute(_PUT, (thread, "meta", "\n".join(filter(None, (title, name))), 0))


def index_workspaces(db, node, adapter, workspaces):
    for ws in workspaces:
        name = _text(ws, "name")
        for value in {_text(ws, "id"), _text(ws, "path")} - {""}:
            key = node, adapter, _workspace_key(value)
            db.execute("INSERT OR REPLACE INTO search_workspaces VALUES (?, ?, ?, ?)", (*key, name))
            for row in db.execute("""SELECT id, title FROM search_threads
                                     WHERE node_id=? AND adapter_id=? AND workspace_id=? AND workspace_name IS NOT ?""",
                                  (*key, name)).fetchall():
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
    db.execute("UPDATE search_threads SET read_version=max(read_version, ?) WHERE id=?", (old["read_version"], dst))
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
    if version is not None:
        if row["read_version"] > version:
            return None
        db.execute("UPDATE search_threads SET read_version=? WHERE id=?", (version, thread))
    if not fields.keys() & {"title", "workspace_id", "workspace_name"}:
        return row
    title = _text(fields, "title") if "title" in fields else row["title"]
    workspace = _workspace_key(_text(fields, "workspace_id")) if "workspace_id" in fields else row["workspace_id"]
    name = _text(fields, "workspace_name")
    if workspace and not name:
        ws = db.execute("SELECT name FROM search_workspaces WHERE node_id=? AND adapter_id=? AND workspace_id=?",
                        (*key[:2], workspace)).fetchone()
        if ws:
            name = ws[0]
    if not name and workspace == row["workspace_id"]:
        name = row["workspace_name"]
    _header(db, thread, title, workspace, name)
    return row


def index_list(db, node, adapter, rows):
    for row in rows:
        index_thread(db, node, adapter, row)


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
            text = _text(message, "text") or "".join(_text(b, "text") for b in blocks if b.get("kind") == "text")
        tools = [b for b in blocks if b.get("kind") == "tool_call" and _text(b, "summary")]
        if i < start:
            if body := "\n".join(filter(None, (text, *(b["summary"] for b in tools)))):
                pending[str(i)] = body
            continue
        if role == "user" and text:
            pending["user:" + turn] = text
        elif text and not (blocks and re.fullmatch(r"[\w ]+ × \d+(?: · [\w ]+ × \d+)*", text)):
            reply.append(text)  # Don't splice block-count placeholders into the stream.
        for b in tools:
            pending[f"tool:{turn}:{_text(b, 'call_id')}"] = b["summary"]
    if reply:
        pending["reply:" + turn] = "".join(reply)
    return pending


def index_thread(db, node, adapter, detail, since=None, version=None):
    tid = _text(detail, "id")
    if not tid:
        return
    row = _thread(db, (node, adapter, tid), detail, since if version is None else version)
    if not row or "messages" not in detail:
        return  # A list item refreshes metadata only.
    thread = row["id"]
    flush(db)
    turn = row["active_turn"] if detail.get("running") else None
    pending = _snapshot(detail["messages"], turn)
    existing = db.execute("""SELECT slot, body, seq FROM messages_index
                             WHERE thread=? AND slot!='meta'""", (thread,)).fetchall()
    truncated = detail.get("truncated")
    # A read can already contain a live frame that raced it. A truncated suffix
    # has no absolute offsets, so match all retained occurrences in that case.
    retained = Counter()
    obsolete = []
    for slot, body, seq in existing:
        newer = since is not None and seq > since
        if newer or truncated:
            retained[body] += 1
            if not slot.isdigit() and (newer or not pending.get(slot, "").startswith(body)):
                pending.pop(slot, None)
            continue
        if turn is not None and slot == "reply:" + turn and body.startswith(pending.get(slot, "")):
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


def flush(db):
    """Fold buffered frames into one FTS update per turn, in arrival order."""
    rows = db.execute("SELECT * FROM search_fragments ORDER BY thread, turn, rowid").fetchall()
    if not rows:
        return
    for (thread, turn), frames in groupby(rows, lambda r: (r["thread"], r["turn"])):
        slot = "reply:" + turn
        previous = db.execute("SELECT body, echo FROM messages_index WHERE thread=? AND slot=?",
                              (thread, slot)).fetchone()
        body, echo = previous or ("", None)
        parts = [body]
        # Adapters emit a rich block followed by its legacy delta. Remember the
        # unmatched suffix across checkpoints: the last block may have been clipped.
        mirror = body[-echo:] if echo else ""
        for frame in frames:
            kind, text = frame["kind"], frame["body"]
            if kind == "turn.block":
                if echo is not None or "".join(parts) != text:
                    parts.append(text)
                mirror, echo = text, len(text)
            elif kind == "turn.delta":
                parts.append(text.removeprefix(mirror))
                mirror = ""
                if echo:
                    echo = 0
            else:
                parts, echo = [text], None
        db.execute(_PUT, (thread, slot, "".join(parts), frame["seq"]))
        db.execute("UPDATE messages_index SET echo=?, seq=? WHERE thread=? AND slot=?",
                   (echo, frame["seq"], thread, slot))
    db.execute("DELETE FROM search_fragments")


def index_event(db, event, seq):
    kind, payload = event["type"], event.get("payload", {})
    if kind not in ("thread.updated", "turn.started", "turn.delta", "turn.block", "turn.completed"):
        return
    key = tuple(_text(event, k) for k in ("node_id", "adapter_id", "thread_id"))
    if not all(key) or not isinstance(payload, dict):
        return
    row = _thread(db, key, payload)
    thread = row["id"]
    if kind == "thread.updated":
        return
    turn = _text(payload, "turn_id") or _text(payload, "turnId")
    if kind == "turn.started":
        turn = turn or _text(payload, "request_id") or f"seq:{seq}"
        _set_turn(db, row, turn)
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
        db.execute("INSERT INTO search_fragments VALUES (?, ?, ?, ?, ?)", (thread, turn, kind, text, seq))


def query(db, q, *, node_id=None, adapter_id=None, limit=30, nodes=None):
    q = q.replace("\0", " ").strip()
    if not q:
        return []
    flush(db)
    # One quoted FTS phrase, never a user-supplied expression. unicode61 treats
    # whole CJK runs as tokens, so use literal substring matching for those.
    fts = not re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", q) and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='messages_ai'").fetchone()
    if fts:
        source = "messages_fts JOIN messages_index m ON m.id=messages_fts.rowid"
        where = "messages_fts MATCH ?"
        params = ['"' + q.replace('"', '""') + '"']
        snippet = "snippet(messages_fts, 0, '', '', ' … ', 18)"
        order = "messages_fts.rowid"
    else:
        source = "messages_index m"
        where = "m.body LIKE ? ESCAPE '!'"
        params = ["%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"]
        snippet = "substr(m.body, max(1, instr(lower(m.body), lower(?)) - 60), 240)"
        params.insert(0, q)
        order = "m.id"
    for field, value in (("node_id", node_id), ("adapter_id", adapter_id)):
        if value:
            where += f" AND t.{field}=?"
            params.append(value)
    if nodes is not None:
        where += " AND t.node_id IN (" + ",".join("?" for _ in nodes) + ")"
        params.extend(nodes)
    rows = db.execute(f"""SELECT t.node_id, t.adapter_id, t.thread_id, t.title, t.workspace_name,
                                 substr({snippet}, 1, 240) AS snippet
                          FROM {source} JOIN search_threads t ON t.id=m.thread
                          WHERE {where} ORDER BY {order} DESC LIMIT ?""", (*params, limit))
    return [dict(row) for row in rows]
