"""Global worktree slots. Callers own the transaction, including rollback."""

import json
from time import time

WORKTREE_SLOT_MIN = 1
WORKTREE_SLOT_MAX = 64
WORKTREE_PORT_BASE = 19000
WORKTREE_PORT_STRIDE = 10


class WorktreeSlotExhausted(RuntimeError):
    pass


def port_base(slot_id: int) -> int:
    if type(slot_id) is not int or not WORKTREE_SLOT_MIN <= slot_id <= WORKTREE_SLOT_MAX:
        raise ValueError("Invalid worktree slot")
    return WORKTREE_PORT_BASE + slot_id * WORKTREE_PORT_STRIDE


def _slot(row):
    slot = dict(row)
    slot["linked_dirs"] = json.loads(slot.pop("linked_dirs_json"))
    slot["port_base"] = port_base(slot["slot_id"])
    return slot


def get_slot(db, repo_hash, task_id):
    row = db.execute("SELECT * FROM worktree_slots WHERE repo_hash=? AND task_id=?",
                     (repo_hash, task_id)).fetchone()
    return _slot(row) if row else None


def allocate_slot(db, repo_hash, task_id, *, linked_dirs=(), now=None):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if existing := get_slot(db, repo_hash, task_id):
        return existing
    used = {row[0] for row in db.execute("SELECT slot_id FROM worktree_slots")}
    for slot_id in range(WORKTREE_SLOT_MIN, WORKTREE_SLOT_MAX + 1):
        if slot_id not in used:
            db.execute("INSERT INTO worktree_slots VALUES (?, ?, ?, ?, ?)",
                       (repo_hash, task_id, slot_id, json.dumps(list(linked_dirs)), time() if now is None else now))
            return get_slot(db, repo_hash, task_id)
    raise WorktreeSlotExhausted("No free worktree slots")


def release_slot(db, repo_hash, task_id):
    return db.execute("DELETE FROM worktree_slots WHERE repo_hash=? AND task_id=?",
                      (repo_hash, task_id)).rowcount == 1


def list_slots(db, repo_hash=None):
    rows = db.execute("SELECT * FROM worktree_slots WHERE ? IS NULL OR repo_hash=? ORDER BY slot_id",
                      (repo_hash, repo_hash))
    return [_slot(row) for row in rows]
