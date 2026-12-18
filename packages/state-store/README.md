# Hub state store

The Hub opens `<data-dir>/state.db` using Python's standard `sqlite3`. Use a trusted, local data directory for one Hub. The database and WAL sidecars are private files (owner-only DACL on Windows, mode `0600` on POSIX), not encrypted. Do not share the database: events may contain agent output and clips contain their original text.

- Use `with store.transaction() as db:` for operations in `tasks`, `events` and the clip helpers. The store serializes access to one connection. Migrations run in version order at open.
- A task is keyed by node, adapter and thread. Only a new user turn or restart-mode steer receipt can reopen a terminal task. Cached receipts and native steering do not increment the turn count. Startup and stream-gap reconciliation read thread details without issuing commands. An approval wait never expires into a grant.
- Event timestamps for retention are Hub receipt times in Unix seconds. `payload_json` preserves the SSE object without its Hub sequence. The latest 50,000 events or seven days, whichever is smaller, are kept at each pruning pass (startup and every 1,000 writes). Mode switches invalidate cursors; simulated events are not persisted.
- Live subscribed notifications are committed alongside the event and task update. Each channel has its own compact retry row. The queue keeps the newest 128 rows per subscription, dropping the oldest on overflow. The worker sends outside the transaction and leaves unconfirmed deliveries pending on shutdown, so a crash can cause a duplicate. This queue is unrelated to Drop's file Outbox.
- Quick clips expire after 24 hours; only the latest ten are listed. Their SSE events contain metadata only.

Run from the repository root:

```sh
python -B -S -X utf8 -m unittest discover -s packages/state-store/tests -t .
```
