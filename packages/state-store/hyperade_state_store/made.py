"""Scoped artifact metadata only. Callers verify files outside the transaction."""

from dataclasses import dataclass
from secrets import token_hex
from time import time

MAX_ITEMS = 12
MAX_BYTES = 2 * 1024 * 1024


class ArtifactLimitReached(ValueError):
    pass


class BindingChanged(ValueError):
    pass


@dataclass(frozen=True)
class Binding:
    task_id: str
    node_id: str
    adapter_id: str
    workspace_root_real: str
    scope: str = "task"


def task(db, task_id):
    row = db.execute("""SELECT id, node_id, node_generation, adapter_id, thread_id, workspace_id, created_at
                        FROM tasks WHERE id=? AND revoked=0""", (task_id,)).fetchone()
    # Do not let SQLite's numeric affinity alias distinct URL identifiers.
    if row is not None and str(row["id"]) == task_id:
        return dict(row)


def list_items(db, binding):
    rows = db.execute("""SELECT artifact_id, scope, task_id, node_id, adapter_id, workspace_root_real,
                                rel_path, size_bytes, sha256, created_at
                         FROM task_artifacts WHERE scope=? AND task_id=?
                         ORDER BY created_at DESC, rel_path""", (binding.scope, binding.task_id))
    items = []
    for row in rows:
        item = dict(row)
        if (item.pop("workspace_root_real") != binding.workspace_root_real
                or item["node_id"] != binding.node_id or item["adapter_id"] != binding.adapter_id):
            raise BindingChanged()
        items.append(item)
    return items


def register(db, binding, files):
    """Atomically upsert rel_path -> (size, sha256), preserving IDs and creation times."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    existing = {item["rel_path"] for item in list_items(db, binding)}
    if len(existing | files.keys()) > MAX_ITEMS:
        raise ArtifactLimitReached()
    if not files or any(not 0 <= size <= MAX_BYTES for size, _ in files.values()):
        raise ValueError("Invalid artifact batch")
    now = time()
    db.executemany(
        """INSERT INTO task_artifacts(artifact_id, scope, task_id, node_id, adapter_id,
                                      workspace_root_real, rel_path, size_bytes, sha256, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(scope, task_id, rel_path) DO UPDATE SET
               size_bytes=excluded.size_bytes, sha256=excluded.sha256""",
        (("art-" + token_hex(16), binding.scope, binding.task_id, binding.node_id, binding.adapter_id,
          binding.workspace_root_real, path, size, digest, now) for path, (size, digest) in files.items()),
    )
    items = {item["rel_path"]: item for item in list_items(db, binding)}
    return [items[path] for path in files]
