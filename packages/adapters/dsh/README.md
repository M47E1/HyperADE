# DeepSeek Harness

Python 3.10+, stdlib and in-repo modules only. Detects `dsh` on `PATH` or the Windows desktop installation without launching it.

Runs `dsh --profile headless --json` per turn, sends UTF-8 prompt text over stdin, and continues with `--session-id` when a previous run reported an ID. JSON text arrives when the upstream step commits; plain text is a final-answer fallback. Steering stops and restarts the process; headless has no live approval channel.

`HYPERADE_DSH_PROFILE` selects a compatible profile and `HYPERADE_DSH_PATCH` may point to a regular local patch file. Model and effort are managed by the selected DSH profile.

## Verification

The 2026-12-19 probe found no local `dsh` CLI. DSH remains protocol-tested: headless CLI/JSON only, not a live CLI or desktop session test.

| Verification tier | Adapters |
| --- | --- |
| Live-tested | Codex (`codex`), Claude Code (`claude-code`), Antigravity (`agy-acp`) |
| Protocol-tested & contract-verified (not installed locally on 2026-12-19) | OpenCode (`opencode`), Gemini CLI (`gemini-cli`), Pi RPC (`pi-rpc`), DeepSeek Harness (`dsh`) |
| Experimental ACP presets | Kimi Code (`kimi-code`), Qwen Code (`qwen-code`), Goose (`goose`), Augment Code (`auggie`), Cline (`cline`), GitHub Copilot (`copilot`) |
