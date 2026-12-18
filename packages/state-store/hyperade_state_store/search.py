"""Best-effort search projection of Hub reads and live turns."""

import logging
import re
import sqlite3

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


def _thread(db, key, fields):
    row = db.execute("SELECT * FROM search_threads WHERE " + _KEY, key).fetchone()
    if row:
        thread = row["id"]
    else:
        thread = db.execute("INSERT INTO search_threads(node_id, adapter_id, thread_id) VALUES (?, ?, ?)", key).lastrowid
    if not fields.keys() & {"title", "workspace_id", "workspace_name"}:
        return thread
    old = dict(row) if row else {}
    title = _text(fields, "title") if "title" in fields else old.get("title", "")
    workspace = _workspace_key(_text(fields, "workspace_id")) if "workspace_id" in fields else old.get("workspace_id")
    name = _text(fields, "workspace_name")
    if workspace and not name:
        ws = db.execute("SELECT name FROM search_workspaces WHERE node_id=? AND adapter_id=? AND workspace_id=?",
                        (*key[:2], workspace)).fetchone()
        if ws:
            name = ws[0]
    if not name and workspace == old.get("workspace_id"):
        name = old.get("workspace_name")
    _header(db, thread, title, workspace, name)
    return thread


def _message(message):
    blocks = message.get("blocks") or []
    text = ""
    if message.get("role") in ("user", "assistant"):
        text = _text(message, "text") or "".join(_text(b, "text") for b in blocks if b.get("kind") == "text")
    summaries = (_text(b, "summary") for b in blocks if b.get("kind") == "tool_call")
    return "\n".join(filter(None, (text, *summaries)))


def index_list(db, node, adapter, rows):
    for row in rows:
        index_thread(db, node, adapter, row)


def index_thread(db, node, adapter, detail, since=None):
    tid = _text(detail, "id")
    if not tid:
        return
    thread = _thread(db, (node, adapter, tid), detail)
    if "messages" not in detail:
        return  # A list item refreshes metadata only.
    # Only re-tokenize changed rows. Preserve events received during the Node read.
    pending = {str(i): body for i, message in enumerate(detail["messages"]) if (body := _message(message))}
    obsolete = []
    for slot, body in db.execute("""SELECT slot, body FROM messages_index WHERE thread=? AND slot!='meta'
                                    AND (? IS NULL OR seq<=?)""", (thread, since, since)):
        if slot not in pending:
            obsolete.append((thread, slot))
        elif pending[slot] == body:
            del pending[slot]
    db.executemany("DELETE FROM messages_index WHERE thread=? AND slot=?", obsolete)
    db.executemany(_PUT, ((thread, slot, body, 0) for slot, body in pending.items()))


def index_event(db, event, seq):
    kind, payload = event["type"], event.get("payload", {})
    if kind not in ("thread.updated", "turn.started", "turn.delta", "turn.block", "turn.completed"):
        return
    key = tuple(_text(event, k) for k in ("node_id", "adapter_id", "thread_id"))
    if not all(key) or not isinstance(payload, dict):
        return
    initial = _text(payload, "initial_thread_id")
    if initial and initial != key[2]:
        db.execute("UPDATE OR IGNORE search_threads SET thread_id=? WHERE " + _KEY, (key[2], *key[:2], initial))
    thread = _thread(db, key, payload)
    if kind == "thread.updated":
        return
    turn = _text(payload, "turn_id") or _text(payload, "turnId")
    if kind == "turn.started":
        turn = turn or _text(payload, "request_id") or f"seq:{seq}"
        db.execute("UPDATE search_threads SET active_turn=? WHERE id=?", (turn, thread))
        if prompt := _text(payload, "prompt"):
            db.execute(_PUT, (thread, "user:" + turn, prompt, seq))
        return
    if not turn:
        turn = db.execute("SELECT active_turn FROM search_threads WHERE id=?", (thread,)).fetchone()[0]
    # Rich blocks and legacy deltas can describe the same stream. Prefer blocks.
    block = payload.get("block") if kind == "turn.block" else None
    if isinstance(block, dict) and block.get("kind") == "tool_call":
        if summary := _text(block, "summary"):
            db.execute(_PUT, (thread, f"tool:{turn}:{_text(block, 'call_id')}", summary, seq))
        return
    slot = "delta:" + turn
    if kind == "turn.block":
        if not isinstance(block, dict) or block.get("kind") != "text":
            return
        db.execute("DELETE FROM messages_index WHERE thread=? AND slot=?", (thread, slot))
        slot, text = "block:" + turn, _text(block, "text")
    elif kind == "turn.delta":
        if payload.get("sessionUpdate") not in (None, "agent_message_chunk"):
            return
        if db.execute("SELECT 1 FROM messages_index WHERE thread=? AND slot=?", (thread, "block:" + turn)).fetchone():
            return
        text = _text(payload, "delta") or _text(payload, "text")
    else:
        if text := _text(payload, "text"):
            db.execute("DELETE FROM messages_index WHERE thread=? AND slot=?", (thread, slot))
            db.execute(_PUT, (thread, "block:" + turn, text, seq))
        return
    if text:
        db.execute("""INSERT INTO messages_index(thread, slot, body, seq) VALUES (?, ?, ?, ?)
                      ON CONFLICT(thread, slot) DO UPDATE SET body=body || excluded.body, seq=excluded.seq""",
                   (thread, slot, text, seq))


def query(db, q, *, node_id=None, adapter_id=None, limit=30):
    q = q.replace("\0", " ").strip()
    if not q:
        return []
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
    rows = db.execute(f"""SELECT t.node_id, t.adapter_id, t.thread_id, t.title, t.workspace_name,
                                 substr({snippet}, 1, 240) AS snippet
                          FROM {source} JOIN search_threads t ON t.id=m.thread
                          WHERE {where} ORDER BY {order} DESC LIMIT ?""", (*params, limit))
    return [dict(row) for row in rows]
