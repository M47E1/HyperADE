"""One serialized SQLite connection per Hub. Callers own transaction boundaries."""

import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import time

from . import artifacts, inbox, search

_MIGRATIONS = (
    (
        """CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, node_id TEXT NOT NULL, adapter_id TEXT NOT NULL,
            thread_id TEXT NOT NULL, workspace_id TEXT, worktree_branch TEXT, title TEXT,
            state TEXT NOT NULL CHECK(state IN ('IDLE','RUNNING','WAITING_APPROVAL','DONE','ABORTED')),
            last_error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL,
            duration_ms INTEGER, turn_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE(node_id, adapter_id, thread_id)
        )""",
        """CREATE TABLE task_runs (
            task_id INTEGER PRIMARY KEY REFERENCES tasks(id), turn_id TEXT, started_at REAL NOT NULL,
            approval_ids TEXT NOT NULL DEFAULT '[]'
        )""",
        """CREATE TABLE events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, node_id TEXT, adapter_id TEXT,
            thread_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL,
            local_only INTEGER NOT NULL DEFAULT 0, origin BLOB UNIQUE
        )""",
        "CREATE INDEX events_ts ON events(ts)",
        "CREATE INDEX stream_resets ON events(seq) WHERE type='stream.reset'",
        """CREATE TABLE outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, next_retry_at REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending'
        )""",
        "CREATE INDEX outbox_due ON outbox(kind, status, next_retry_at)",
        """CREATE TABLE clips (
            id TEXT PRIMARY KEY, created_at REAL NOT NULL, expires_at REAL NOT NULL,
            target_node TEXT, text TEXT NOT NULL
        )""",
    ),
    (
        "ALTER TABLE task_runs ADD COLUMN initial_thread_id TEXT",
        "ALTER TABLE task_runs ADD COLUMN started_seq INTEGER",
        """CREATE TABLE task_receipts (
            task_id INTEGER REFERENCES tasks(id), turn_count INTEGER, request_id TEXT,
            turn_id TEXT, turn_seq INTEGER, PRIMARY KEY(task_id, turn_count)
        )""",
    ),
    (
        "ALTER TABLE task_runs ADD COLUMN resolved_ids TEXT NOT NULL DEFAULT '[]'",
    ),
    (
        """CREATE TABLE search_workspaces (
            node_id TEXT, adapter_id TEXT, workspace_id TEXT, name TEXT NOT NULL,
            PRIMARY KEY(node_id, adapter_id, workspace_id)
        )""",
        """CREATE TABLE search_threads (
            id INTEGER PRIMARY KEY, node_id TEXT NOT NULL, adapter_id TEXT NOT NULL,
            thread_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', workspace_id TEXT, workspace_name TEXT,
            active_turn TEXT NOT NULL DEFAULT '',
            UNIQUE(node_id, adapter_id, thread_id)
        )""",
        """CREATE TABLE messages_index (
            id INTEGER PRIMARY KEY, thread INTEGER NOT NULL REFERENCES search_threads(id) ON DELETE CASCADE,
            slot TEXT NOT NULL, body TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0, UNIQUE(thread, slot)
        )""",
    ),
    (
        "ALTER TABLE search_threads ADD COLUMN read_version INTEGER NOT NULL DEFAULT -1",
        "ALTER TABLE search_threads ADD COLUMN initial_thread_id TEXT",
        "CREATE UNIQUE INDEX search_alias ON search_threads(node_id, adapter_id, initial_thread_id)",
        "ALTER TABLE messages_index ADD COLUMN echo INTEGER",
        "UPDATE messages_index SET slot='reply:' || substr(slot, 7) WHERE slot LIKE 'delta:%' OR slot LIKE 'block:%'",
        """CREATE TABLE search_fragments (
            thread INTEGER NOT NULL REFERENCES search_threads(id) ON DELETE CASCADE,
            turn TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, seq INTEGER NOT NULL
        )""",
    ),
    (
        "ALTER TABLE search_threads ADD COLUMN metadata_version INTEGER NOT NULL DEFAULT -1",
        "ALTER TABLE search_workspaces ADD COLUMN read_version INTEGER NOT NULL DEFAULT -1",
        "ALTER TABLE messages_index ADD COLUMN ahead INTEGER NOT NULL DEFAULT 0",
        # Rebuild the derived index after removing old artifact grants.
        "DROP TRIGGER IF EXISTS messages_ai",
        "DROP TRIGGER IF EXISTS messages_ad",
        "DROP TRIGGER IF EXISTS messages_au",
        *(f"UPDATE {table} SET {column}=strip_artifacts({column}) WHERE {column} LIKE '%/artifacts/%'"
          for table, column in (("messages_index", "body"), ("search_threads", "title"),
                                ("search_threads", "workspace_name"), ("search_workspaces", "name"))),
    ),
    (
        "ALTER TABLE search_threads ADD COLUMN workspace_version INTEGER NOT NULL DEFAULT -1",
        "ALTER TABLE messages_index ADD COLUMN overlap INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE messages_index ADD COLUMN mirror TEXT",
        """UPDATE messages_index SET mirror=substr(body, length(body)-ahead-echo+1, echo)
           WHERE echo IS NOT NULL""",
        """CREATE TABLE artifact_streams (
            node_id TEXT, adapter_id TEXT, thread_id TEXT, turn_id TEXT, channel TEXT,
            prefix TEXT NOT NULL, remaining INTEGER NOT NULL,
            block_hash BLOB, block_size INTEGER, prior_prefix TEXT, prior_remaining INTEGER,
            PRIMARY KEY(node_id, adapter_id, thread_id, turn_id, channel)
        )""",
        *(f"UPDATE {table} SET {column}=strip_artifacts({column}) WHERE {column} LIKE '%/artifacts/%'"
          for table, column in (("tasks", "title"), ("tasks", "last_error"), ("tasks", "workspace_id"),
                                ("tasks", "worktree_branch"), ("search_threads", "workspace_id"))),
        """UPDATE OR REPLACE search_workspaces SET workspace_id=strip_artifacts(workspace_id)
           WHERE workspace_id LIKE '%/artifacts/%'""",
        "UPDATE outbox SET payload_json=strip_event(payload_json) WHERE payload_json LIKE '%/artifacts/%'",
    ),
    (
        "ALTER TABLE tasks ADD COLUMN node_generation TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE tasks ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tasks ADD COLUMN terminal_inferred INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tasks ADD COLUMN turn_seq INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tasks ADD COLUMN node_instance_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE events ADD COLUMN node_generation TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task_receipts ADD COLUMN node_instance_id TEXT NOT NULL DEFAULT ''",
        """CREATE TABLE IF NOT EXISTS revoked_generations (
            node_id TEXT NOT NULL, node_generation TEXT NOT NULL, PRIMARY KEY(node_id, node_generation)
        )""",
        """INSERT OR IGNORE INTO revoked_generations(node_id, node_generation)
           SELECT DISTINCT node_id, node_generation FROM tasks WHERE revoked=1 AND node_generation != ''""",
        """CREATE TABLE IF NOT EXISTS node_generations (
            node_id TEXT PRIMARY KEY, generation TEXT NOT NULL
        )""",
    ),
    (
        """CREATE TABLE IF NOT EXISTS decision_items (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL CHECK(source IN ('adapter','mcp','room')),
            kind TEXT NOT NULL CHECK(kind IN ('approval','question')),
            node_id TEXT NOT NULL,
            adapter_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            epoch INTEGER NOT NULL DEFAULT 1,
            request_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT 'N/A',
            summary TEXT NOT NULL DEFAULT 'N/A',
            options_json TEXT NOT NULL DEFAULT '[]',
            risk_level TEXT NOT NULL DEFAULT 'normal',
            filtered INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','resolving','accepted','declined','cancelled','needs_reconcile')),
            reason TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            settled_at REAL,
            UNIQUE(source, node_id, adapter_id, thread_id, epoch, request_id)
        )""",
        "CREATE INDEX IF NOT EXISTS decision_items_status_created ON decision_items(status, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS decision_items_node ON decision_items(node_id)",
    ),
    (
        """CREATE TABLE task_artifacts (
            artifact_id TEXT PRIMARY KEY,
            scope TEXT NOT NULL DEFAULT 'task' CHECK(scope IN ('task','room_task')),
            task_id TEXT NOT NULL, node_id TEXT NOT NULL, adapter_id TEXT NOT NULL,
            workspace_root_real TEXT NOT NULL, rel_path TEXT NOT NULL,
            size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at REAL NOT NULL,
            UNIQUE(scope, task_id, rel_path)
        )""",
        # INTEGER PRIMARY KEY task IDs can be reused after a revoked generation is dropped.
        """CREATE TRIGGER task_artifacts_cleanup AFTER DELETE ON tasks BEGIN
            DELETE FROM task_artifacts WHERE scope='task' AND task_id=CAST(old.id AS TEXT);
        END""",
        "CREATE INDEX tasks_recent ON tasks(updated_at DESC, id DESC)",
        "CREATE INDEX events_activity ON events(node_id, adapter_id, thread_id, node_generation, ts)",
        """CREATE INDEX decisions_pending_thread ON decision_items(node_id, adapter_id, thread_id)
           WHERE status='pending'""",
    ),
    (
        """CREATE TABLE push_subscriptions (
            subscription_id TEXT PRIMARY KEY NOT NULL, endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL, auth TEXT NOT NULL, created_at REAL NOT NULL, last_used_at REAL
        )""",
    ),
    (
        """CREATE TABLE rooms (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            mode TEXT NOT NULL CHECK(mode IN ('divide','independent')),
            status TEXT NOT NULL CHECK(status IN ('active','paused','archived','deleted')) DEFAULT 'active',
            lead_seat_id TEXT,
            phase TEXT NOT NULL CHECK(phase IN ('idle','running','blind_collect','synthesizing')) DEFAULT 'idle',
            epoch INTEGER NOT NULL DEFAULT 1,
            unassisted_turns INTEGER NOT NULL DEFAULT 0,
            max_turns INTEGER NOT NULL DEFAULT 60 CHECK(max_turns BETWEEN 1 AND 200),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            deleted_at REAL
        )""",
        """CREATE TABLE room_seats (
            id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            nickname TEXT NOT NULL,
            node_id TEXT NOT NULL,
            adapter_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            worktree_branch TEXT,
            worktree_task_id TEXT,
            thread_id TEXT,
            permission_tier TEXT NOT NULL CHECK(permission_tier IN ('read_only','plan','ask','auto_edit','full_access')) DEFAULT 'ask',
            status TEXT NOT NULL CHECK(status IN ('idle','busy','waiting','dormant','removed')) DEFAULT 'idle',
            is_starter INTEGER NOT NULL DEFAULT 0,
            epoch INTEGER NOT NULL DEFAULT 1,
            last_activity_at REAL,
            UNIQUE(room_id, nickname)
        )""",
        """CREATE TABLE room_tasks (
            id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL CHECK(kind IN ('work','review')) DEFAULT 'work',
            status TEXT NOT NULL CHECK(status IN ('open','doing','need','done','cancelled')) DEFAULT 'open',
            owner_seat_id TEXT,
            needs_json TEXT NOT NULL DEFAULT '[]',
            result_summary TEXT,
            epoch INTEGER NOT NULL DEFAULT 1,
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE room_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            root_id TEXT NOT NULL,
            from_seat_id TEXT,
            to_seat_id TEXT,
            reply_to_msg_id INTEGER REFERENCES room_messages(id),
            room_epoch INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('user','peer','question','answer','review','system')),
            head_line TEXT NOT NULL,
            body TEXT NOT NULL,
            char_len INTEGER NOT NULL,
            created_at REAL NOT NULL
        )""",
        "CREATE INDEX idx_room_messages_room_id ON room_messages(room_id, id)",
        "CREATE INDEX idx_room_tasks_room_status ON room_tasks(room_id, status)",
        """CREATE UNIQUE INDEX idx_room_review_once ON room_tasks(room_id)
           WHERE kind='review' AND status IN ('open','doing','need')""",
    ),
    (
        """CREATE TABLE room_stream_snapshots (
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            seat_id TEXT NOT NULL REFERENCES room_seats(id) ON DELETE CASCADE,
            stream_key TEXT NOT NULL,
            last_seq INTEGER NOT NULL,
            text_buf TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '{}',
            updated_at REAL NOT NULL,
            PRIMARY KEY(room_id, seat_id, stream_key)
        )""",
    ),
    (
        """CREATE TABLE room_budgets (
            root_id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            used_count INTEGER NOT NULL DEFAULT 0,
            max_count INTEGER NOT NULL DEFAULT 20,
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE room_wait_edges (
            room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
            waiter_seat_id TEXT NOT NULL,
            target_seat_id TEXT NOT NULL,
            msg_id INTEGER NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY(room_id, waiter_seat_id, msg_id)
        )""",
    ),
    (
        """CREATE TABLE automations (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            trigger_kind TEXT NOT NULL CHECK(trigger_kind IN ('interval','webhook')),
            interval_s INTEGER CHECK(interval_s IS NULL OR interval_s >= 60),
            webhook_mode TEXT CHECK(webhook_mode IS NULL OR webhook_mode IN ('custom_v2','github')),
            allow_tunnel INTEGER NOT NULL DEFAULT 0,
            target_kind TEXT NOT NULL CHECK(target_kind IN ('thread','room')),
            target_json TEXT NOT NULL,
            prompt_template TEXT NOT NULL,
            cooldown_s INTEGER NOT NULL DEFAULT 60,
            max_concurrent INTEGER NOT NULL DEFAULT 1,
            max_runs_per_hour INTEGER NOT NULL DEFAULT 10,
            timeout_s INTEGER NOT NULL DEFAULT 1800,
            last_triggered_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE automation_runs (
            run_id TEXT PRIMARY KEY,
            auto_id TEXT NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
            status TEXT NOT NULL CHECK(status IN ('running','ok','failed','timeout')) DEFAULT 'running',
            worktree_task_id TEXT,
            dedupe_key TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            summary TEXT
        )""",
        """CREATE TABLE webhook_nonces (
            auto_id TEXT NOT NULL REFERENCES automations(id) ON DELETE CASCADE,
            nonce TEXT NOT NULL,
            expires_at REAL NOT NULL,
            PRIMARY KEY(auto_id, nonce)
        )""",
        "CREATE INDEX idx_automation_runs_auto_time ON automation_runs(auto_id, started_at)",
        "CREATE INDEX idx_webhook_nonces_exp ON webhook_nonces(expires_at)",
    ),
)


