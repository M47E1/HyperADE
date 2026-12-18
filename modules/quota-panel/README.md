# Quota Panel (`quota-panel`)

The Usage tab reports **observed HyperADE activity**, not a provider balance, subscription limit or estimate. It never contacts an external service. Reminders are manual; reaching zero does not reset a counter or execute an action.

## Metrics

- Today starts at 00:00 UTC; this week starts Monday at 00:00 UTC. A turn belongs to the period in which it finished. Each row is one engine (`adapter_id`) on one `node_id`.
- The Hub supplies the latest confirmed terminal task outcomes and earlier start/end pairs still in its bounded event history. Running, inferred and revoked tasks are not counted as successes. History can be incomplete after pruning, disconnects or missing pairs. A thread's lifetime turn count is never attributed to today.
- Elapsed time is the sum of observed turn durations. Success is completed turns divided by completed plus aborted turns. Missing durations or a zero denominator yield `null` (displayed as `N/A`). No records yields zero turns.

## Routes

All routes below require Hub authentication under `/api/ext/quota-panel/`.

- `GET summary` → `as_of`, `today`, `week`, and `groups`. Each period includes `turns`, `duration_ms` and `success_rate` (0–1 or null).
- `GET schedules` → `{"reset_schedules":[]}` initially.
- `POST schedules` replaces the entire list atomically. Add, edit or remove rows and save; send an empty list to clear. Maximum 16 KiB UTF-8 and 32 rows. Each label must be unique, printable, trimmed and 1–80 characters. Use ISO dates with a time and explicit UTC offset or `Z`, to minutes or seconds. The editor displays browser-local times.

```json
{"reset_schedules":[{"label":"Weekly review","reset_at":"2030-01-07T09:00:00+08:00"}]}
```

Only `schedules.json` in the module's private data directory is retained. No prompts, credentials or external URLs are needed. See [Agent setup](AGENT_SETUP.md).
