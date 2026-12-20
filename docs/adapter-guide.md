# Adding a coding agent adapter

Start with a scripted protocol test, then integrate with a Node Agent. Launch a checkout via `python3 scripts/hyperade.py node` or `hub` without configuring the Python import path. Do not equate launching a fresh job with resuming an existing session.

## Use the bundled transports first

| Verification tier | Adapters |
| --- | --- |
| Live-tested | Codex (`codex`), Claude Code (`claude-code`), Antigravity (`agy-acp`) |
| Protocol-tested & contract-verified (not installed locally on 2026-12-19) | OpenCode (`opencode`), Gemini CLI (`gemini-cli`), Pi RPC (`pi-rpc`), DeepSeek Harness (`dsh`) |
| Experimental ACP presets | Kimi Code (`kimi-code`), Qwen Code (`qwen-code`), Goose (`goose`), Augment Code (`auggie`), Cline (`cline`), GitHub Copilot (`copilot`) |

Only the first tier reflects live CLI verification. [DSH](../packages/adapters/dsh/README.md) uses the headless CLI with JSON output, not a desktop session.

**Gemini CLI** (`gemini-cli`, `gemini --acp`) and **OpenCode** (`opencode`, `opencode acp`) enforce `read_only` at the ACP permission gateway: deny write requests independently of the CLI's selected mode. Classify 429 and rate-limit RPC errors as quota failures so Commander can suggest a handoff. This guard is not an OS sandbox.

**Claude ACP** (`claude-acp`) is a separate built-in bridge, not the native `claude-code` adapter. Install `@agentclientprotocol/claude-agent-acp` on the node (`npm install -g @agentclientprotocol/claude-agent-acp`). Make `claude-agent-acp` available on the node's PATH, then rescan for automatic discovery. The bridge uses ACP v1 over stdio.

The [universal ACP engine](../packages/adapters/acp/README.md) also accepts the `HYPERADE_ACP_CUSTOM` environment variable as a JSON array, for example `[{"id":"extra-acp","display_name":"Extra ACP","command":"extra","args":["--acp"]}]`. Set it on the machine running the CLI, on an operator-controlled node. Use a distinct ID matching `^[a-z0-9][a-z0-9_-]{0,31}$`. Installed presets can be discovered automatically; `HYPERADE_ENABLE_ADAPTERS` lets the operator select IDs explicitly. The Hub gets custom IDs from the paired node's health snapshot over the protected hop and checks the pinned identity, rather than accepting IDs from browser input. No additional adapter dependency is needed in the Hub.

## 1. Implement `AgentAdapter`

See the [execution policy contract](../packages/protocol/fixtures/execution_policy.json). Advertise `policy_support` on the adapter and in `health()`: `enforced` means a CLI or permission gate applies the policy, `prompt_only` is advisory, and `unsupported` rejects the request. Omitting `execution_policy` preserves host defaults. Explicit `read_only` overrides host launch defaults; `workspace_auto` requires a verified managed worktree; `full_access` requires the direct desktop owner and embedded node. Retain policy and node-only worktree parameters on steer; never accept `worktree_env` from the wire.

Claude ACP and Antigravity try `session/set_mode` and independently gate ACP permission requests. Under enforced read-only, the [write guard](../packages/adapters/acp/hyperade_adapter_acp/permissions.py) rejects edits, commands, diffs and unknown tools before the inbox, using `reject_once` or cancellation. This gate only covers requests the CLI sends; permission bypass downgrades read-only to `prompt_only`. ACP prefixes advisory instructions on both initial and restarted prompts. Unverified ACP integrations must not claim hard read-only.

ACP permission requests for `ExitPlanMode` and `AskUserQuestion` always wait for a human, including under `full_access`. Native transcript reconciliation matches the sent prompt but displays the original user text.

Pass the node's [worktree environment](../packages/protocol/fixtures/worktree_runtime.json) to the child process, not the parent environment. Do not reuse a resident process across different policy or port-slot settings. Pi RPC requires a resumable session to switch slots. Retire idle worktree connections on unregister. A shared `@link` directory is not an isolated copy.

Keep the adapter in its own import package alongside the [existing adapters](../packages/adapters/). Depend on Python 3.10+ and [adapter base](../packages/adapters/base/README.md), not on the Hub, its HTTP server, or another adapter. The [protocol source](../packages/adapters/base/hyperade_adapter_base/protocol.py) defines the exact method signatures.

| Interface | What to implement |
| --- | --- |
| `id`, `display_name`, `capabilities` | Use a stable ID and exactly the five boolean flags: `steer`, `approvals`, `media`, `models`, `workspaces`. Advertise only supported behavior. |
| `health()`, `list_workspaces()` | `health()` returns boolean `online` and matching `adapter_id`; keep it cheap and side-effect free. Workspace entries expose `id` and `name`. |
| `list_threads(*, cursor=None, limit=40)`, `get_thread(thread_id)` | List with `threads`, `next_cursor`, and boolean `has_more`; detail includes `id`, `messages`, and, for approval-capable adapters, current `pending_approvals` with the same payload as `turn.approval_required`. Unknown thread IDs return `404`. |
| `start_turn(req)` | Call `normalize_turn_request(req)`; preserve prompt whitespace and reject invalid input (`400`). Return a submission receipt with `status` and `thread_id`. Completion or failure arrives via events, not the receipt. |
| `steer_or_stop(thread_id, action, text="")`, `answer_approval(thread_id, request_id, decision)` | Reject unknown actions (`400`). For unsupported features return `400` or `501`; if approvals are supported, an unknown approval request returns `404`. Keep request IDs scoped to the originating turn and connection. |
| `stream_events(*, since_seq=0)`, `close()` | Yield `AgentEvent` objects, not SSE text. On close, wake stream readers and release only the transport and processes this adapter owns. |