def _private_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PermissionError("Expected a private regular database file")
    if os.name != "nt":
        path.chmod(0o600)
        return

    import ctypes as c

    # Protected DACL: only the file owner gets full access, no inherited ACEs.
    api = c.WinDLL("advapi32", use_last_error=True)
    descriptor = c.c_void_p()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:P(A;;FA;;;OW)", 1, c.byref(descriptor), None):
        raise c.WinError(c.get_last_error())
    try:
        if not api.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise c.WinError(c.get_last_error())
    finally:
        c.windll.kernel32.LocalFree(descriptor)


def _migrate_artifact_streams(db):
    # A route can start with a single slash, or a v6 row may end with "[attachment]"
    # right before a 32-hex grant fragment. Hub sequence preserves thread order.
    pending = False
    after_att = set()
    att_echo = {}
    for seq, raw in db.execute("""SELECT seq, payload_json FROM events WHERE seq >=
                                  (SELECT min(seq) FROM events WHERE instr(payload_json, '/')
                                   OR instr(payload_json, '[attachment]')) ORDER BY seq"""):
        if not pending and not after_att and not att_echo and "/" not in raw and "[attachment]" not in raw:
            continue
        event = json.loads(raw)
        orig_payload = event.get("payload")
        payload = artifacts.clean_payload(db, event)
        if isinstance(payload, dict):
            kind = event["type"]
            tkey = tuple(event.get(k) or "" for k in ("node_id", "adapter_id", "thread_id"))
            turn = payload.get("turn_id") or payload.get("turnId") or ""
            turn = turn if isinstance(turn, str) else ""
            if kind == "thread.updated" and (initial := payload.get("initial_thread_id")):
                after_att = {(*tkey, *s[3:]) if s[:3] == (*tkey[:2], initial) else s for s in after_att}
                att_echo = {((*tkey, *s[3:]) if s[:3] == (*tkey[:2], initial) else s): v for s, v in att_echo.items()}
            if kind in ("turn.started", "turn.completed", "turn.failed", "turn.stopped"):
                drop = (lambda s: s[:3] == tkey) if (not turn and kind != "turn.started") else (lambda s: s[:3] == tkey and s[3] in (turn, ""))
                after_att = {s for s in after_att if not drop(s)}
                att_echo = {s: v for s, v in att_echo.items() if not drop(s)}
            src = channel = None
            if kind == "turn.delta":
                src = payload.get("delta") or payload.get("text")
                channel = "thinking" if payload.get("sessionUpdate") == "agent_thought_chunk" else "text"
            elif kind == "turn.block" and isinstance(blk := payload.get("block"), dict):
                src, channel = blk.get("text"), blk.get("kind")
            if isinstance(src, str) and src:
                skey = (*tkey, turn, channel)
                match = lambda s: s[:3] == tkey and s[4] == channel and (s[3] in (turn, "") or not turn)
                had = any(match(s) for s in after_att)
                prev = next((att_echo.pop(s) for s in list(att_echo) if match(s)), None)
                if kind == "turn.delta" and prev is not None and src.startswith(prev[0]):
                    had = prev[1]
                cleaned = artifacts.strip_legacy_tail(src) if had else src
                if cleaned != src:
                    payload = artifacts._display(payload, src, cleaned)
                if kind == "turn.block" and had:
                    att_echo[skey] = (src, had)
                if cleaned.endswith("[attachment]"):
                    after_att.add(skey)
                else:
                    after_att = {s for s in after_att if not match(s)}
        if payload != orig_payload:
            event["payload"] = payload
            db.execute("UPDATE events SET payload_json=? WHERE seq=?",
                       (json.dumps(event, ensure_ascii=False, separators=(",", ":")), seq))
        pending = db.execute("SELECT 1 FROM artifact_streams LIMIT 1").fetchone() is not None

    # Pending search fragments are a second copy, not more live frames.
    # Mask them independently without advancing the replay boundary twice.
    current = None
    for rowid, thread, turn, kind, body in db.execute("""
            SELECT rowid, thread, turn, kind, body FROM search_fragments
            WHERE thread IN (SELECT thread FROM search_fragments WHERE instr(body, '/')
                             OR instr(body, '[attachment]'))
            ORDER BY thread, turn, seq, rowid"""):
        if current != (thread, turn) or kind == "turn.completed":
            prefix, remaining, echo, tail_att = "", 0, None, False
        current = None if kind == "turn.completed" else (thread, turn)
        if kind == "turn.block":
            echo = body, prefix, remaining, tail_att
        elif echo:
            # The legacy delta repeats the rich block from its original boundary.
            if body.startswith(echo[0]):
                _, prefix, remaining, tail_att = echo
            echo = None
        safe, prefix, remaining = artifacts.mask_chunk(body, prefix, remaining)
        if tail_att:
            safe = artifacts.strip_legacy_tail(safe)
        safe = artifacts.strip_artifacts(safe)
        tail_att = safe.endswith("[attachment]") and not remaining and not prefix
        if safe != body:
            db.execute("UPDATE search_fragments SET body=? WHERE rowid=?", (safe, rowid))
    db.execute("UPDATE messages_index SET body=strip_artifacts(body) WHERE instr(body, '[attachment]')")


