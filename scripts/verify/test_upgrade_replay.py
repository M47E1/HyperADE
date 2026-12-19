"""Offline upgrade replay. Only exact, independently verified baseline failures are XFAIL."""

import argparse
from contextlib import closing, contextmanager
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from time import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True

# Immutable empty-schema DDL from 0be0341:packages/state-store/hyperade_state_store/db.py.
# v0.5.0 itself predates SQLite. Do not synthesize these databases from today's migrations.
V6 = """
CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
-- v1
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY, node_id TEXT NOT NULL, adapter_id TEXT NOT NULL,
    thread_id TEXT NOT NULL, workspace_id TEXT, worktree_branch TEXT, title TEXT,
    state TEXT NOT NULL CHECK(state IN ('IDLE','RUNNING','WAITING_APPROVAL','DONE','ABORTED')),
    last_error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL,
    duration_ms INTEGER, turn_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(node_id, adapter_id, thread_id)
);
CREATE TABLE task_runs (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id), turn_id TEXT, started_at REAL NOT NULL,
    approval_ids TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, node_id TEXT, adapter_id TEXT,
    thread_id TEXT, type TEXT NOT NULL, payload_json TEXT NOT NULL,
    local_only INTEGER NOT NULL DEFAULT 0, origin BLOB UNIQUE
);
CREATE INDEX events_ts ON events(ts);
CREATE INDEX stream_resets ON events(seq) WHERE type='stream.reset';
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, next_retry_at REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE INDEX outbox_due ON outbox(kind, status, next_retry_at);
CREATE TABLE clips (
    id TEXT PRIMARY KEY, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    target_node TEXT, text TEXT NOT NULL
);
-- v2
ALTER TABLE task_runs ADD COLUMN initial_thread_id TEXT;
ALTER TABLE task_runs ADD COLUMN started_seq INTEGER;
CREATE TABLE task_receipts (
    task_id INTEGER REFERENCES tasks(id), turn_count INTEGER, request_id TEXT,
    turn_id TEXT, turn_seq INTEGER, PRIMARY KEY(task_id, turn_count)
);
-- v3
ALTER TABLE task_runs ADD COLUMN resolved_ids TEXT NOT NULL DEFAULT '[]';
-- v4
CREATE TABLE search_workspaces (
    node_id TEXT, adapter_id TEXT, workspace_id TEXT, name TEXT NOT NULL,
    PRIMARY KEY(node_id, adapter_id, workspace_id)
);
CREATE TABLE search_threads (
    id INTEGER PRIMARY KEY, node_id TEXT NOT NULL, adapter_id TEXT NOT NULL,
    thread_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', workspace_id TEXT, workspace_name TEXT,
    active_turn TEXT NOT NULL DEFAULT '',
    UNIQUE(node_id, adapter_id, thread_id)
);
CREATE TABLE messages_index (
    id INTEGER PRIMARY KEY, thread INTEGER NOT NULL REFERENCES search_threads(id) ON DELETE CASCADE,
    slot TEXT NOT NULL, body TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0, UNIQUE(thread, slot)
);
-- v5
ALTER TABLE search_threads ADD COLUMN read_version INTEGER NOT NULL DEFAULT -1;
ALTER TABLE search_threads ADD COLUMN initial_thread_id TEXT;
CREATE UNIQUE INDEX search_alias ON search_threads(node_id, adapter_id, initial_thread_id);
ALTER TABLE messages_index ADD COLUMN echo INTEGER;
CREATE TABLE search_fragments (
    thread INTEGER NOT NULL REFERENCES search_threads(id) ON DELETE CASCADE,
    turn TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, seq INTEGER NOT NULL
);
-- v6
ALTER TABLE search_threads ADD COLUMN metadata_version INTEGER NOT NULL DEFAULT -1;
ALTER TABLE search_workspaces ADD COLUMN read_version INTEGER NOT NULL DEFAULT -1;
ALTER TABLE messages_index ADD COLUMN ahead INTEGER NOT NULL DEFAULT 0;
"""
V7 = """
-- v7
ALTER TABLE search_threads ADD COLUMN workspace_version INTEGER NOT NULL DEFAULT -1;
ALTER TABLE messages_index ADD COLUMN overlap INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages_index ADD COLUMN mirror TEXT;
CREATE TABLE artifact_streams (
    node_id TEXT, adapter_id TEXT, thread_id TEXT, turn_id TEXT, channel TEXT,
    prefix TEXT NOT NULL, remaining INTEGER NOT NULL,
    block_hash BLOB, block_size INTEGER, prior_prefix TEXT, prior_remaining INTEGER,
    PRIMARY KEY(node_id, adapter_id, thread_id, turn_id, channel)
);
"""
EARLY_V8 = """
-- v8
ALTER TABLE tasks ADD COLUMN node_generation TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN terminal_inferred INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN turn_seq INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN node_instance_id TEXT NOT NULL DEFAULT '';
"""
FTS = """
CREATE VIEW search_content AS SELECT id, fts_text(body) AS body FROM messages_index;
CREATE VIRTUAL TABLE messages_fts
    USING fts5(body, content='search_content', content_rowid='id', tokenize='unicode61');
CREATE TRIGGER messages_ai AFTER INSERT ON messages_index BEGIN
    INSERT INTO messages_fts(rowid, body) VALUES (new.id, fts_text(new.body));
END;
CREATE TRIGGER messages_ad AFTER DELETE ON messages_index BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, fts_text(old.body));
END;
CREATE TRIGGER messages_au AFTER UPDATE OF body ON messages_index BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.id, fts_text(old.body));
    INSERT INTO messages_fts(rowid, body) VALUES (new.id, fts_text(new.body));
END;
"""
REGISTRY = {
    "schema": 1, "hub": {"ingress_mode": "tailscale-direct", "listen": "127.0.0.1:18089"},
    "nodes": [{"id": "local", "name": "Replay", "tailscale_ip": "127.0.0.1", "port": 18090,
               "public_key": "ed25519:" + "A" * 43 + "=", "adapters": ["codex"], "drop_enabled": True}],
}
MESSAGE = "releasecheck [attachment]"
EVENT = {"node_id": "local", "adapter_id": "codex", "thread_id": "t1",
         "type": "turn.completed", "payload": {"text": "releasecheck"}}


