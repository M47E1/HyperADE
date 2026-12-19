# Cloud VM Recipes

Prepare RunPod, Vast.ai and Lambda worker launch cards locally. Rendering does not rent a VM, open a connection, request an invitation, download code or start a worker. The user controls provisioning and billing.

1. Enter the invitation's HTTPS endpoint (without credentials, query or fragment). Optional GPU and region strings are **labels**, not resource requests. They are included in the worker's `--provider` display value.
2. Render and copy the single-line POSIX shell recipe for your host. On the VM, use a private interactive terminal and Python 3.10+. Transfer the matching standalone `worker.py` from the trusted Hub release and check its SHA-256 against `worker_sha256` in the invitation.
3. Replace **only** `<HUB_NODE_ID>` and `<HUB_PUBLIC_KEY>` with the verified Hub identity. Keep the enclosing quotes. Confirm the endpoint before running in the verified worker directory. Do **not** replace `<INVITE_TOKEN>` in the command.
4. The fixed Python launcher prompts for the one-time invitation via `getpass` on the VM and hands it to the worker CLI in memory. Use a terminal with echo suppression; cancel if unavailable. No real invite belongs in shell history, a startup script, the module form or the clipboard recipe.
5. Check Fleet. The inference service should listen locally on port 8000. The command does not enable remote commands or Drop. Stop the worker and release the instance when finished.

## Authenticated routes under `/api/ext/cloud-vm-recipes/`

- `GET recipes` returns `recipes` with provider ID, name and steps.
- `POST render` returns cards with a `command`. Omit `provider` for all three, or use `runpod`, `vastai` or `lambda`. Maximum 4 KiB JSON. Labels are printable, up to 64 characters each. The optional `invite_token` is a **prompt label only**, in angle brackets with uppercase letters, digits and underscores. Actual invite values are rejected. No inputs are saved.

```json
{"hub_url":"https://hub.example.org","invite_token":"<INVITE_TOKEN>","gpu":"H100","region":"us-west"}
```

See [Agent setup](AGENT_SETUP.md).