_ADD_COLUMN = re.compile(r"ALTER TABLE (\w+) ADD COLUMN (\w+)\b")


def _apply_v8(db):
    for statement in _MIGRATIONS[7]:
        if match := _ADD_COLUMN.match(statement):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({match[1]})")}
            if match[2] in columns:
                continue
        db.execute(statement)


def _drop_search_triggers(db):
    for name in ("messages_ai", "messages_ad", "messages_au"):
        db.execute("DROP TRIGGER IF EXISTS " + name)


def _migrate(db):
    db.create_function("strip_artifacts", 1, artifacts.strip_artifacts)
    db.create_function("strip_event", 1, artifacts.strip_event)
    db.create_function("fts_text", 1, search.fts_text)
    db.execute("BEGIN IMMEDIATE")
    db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
    current = db.execute("SELECT coalesce(max(version), 0) FROM schema_version").fetchone()[0]
    if current > len(_MIGRATIONS):
        raise ValueError("State database requires a newer Hub")
    if current < 7:
        # v7 rewrites indexed bodies. Detach old triggers even on builds without FTS5.
        _drop_search_triggers(db)
    if current >= 8:
        # Early v8 stores lack events.node_generation, required by the v10 index.
        _apply_v8(db)
    for version, statements in enumerate(_MIGRATIONS[current:], current + 1):
        if version == 8:
            _apply_v8(db)
        else:
            for statement in statements:
                db.execute(statement)
        if version == 7:
            _migrate_artifact_streams(db)
        db.execute("INSERT INTO schema_version VALUES (?)", (version,))
    _configure_search(db)