class BaselineGap(Exception):
    """One of the pinned Track 2 regressions, not an arbitrary fixture error."""


def require(ok, message):
    if not ok:
        raise AssertionError(message)


@contextmanager
def isolation():
    with tempfile.TemporaryDirectory(prefix="upgrade-") as tmp:
        home = Path(tmp).resolve()
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_STATE_HOME",
                    "XDG_CONFIG_HOME", "TEMP", "TMP", "TMPDIR"):
            env[key] = str(home)
        previous = Path.cwd()
        with patch.dict(os.environ, env, clear=True):
            try:
                os.chdir(home)
                data = home / "hub-data"
                data.mkdir(mode=0o700)
                yield data
            finally:
                os.chdir(previous)


def snapshot(root):
    return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            for p in root.rglob("*")}


def match(db, word):
    return [row[0] for row in db.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", (word,))]


def fixture(data, version):
    from hyperade_state_store.search import fts_text

    with closing(sqlite3.connect(data / "state.db")) as db, db:
        db.create_function("fts_text", 1, fts_text)
        db.executescript(V6 + (V7 if version >= 7 else "") + (EARLY_V8 if version == 8 else "") + FTS)
        db.executemany("INSERT INTO schema_version VALUES (?)", [(i,) for i in range(1, version + 1)])
        db.execute("INSERT INTO search_threads(id,node_id,adapter_id,thread_id) VALUES (1,'local','codex','t1')")
        # v7 updates this body through messages_au even when the replacement is a no-op.
        body = MESSAGE + ("a" * 32 if version == 6 else "")
        db.execute("INSERT INTO messages_index(thread,slot,body) VALUES (1,'reply:1',?)", (body,))
        db.execute("""INSERT INTO tasks(node_id,adapter_id,thread_id,state,created_at,updated_at)
                      VALUES ('local','codex','t1','DONE',1,2)""")
        db.execute("""INSERT INTO events(ts,node_id,adapter_id,thread_id,type,payload_json)
                      VALUES (?,'local','codex','t1','turn.completed',?)""", (time(), json.dumps(EVENT)))
        require(match(db, "releasecheck") == [1], "fixture did not populate FTS")
        require("node_generation" not in {c[1] for c in db.execute("PRAGMA table_info(events)")},
                "not an early events schema")
        return logical_snapshot(db)


def logical_snapshot(db):
    return list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name")), {
        name: [tuple(row) for row in db.execute(f"SELECT * FROM {name}")]
        for name in ("schema_version", "tasks", "events", "messages_index", "search_threads")
    }


