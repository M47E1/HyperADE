# Claude Code adapter

Requires Python 3.10+, `hyperade_adapter_base` from this repository, and an installed, authenticated Claude Code CLI for real turns. No third-party Python dependencies. `health()` reports CLI discovery without starting a process or checking credentials.

```python
from hyperade_adapter_base import TurnRequest
from hyperade_adapter_claude_code import ClaudeCodeAdapter

adapter = ClaudeCodeAdapter(default_cwd=r"C:\work\project")
try:
    print(adapter.list_workspaces())
    print(adapter.list_threads(limit=20))
    turn = adapter.start_turn(TurnRequest(prompt="Summarize this project", request_id="summary-1"))
    for event in adapter.stream_events(since_seq=0):
        if event.payload.get("initial_thread_id") != turn["thread_id"]:
            continue
        if event.type == "turn.delta":
            print(event.payload["text"], end="", flush=True)
        if event.type in {"turn.completed", "turn.failed"}:
            print("\n", adapter.get_thread(event.thread_id))
            break
finally:
    adapter.close()
```

- Pass `thread_id` to resume a session and `workspace_id` to choose a discovered working directory. A new turn initially returns a local ID; `thread.updated` carries the CLI session ID once known. Either ID works with `get_thread()` or `steer_or_stop(id, "stop")` while the session is retained. Retry the same turn with the same `request_id`.
- The local projection reads `~/.claude/projects/<encoded>/*.jsonl` by default. Override it with `projects_dir`. It skips links and reparse points, caches results for two seconds, and limits discovery to 128 folders and 4,096 entries (256 per folder). It projects up to 96 files, reading at most 512 KiB per file across its head and tail. The projection does not modify logs; the CLI itself can persist sessions and use tools under its configured permissions.
- Prompts are sent as UTF-8 on stdin, not on the command line. Windows `.cmd` and `.ps1` shims restrict option values to safe launcher characters; a native `.exe` is preferred. The adapter never changes permission mode unless configured with `permission_mode`. `steer_mode: "restart"` stops the active turn and resumes the same session with the new prompt; it does not inject text into the running process. File and media attachments are supported (up to 8 per turn); `prompt_with_files` adds local file references to the prompt.
- `list_threads()` returns an opaque decimal-string `next_cursor` until the final page. Pass it back unchanged; integer inputs remain accepted for older local callers. `get_thread()` includes `messages` as `{"role": "user" | "assistant", "text": "..."}` and a `running` flag.

## Step 0: CLI verification (2026-12-19)

`claude --version` reported `2.1.123 (Claude Code)`. The relevant options listed by `claude --help` were:

- `--input-format stream-json`, `--output-format stream-json`, `--include-partial-messages`, `--replay-user-messages`
- `--effort`: `low`, `medium`, `high`, `xhigh`, `max`
- `--permission-mode`: `acceptEdits`, `auto`, `bypassPermissions`, `default`, `dontAsk`, `plan`
- `--bare`, `--strict-mcp-config`

The adapter lists all five effort levels and forwards the selected value unchanged, including `xhigh` and `max`. This verifies the CLI options, not availability on every model.

**Interactive approvals stop at Step 0.** The help output listed neither `--permission-prompt-tool` nor a native ACP subcommand. Stream formats and permission modes do not establish a public way to answer individual approval requests. The adapter keeps one `claude -p` process per turn, reports `capabilities["approvals"] = False`, and raises `400 unsupported` from `answer_approval()`.

## Host tests

From the repository root in PowerShell, with the shared base present and Python 3.10 on `PATH`:

```powershell
$env:PYTHONPATH = "$PWD\packages\adapters\base;$PWD\packages\adapters\claude-code"
python -B -S -X utf8 -m unittest discover -s packages/adapters/claude-code/tests -v
```

The suite includes the shared adapter contract and uses in-process CLI mocks, not the installed Claude executable or an account.