def _configure_search(db):
    # Keep ownership and quarantine with the index, even on SQLite builds without FTS.
    # Freeze only pre-binding indexes. An empty upgrade table is a permanent completion
    # marker, including on fresh stores and stores that already have DB-bound owners.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ssh_search_upgrade'").fetchone():
        db.execute("CREATE TABLE ssh_search_upgrade (node_id TEXT PRIMARY KEY NOT NULL)")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ssh_search_owners'").fetchone():
            db.execute("""INSERT INTO ssh_search_upgrade
                          SELECT node_id FROM search_threads
                          UNION SELECT node_id FROM search_workspaces WHERE node_id IS NOT NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS ssh_search_owners (
                  node_id TEXT PRIMARY KEY NOT NULL, registration_id TEXT NOT NULL, stamp TEXT NOT NULL)""")
    db.execute("CREATE TABLE IF NOT EXISTS search_quarantine (node_id TEXT PRIMARY KEY NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS ssh_search_retirements (
                  node_id TEXT PRIMARY KEY NOT NULL REFERENCES search_quarantine(node_id) ON DELETE CASCADE)""")
    # Keep the ordinary table authoritative if a database moves between SQLite builds.
    if not any(row[0] == "fts5" for row in db.execute("PRAGMA module_list")):
        _drop_search_triggers(db)
        return
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='messages_ai'").fetchone():
        return
    db.execute("DROP TABLE IF EXISTS messages_fts")
    db.execute("DROP VIEW IF EXISTS search_content")
    db.execute("""CREATE VIEW search_content AS
                  SELECT id, fts_text(body) AS body FROM messages_index""")
    db.execute("""CREATE VIRTUAL TABLE messages_fts
                  USING fts5(body, content='search_content', content_rowid='id', tokenize='unicode61')""")
    insert = "INSERT INTO messages_fts(rowid, body) VALUES (new.id, fts_text(new.body));"
    delete = "INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, fts_text(old.body));"
    db.execute(f"CREATE TRIGGER messages_ai AFTER INSERT ON messages_index BEGIN {insert} END")
    db.execute(f"CREATE TRIGGER messages_ad AFTER DELETE ON messages_index BEGIN {delete} END")
    db.execute(f"CREATE TRIGGER messages_au AFTER UPDATE OF body ON messages_index BEGIN {delete} {insert} END")
    db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('rebuild')")


class StateStore:
    def __init__(self, data_dir):
        self.path = Path(data_dir).absolute() / "state.db"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # SQLite opens the WAL and shared memory by name. Protect them before first use.
        for suffix in ("", "-wal", "-shm"):
            _private_file(self.path.with_name(self.path.name + suffix))
        self._lock = Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            with self.transaction() as db:
                db.execute("PRAGMA busy_timeout=5000")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("PRAGMA foreign_keys=ON")
                _migrate(db)
                inbox.cancel_stale_mcp(db)
                db.execute("DELETE FROM clips WHERE expires_at <= ?", (time(),))
        except BaseException:
            self.close()
            raise

    @contextmanager
    def transaction(self):
        with self._lock:
            if self._db is None:
                raise sqlite3.ProgrammingError("State store is closed")
            with self._db:
                yield self._db

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None


def list_clips(db, now):
    db.execute("DELETE FROM clips WHERE expires_at <= ?", (now,))
    return [{k: v for k, v in dict(row).items() if v is not None}
            for row in db.execute("SELECT * FROM clips ORDER BY rowid DESC")]


def add_clip(db, clip):
    db.execute("INSERT INTO clips VALUES (:id, :created_at, :expires_at, :target_node, :text)",
               {"target_node": None, **clip})
    db.execute("""DELETE FROM clips WHERE expires_at <= ?
                  OR rowid NOT IN (SELECT rowid FROM clips ORDER BY rowid DESC LIMIT 10)""", (clip["created_at"],))


def delete_clip(db, clip_id, now):
    return db.execute("DELETE FROM clips WHERE id=? AND expires_at>?", (clip_id, now)).rowcount == 1
