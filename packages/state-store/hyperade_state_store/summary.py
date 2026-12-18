"""Read-only task digest. All times are Hub receipt times in Unix seconds."""

from time import time

_LIMIT = 10
_SECTIONS = ("progress", "stuck", "waiting")

# A pending decision takes precedence over inactivity. Streaming deltas are
# durable events but do not change the state machine's updated_at.
_DIGEST = """
    SELECT t.id, t.node_id, t.adapter_id, t.thread_id, t.state, t.updated_at,
           coalesce(nullif(substr(t.title, 1, 160), ''), 'N/A') AS title,
           CASE
             WHEN t.state='WAITING_APPROVAL' OR EXISTS (
                 SELECT 1 FROM decision_items d WHERE d.status='pending'
                 AND d.node_id=t.node_id AND d.adapter_id=t.adapter_id AND d.thread_id=t.thread_id
             ) THEN 'waiting'
             WHEN t.state='RUNNING' AND t.updated_at < :idle AND NOT EXISTS (
                 SELECT 1 FROM events e WHERE e.node_id=t.node_id AND e.adapter_id=t.adapter_id
                 AND e.thread_id=t.thread_id AND e.node_generation=t.node_generation AND e.ts >= :idle
             ) THEN 'stuck'
             WHEN t.state='ABORTED' AND t.updated_at >= :recent THEN 'stuck'
             WHEN t.state='RUNNING' OR (t.state='DONE' AND t.updated_at >= :recent) THEN 'progress'
           END AS section
    FROM tasks t WHERE t.revoked=0 ORDER BY t.updated_at DESC, t.id DESC
"""


def digest(db, *, now=None):
    now = time() if now is None else now
    groups = {key: [] for key in _SECTIONS}
    if db is not None:
        for row in db.execute(_DIGEST, {"idle": now - 120, "recent": now - 3600}):
            section = row["section"]
            if section and len(groups[section]) < _LIMIT:
                item = dict(row)
                del item["section"]
                groups[section].append(item)
                if all(len(items) == _LIMIT for items in groups.values()):
                    break
    return dict(groups, generated_at=now)
