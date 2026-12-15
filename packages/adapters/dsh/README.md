# DeepSeek Harness

Python 3.10+, stdlib and in-repo modules only. Detects `dsh` on `PATH` or the Windows desktop installation without launching it.

Runs `dsh --profile headless --json` per turn, sends UTF-8 prompt text over stdin, and continues with `--session-id` when a previous run reported an ID. JSON text arrives when the upstream step commits; plain text is a final-answer fallback. Steering stops and restarts the process; headless has no live approval channel.

`HYPERADE_DSH_PROFILE` selects a compatible profile and `HYPERADE_DSH_PATCH` may point to a regular local patch file. Model and effort are managed by the selected DSH profile.