def check_current(db):
    from hyperade_state_store.db import _MIGRATIONS

    require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "integrity check failed")
    require(not db.execute("PRAGMA foreign_key_check").fetchall(), "invalid references")
    versions = [r[0] for r in db.execute("SELECT version FROM schema_version ORDER BY version")]
    require(versions == list(range(1, len(_MIGRATIONS) + 1)) and len(versions) >= 15, f"versions: {versions}")
    require(db.execute("SELECT node_instance_id FROM task_receipts").fetchall() == [], "unexpected receipts")
    require(tuple(db.execute("SELECT state,revoked FROM tasks WHERE thread_id='t1'").fetchone()) == ("DONE", 0),
            "original task lost or revoked")
    event = db.execute("SELECT payload_json,node_generation FROM events WHERE seq=1").fetchone()
    require(event and json.loads(event[0]) == EVENT and event[1] == "", "event lost or generation changed")
    require(db.execute("SELECT body FROM messages_index WHERE id=1").fetchone()[0] == MESSAGE,
            "v7 artifact masking or text preservation failed")
    require(match(db, "releasecheck") == [1], "old message missing from FTS")
    db.execute("INSERT INTO messages_index(thread,slot,body) VALUES (1,'probe','beforeprobe')")
    require(match(db, "beforeprobe") == [2], "FTS insert trigger failed")
    db.execute("UPDATE messages_index SET body='afterprobe' WHERE slot='probe'")
    require(not match(db, "beforeprobe") and match(db, "afterprobe") == [2], "FTS update trigger failed")
    db.execute("DELETE FROM messages_index WHERE slot='probe'")
    require(not match(db, "afterprobe"), "FTS delete trigger failed")


def migrate(data, version, expected):
    from hyperade_state_store.db import StateStore

    before = fixture(data, version)
    try:
        store = StateStore(data)
    except sqlite3.OperationalError as exc:
        if str(exc) != expected:
            raise
        with closing(sqlite3.connect(data / "state.db")) as db:
            require(logical_snapshot(db) == before and match(db, "releasecheck") == [1],
                    "failed upgrade did not roll back")
        raise BaselineGap(f"v{version} StateStore: {type(exc).__name__}: {exc}; transaction rolled back") from exc
    with closing(store), store.transaction() as db:
        check_current(db)
    with closing(StateStore(data)) as second, second.transaction() as db:
        check_current(db)
    return "upgraded and reopened; rows, generations, artifact masking and FTS insert/update/delete intact"


def configs(data, custom_id):
    from hyperade_loopback_auth.fs import private_directory, write_private

    preset = {"id": custom_id, "display_name": "Review bot", "command": "review-bot", "args": ["--acp"]}
    settings = {"custom_acp": [preset], "host_node": {"enabled": False, "port": 19191}}
    write_private(data / "nodes.json", json.dumps(REGISTRY).encode())
    for path, value in ((data / ".hyperade-private" / "setup.json", settings),
                        (data / "local-node" / "agent-config.json", {"adapter_paths": {}, "custom_acp": [preset]})):
        with private_directory(path.parent, create=True):
            write_private(path, json.dumps(value).encode())
    return preset


def boot(data):
    from hyperade_hub_gateway import gateway

    # Keep the production config readers, embedded node and migration path. No CLI discovery.
    factory = partial(gateway.create_local_node, adapters={})
    with patch.object(gateway, "create_local_node", factory):
        return gateway.Gateway(data_dir=data)


def collision(data):
    from hyperade_hub_gateway.setup import SetupStore
    from hyperade_node_agent.agents import read_agent_config
    from hyperade_protocol import validate_nodes_registry

    preset = configs(data, "goose")
    require(validate_nodes_registry(json.loads((data / "nodes.json").read_bytes())) == REGISTRY,
            "legacy registry rejected")
    before = snapshot(data)
    try:
        hub = boot(data)
    except ValueError as exc:
        if str(exc) != "Invalid or conflicting ACP preset":
            raise
        errors = []
        for name, read in (("setup.json", SetupStore(data).load),
                           ("agent-config.json", lambda: read_agent_config(data / "local-node" / "agent-config.json"))):
            try:
                read()
            except ValueError as issue:
                if str(issue) != str(exc):
                    raise
                errors.append(name)
        require("agent-config.json" in errors, "startup failure not reproduced by node config reader")
        after = snapshot(data)
        require(all(after.get(k) == v for k, v in before.items()), "legacy config lost during failed startup")
        raise BaselineGap(f"Gateway: goose in {', '.join(errors)}: {exc}; input files preserved") from exc
    with closing(hub):
        require(hub.registry == REGISTRY and not hub._setup_error, "registry or setup not loaded")
        source = hub._setup["custom_acp"]
        require(source == hub.local.app._custom_acp, "inconsistent custom ACP remapping")
        require(len(source) == 1 and source[0]["id"] != "goose" and
                source[0] == dict(preset, id=source[0]["id"]), "custom ACP dropped or still shadowing built-in")
    with closing(boot(data)) as reopened:
        require(reopened.registry == REGISTRY and not reopened._setup_error
                and reopened._setup["custom_acp"] == reopened.local.app._custom_acp == source,
                "ACP migration not stable on reopen")
    return "registry and both custom definitions preserved without a built-in collision"


