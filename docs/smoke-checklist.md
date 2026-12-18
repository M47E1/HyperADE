# HyperADE v0.6.1 · On-device smoke checklist

Run **1–3** on the integrated candidate, not in Live Demo. This is a test plan, not a pass report. For each case record the build SHA, OS, Python/CLI versions, result (pass/fail/blocked), and the evidence requested below. Missing hardware, a missing route or an unavailable catalog is **blocked**, not a pass. Keep paths, credentials, session IDs and raw logs out of the report.

## Prepare an isolated run

- Use a dedicated Windows test account, a disposable Git workspace, a checkout with its matching Web UI built, Python 3.10+ and a free loopback port 18089. Do not stop an existing Hub. Run the following in **both** PowerShell terminals at the checkout root, choosing the same fresh directory name for this run:

```powershell
$run = Join-Path $env:TEMP 'hyperade-smoke-061'
$state = Join-Path $run 'hub'
```

- Prepare a WSL 2 test distribution with Python 3.10+, SSH server and key-based access. Use an OpenSSH alias (example: `smoke-wsl`, port `2222`) with a previously verified host key, local forwarding permitted and no extra forwards. Start the test with WSL stopped. Do not shut down other users' workloads to obtain that state.
- In terminal A, record the cold baseline **before** starting the Hub. Keep the Hub running in the foreground. Use its authenticated desktop tab for the UI and same-origin API checks; inspect requests in the Network panel without exporting headers or cookies.

```powershell
wsl.exe --list --verbose
wsl.exe --list --quiet --running
Get-Process -Name vmmemWSL -ErrorAction SilentlyContinue
python -B -S -X utf8 scripts/hyperade.py up --listen 127.0.0.1:18089 --data-dir $state --web-dist packages/web-ui/dist --open
```

## 1. WSL SSH + 100 MiB Drop

- [ ] **Cold discovery.** Before any SSH command or entry into WSL, open Local Setup, refresh and rescan CLIs. Inspect `GET /api/setup/state` and repeat the three inventory commands in terminal B. Expect `wsl_running` to match the running list, the stopped distribution to stay stopped and no new WSL VM process. If WSL was already running, repeat on a cold test machine. A successful SSH connection later cannot prove this check.
- [ ] **Explicit start.** Now open the test distribution yourself and ensure its test SSH server is running. Refresh Setup: only running distributions should appear in `wsl_running`. In B run `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -p 2222 smoke-wsl python3 --version`. In **SSH Hosts**, enter the same alias, port and a display name, then **Test Connection → Connect**. Expect Python 3.10+ and an online SSH node with Drop enabled. Note its node ID locally.
- [ ] **Verify the bootstrap.** In B use the same Python and checkout as the Hub: `python -B -S -X utf8 -c "from scripts.build_node_pyz import build_node_pyz_bytes; print(build_node_pyz_bytes()[1])"`. In the remote SSH session, run `sha256sum ~/.cache/hyperade/agent/<digest>.pyz` with that digest. It must match. A `pyz_rolled_back` warning means the candidate agent did not start; do not count it as a pass.
- [ ] **Make a unique, non-sensitive payload** in B. Record the byte count (104857600) and SHA-256.

```powershell
$src = Join-Path $run 'drop-100MiB.bin'
python -B -S -X utf8 -c "import os,sys; f=open(sys.argv[1],'xb'); f.writelines(os.urandom(1<<20) for _ in range(100)); f.close()" $src
(Get-Item -LiteralPath $src).Length
(Get-FileHash -Algorithm SHA256 -LiteralPath $src).Hash
```

- [ ] **Interrupt and resume.** Select the SSH node in Drop. Throttle uploads in the test tab so there is time to interrupt. After a successful `/drop/chunk` with a nonzero `received`, take **only that tab** offline during the next chunk. Do not cancel, reload or close it. Restore the network, remove throttling and use Resume if retries stopped. Expect `POST /drop/status` on the same session. The next `X-HyperADE-Drop-Offset` must equal the receiver's confirmed `received` (greater than zero), not a fresh `/drop/init`.
- [ ] **Verify the actual file.** Expect one successful `/drop/finish` receipt for that node and size. In the WSL SSH session, substitute the node ID and the **receipt's** filename (collisions are renamed). Compare both size and SHA-256 with the sender, ignoring hex case.

```sh
file="${XDG_STATE_HOME:-$HOME/.local/state}/hyperade/nodes/<node_id>/drop/<receipt_name>"
wc -c < "$file"
sha256sum -- "$file"
```

**If it fails:** Check for unrelated WSL auto-starts, then verify the SSH alias, port, host fingerprint, non-interactive Python and forwarding policy. Never disable host-key checking. For a missing node builder use the matching source checkout. For a stuck upload check disk space, session expiry and the last acknowledged offset. A restart at zero, missing receipt or hash mismatch fails the case.

## 2. `hyperade ext install` + `@rag`

Use an approved HTTPS release catalog containing the candidate [local-rag](../modules/local-rag/README.md) archive, a test CLI and a controlled retrieval endpoint. For the query `smoke-marker`, have it return only synthetic data, for example:

```json
{"items":[{"title":"Smoke","source":"fixture.txt","snippet":"blue-orbit-17"}]}
```

- [ ] **Install, then inspect before trusting.** In B run the source equivalents below. The default catalog tracks the latest release. For a published candidate add `--version v0.6.1`; for a staged catalog use `--registry-url` with its approved HTTPS URL and same-host archive. Do not pass `--trust` or pre-accept warnings.

```powershell
python -B -S -X utf8 scripts/hyperade.py ext install local-rag --data-dir $state --json
python -B -S -X utf8 scripts/hyperade.py ext check (Join-Path $state 'extensions/local-rag') --json
```

- [ ] **Verify two hashes.** The install's `archive_sha256` must match the catalog. Expect `enabled: false`, `trusted: false` and no active provider. Check the Python AST scan, file list, permissions note and warnings. The extracted directory's `sha256` must match the fresh scan in **Extensions → Enable**, not necessarily the archive digest. Blocking findings or an unexpected change must stop activation. Cancel once to check it stays disabled, then review again and choose **Trust & enable** only for the verified tree.
- [ ] **Negative AST check.** In a disposable copy of `local-rag` outside the Hub's extension directories, append the text `eval("0")` to `backend.py`. Run only `hyperade ext check <copy-dir>` on the copy. Expect a nonzero exit and a `dynamic_exec` finding. Never import or enable this copy.
- [ ] **Attach a reference.** Save the test `endpoint_url` in the module settings. In Commander type `@rag smoke-marker`, select the provider and choose **Attach**. Check `POST /api/ext/local-rag/context`, preview the returned source and snippet, remove it and attach it again. Send a harmless prompt to the test CLI. Verify one reference to `fixture.txt` and `blue-orbit-17` in the submitted `<attached_context>` block, not merely a plausible model answer.

**If it fails:** Check catalog availability, version and archive digest. A direct `--ext-dir` load is not an install test. For `unsafe_directory`, check for links and whether the process can open every parent directory. Do not bypass a failed scan. If reload failed, refresh Extensions on the same Hub data directory. Check provider status, endpoint reachability and the [context response contract](extension-agent-guide.md) (32 KiB text cap).

## 3. MCP `request_approval` · disconnect must fail closed

Use the [built-in server](../packages/mcp-server/README.md) in terminal B: `python -B -S -X utf8 scripts/hyperade.py mcp`. Send these **one line at a time**, waiting for the initialize reply before continuing. Keep stdin open while inspecting the request. This fixture asks for a decision only; it runs no command.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"hyperade_request_approval","arguments":{"title":"Smoke A","summary":"Review a synthetic note","risk_level":"high"}}}
```

- [ ] **Pending.** Open **Inbox → Waiting for your decision** (等你决定). Expect exactly one matching MCP item, SSE `approval.external` and `inbox.updated`. Match its `request_id` to the external approval ID; the inbox row has its own `id`. Leave it unanswered through a long poll (over 25 seconds). It must not become approved.
- [ ] **Client disconnect.** Close the client's input stream (EOF, Ctrl+Z then Enter in a Windows console), not the Hub. Expect automatic cancellation, no pending item and no approval. If a result is delivered it must say `approved: false`. Confirm `cancelled` via `GET /api/inbox?status=all` and `GET /api/approvals/external/{id}` before restarting.
- [ ] **Hub restart while pending.** Start a fresh MCP session, repeat with title `Smoke B` and leave the client connected. While B is pending, stop **only the test Hub** in A with Ctrl+C. Restart it with the same command and `$state`. Reopen the authenticated tab. Both A and B must be absent from pending decisions; the inbox history should show cancellation, not a revived prompt. The in-memory external record may now return `404`. Reconnect the client and refresh once more; neither item may become actionable.
- [ ] **Filtered request.** In a fresh session change the title to `Smoke C` and the summary to the literal test phrase `Enter your password`. Never supply a password. Expect a filtered placeholder, no raw prompt in details, SSE or notifications, and no enabled Accept/Answer. With the authenticated test client verify `POST /api/inbox/{id}/resolve` with `{"decision":"accept"}` and `POST /api/approvals/external/{id}/respond` with `{"decision":"approve"}` both return `403` using their respective IDs. Decline the request and confirm `approved: false`.

**If it fails:** Check the Hub port, owner session, data directory, demo mode and whether stdin was closed too early. Do not pipe all frames through a command that immediately exits. Distinguish a replayed event from current state by re-reading the inbox. Any automatic approval, revived request or unfiltered sensitive prompt fails this check.

## Quick cross-checks

- [ ] **Second Look:** In a disposable chat with a completed reply, select a target without hard read-only support. Expect `prompt_only`, not `enforced`. Cancel a cross-node or permission-bypass confirmation and verify no new turn starts. If the label is wrong, check the target adapter's actual capabilities.
- [ ] **Task outputs:** Check `GET /api/tasks/digest` and register a small local test file in the task's `made` list. Compare the downloaded SHA-256 with the registered digest. Change the test file and retry the same download: it must not serve changed bytes. Check the task and artifact IDs before diagnosing a mismatch.