Read the [Codex](../packages/adapters/codex/README.md) and [ACP](../packages/adapters/agy-acp/README.md) adapters for resident subprocess patterns, and [Claude Code](../packages/adapters/claude-code/README.md) for per-turn subprocesses. Preserve the agent's permission prompts and avoid implicit permission changes. In particular, do not copy the bundled ACP permission override as a default for a new integration.

For [Room MCP](architecture.md#room-mcp), `claude-code` and `codex` use temporary per-turn launch settings (`--room-only --room-token-file <path>`). Keep the seat binding out of persistent CLI settings and logs. Do not reuse it across turns or assume that every adapter supports injection.

## 2. Queue work, publish events, deduplicate submissions

Create `EventHub(node_id, adapter_id)` and `IdempotencyLedger()` **per adapter instance**. This fragment goes inside your adapter class; `_reserve_and_enqueue` is your own short, non-blocking queue operation, not a base-package method:

```python
from hyperade_adapter_base import EventHub, IdempotencyLedger, normalize_turn_request

def start_turn(self, req):
    req = normalize_turn_request(req)
    if req.request_id is None:
        return self._reserve_and_enqueue(req)
    receipt = self._ledger.get_or_create(
        req.request_id, lambda: self._reserve_and_enqueue(req)
    )
    return dict(receipt)

def stream_events(self, *, since_seq=0):
    return self._events.stream(since_seq=since_seq)
```

- In `__init__`, set `self._events = EventHub(node_id, self.id)` and `self._ledger = IdempotencyLedger()`. Reserve the thread ID and enqueue exactly one job in the ledger factory. It runs under the ledger lock: do not call RPCs, wait for a subprocess, or re-enter the ledger there. Return a stable receipt, and do not mutate ledger-cached values after storing them.
- A caller retries a submission with the **same** `request_id`. Successful receipts are reused only until TTL or eviction and only within the process. The ledger does not cache raised exceptions or persist state; it cannot prove that a disconnected agent did not accept a write. Do not replay uncertain writes on reconnect. If the queue cannot accept the job, fail before publishing a receipt or a start event.
- In the worker, publish `self._events.publish("turn.started", payload, thread_id=thread_id)`, followed by events like `turn.delta`. Publish `thread.updated` when an upstream session ID becomes available after the local receipt. Close each accepted turn with `turn.completed` or `turn.failed`, including a useful error without secrets. Attach a `thread_id` to every non-heartbeat event sent to the wire.
- `EventHub` replays retained events **strictly after** the cursor, then waits for live events. Idle heartbeats are not retained and can consume sequence numbers. Sequence gaps are normal, and a stale adapter cursor gets only what remains in the buffer. `EventHub.close()` wakes its readers. The Node Agent and Hub handle HTTP/SSE encoding and use their own cursors.

## 3. Run the shared contract with a fake transport

In your adapter's test module, inherit `AdapterContractMixin` and `unittest.TestCase`. Implement `make_adapter()` to return a **fresh, isolated instance** backed by a fake CLI transport, ready to accept prompts and publish `turn.started`. The default `cleanup_adapter()` calls `close()`; override it if the fixture also owns pipes or files. The suite exercises metadata, health, turn receipt and deduplication, thread listing/detail, cursored stream replay, and the action/approval boundaries.

Use the [Codex contract fixture](../packages/adapters/codex/tests/test_codex_adapter.py) or the [Claude Code fixture](../packages/adapters/claude-code/tests/test_claude_code_adapter.py) as a pattern. This example runs the existing Codex suite from the repository root in PowerShell, with no real CLI or login:

```powershell
$env:PYTHONPATH = 'packages/adapters/base', 'packages/adapters/codex' -join [IO.Path]::PathSeparator
python -B -X utf8 -m unittest discover -s packages/adapters/codex/tests -v
```

Add focused cases for malformed or oversized native messages, cancellation, connection loss after a write, and shutdown with an active reader. For a resident CLI, test that reconnecting does not submit the last prompt again. For per-turn processes, test that resuming uses the correct upstream session ID. Use the shared process supervisor for owned CLI processes: Windows Job Objects and POSIX process groups keep teardown scoped to the owned tree. Use argument vectors and stdin rather than shell-interpolated prompts.

## 4. Register with `PluginRegistry`

The [Node Agent](../packages/node-agent/README.md) uses explicit registration, not filesystem scanning. In your embedding application, register the factory before creating the node:

```python
from hyperade_node_agent import NodeApp, PluginRegistry

def make_node(adapter_id, factory, private_state_dir):
    plugins = PluginRegistry()
    plugins.register(f"adapter:{adapter_id}", factory)
    return NodeApp(plugins=plugins, data_dir=private_state_dir, drop_enabled=False)
```

Pass a factory callable that accepts `node_id=` and returns an adapter whose `id` matches the suffix after `adapter:`. The discovery thread runs the factories, and health reflects attached adapters once they are ready. Registering the same name twice raises `ValueError`; a registered factory for a built-in ID overrides that default factory in discovery. If you pass `adapters={...}` instead, `NodeApp` uses the supplied instances and skips discovery. Call `close()` on the `NodeApp` when finished.

The stock Hub does not load arbitrary plugin factories, but can route a valid custom ID advertised by a paired Node Agent. The Web UI uses the reported display name or the ID if no built-in label exists. The shared wire routes and capability flags still apply; registration does not create custom request hooks.