def missing_registry(data):
    from hyperade_state_store.db import StateStore

    registry = data / "nodes.json"
    generation = "b" * 32
    with closing(StateStore(data)) as store, store.transaction() as db:
        db.execute("INSERT INTO node_generations VALUES ('peer',?)", (generation,))
        db.execute("""INSERT INTO tasks(node_id,adapter_id,thread_id,state,created_at,updated_at,node_generation)
                      VALUES ('peer','codex','t1','DONE',1,2,?)""", (generation,))
        db.execute("""INSERT INTO events(ts,node_id,adapter_id,thread_id,type,payload_json,node_generation)
                      VALUES (?,'peer','codex','t1','turn.completed',?,?)""",
                   (time(), json.dumps(dict(EVENT, node_id="peer")), generation))
    with closing(boot(data)):
        pass
    require(not registry.exists(), "missing registry overwritten")
    with closing(sqlite3.connect(data / "state.db")) as db:
        generations = db.execute("SELECT * FROM node_generations").fetchall()
        tasks = db.execute("SELECT state,revoked FROM tasks WHERE node_id='peer'").fetchall()
        events = db.execute("SELECT node_id,type,payload_json FROM events WHERE seq=1").fetchall()
        revoked = db.execute("SELECT * FROM revoked_generations").fetchall()
    if (not generations and tasks == [("DONE", 1)] and events == [("", "_purged", "{}")]
            and revoked == [("peer", generation)]):
        raise BaselineGap("missing nodes.json treated as empty: generation deleted, peer task revoked, event _purged")
    require(generations == [("peer", generation)] and not revoked and tasks == [("DONE", 0)]
            and events == [("peer", "turn.completed", json.dumps(dict(EVENT, node_id="peer")))],
            "unexpected change to orphan peer state")
    return "no replacement registry, revocation or event purge"


def clone(source, dest):
    # copytree alone loses the protected Windows DACL required by SetupStore.
    from hyperade_loopback_auth.fs import private_directory, write_private

    with private_directory(dest, create=True):
        for path in source.iterdir():
            target = dest / path.name
            if path.is_dir():
                clone(path, target)
            elif path.suffix == ".json":
                write_private(target, path.read_bytes())
            else:
                shutil.copy2(path, target)


def rollback(data):
    from hyperade_hub_gateway.setup import SetupStore
    from hyperade_node_agent.agents import read_agent_config

    # Operator-managed, offline whole-directory backup; not a simulated database downgrade.
    configs(data, "review-agent")
    fixture(data, 7)
    (data / "drop").mkdir()
    (data / "drop" / "notes.txt").write_bytes(b"release\x00notes")
    original = snapshot(data)
    backup = data.parent / "backup"
    clone(data, backup)
    require(snapshot(backup) == original, "incomplete backup")
    with closing(boot(data)) as hub, hub.store.transaction() as db:
        check_current(db)
        require(hub.registry == REGISTRY and hub._setup["host_node"]["port"] == 19191, "config not preserved")
        require(hub.local.app._custom_acp == hub._setup["custom_acp"] != [], "node config not preserved")
    require(snapshot(data)["state.db"] != original["state.db"], "upgrade did not change database")
    require(snapshot(backup) == original, "upgrade changed backup")
    data.rename(data.parent / "upgraded")
    clone(backup, data)
    require(snapshot(data) == original, "rollback directory or byte mismatch")
    require(SetupStore(data).load()["custom_acp"] == read_agent_config(data / "local-node" / "agent-config.json")[1],
            "restored private configurations unreadable")
    with closing(sqlite3.connect(data / "state.db")) as db:
        require(db.execute("SELECT max(version) FROM schema_version").fetchone() == (7,)
                and match(db, "releasecheck") == [1], "restored database not usable")
    return f"v7 to current to v7: all {len(original)} directory entries and file hashes restored"


CASES = {
    "v6-fts5": partial(migrate, version=6, expected="no such function: fts_text"),
    "early-v8": partial(migrate, version=8, expected="no such column: node_generation"),
    "v0.5.0-goose": collision,
    "missing-registry": missing_registry,
    "backup-rollback": rollback,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="Treat every remaining Track 2 gap as a failure")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    packages = ROOT / "packages"
    sys.path[:0] = [str(p) for base in (packages, packages / "adapters") for p in base.iterdir() if p.is_dir()]
    results = []
    for name, case in CASES.items():
        try:
            with isolation() as data:
                detail = case(data)
            status = "PASS"
        except BaselineGap as exc:
            status, detail = ("FAIL" if args.strict else "XFAIL"), str(exc)
        except Exception as exc:
            status, detail = "FAIL", f"{type(exc).__name__}: {exc}"
        results.append(dict(case=name, status=status, detail=detail))
        print(f"{status:5} {name}: {detail}")
    failed = any(row["status"] == "FAIL" for row in results)
    if args.json:
        report = dict(strict=args.strict, results=results, failed=failed)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
