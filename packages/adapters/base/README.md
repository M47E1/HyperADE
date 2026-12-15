# HyperADE adapter base (Wave 2A)

Python 3.10+ standard library only. Put this directory on `PYTHONPATH`; no
installation or other repository packages are needed. This package supplies an
adapter interface and event records, not an HTTP server or SSE encoder.

- **Adapters:** Implement `AgentAdapter`. Call `normalize_turn_request` on a
  `TurnRequest` or mapping to validate it, preserve prompt whitespace and
  normalize a list or tuple of attachment objects to a tuple. Invalid fields
  raise `AdapterError` with status 400.
- **Events:** `EventHub` replays retained published events strictly after the
  cursor, then waits for live events. A stale cursor receives what is still
  retained; no gap event is injected. Idle heartbeats are specific to the
  subscriber, share the sequence counter and do not occupy replay slots.
  `latest_seq()` includes heartbeats, so gaps are normal. Include `thread_id`
  on turn events for wire consumers; `to_dict()` omits it when absent.
  `close()` wakes subscribers and ends streams without draining the buffer.
  External stop signals are checked at most 100 ms apart while waiting.
- **Receipts:** Call `ledger.get_or_create(request_id, factory)` for atomic
  deduplication. A successful result (even `None`) is cached until the
  insertion TTL or LRU eviction. Exceptions are not cached. The ledger is
  process-local, returns values by reference and runs factories under its
  lock. Keep factories short and never call the same ledger from a factory.
- **JSON:** `strict_json_loads` accepts text or UTF-8 bytes, defaults to 4 MiB,
  and rejects oversized input, duplicate keys and non-finite numbers.

To reuse the six contract tests, subclass `AdapterContractMixin` and
`unittest.TestCase`. Return a fresh isolated adapter from `make_adapter()`,
configured to accept test prompts and emit `turn.started` for new turns.
Optionally override `cleanup_adapter()` to release fixture resources and close
the adapter, and `contract_timeout_seconds` for slower event delivery.

Run the bundled self-tests from this directory on the host's Python 3.10.11:

```powershell
python -B -X utf8 -m unittest discover -s tests -v
```
