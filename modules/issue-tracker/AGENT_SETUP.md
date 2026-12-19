# Issue Tracker — Agent Setup

ID: `issue-tracker` · Hub · `nav_tab` · on-demand network access.

1. Run `python -B -S -X utf8 scripts/hyperade.py ext check modules/issue-tracker`. Expect network import warnings for the standard HTTPS client, socket and URL parsing, not errors.
2. For development, load reviewed source with `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/issue-tracker`. When available in the catalog use `ext install issue-tracker` and owner-confirmed `ext enable issue-tracker`.
3. Outside demo mode, choose a [template](README.md) and save in this tab, not generic extension settings. Verify the key field stays blank after reload. Do not send a key in chat.
4. Only with permission, use **Pull issues** and review the plan before pasting. Otherwise, dry-run the review with offline sample issues, without credentials or a network request.

GitHub requires a trusted local `gh` executable. Keep the fixed argument list, disabled shell, disabled prompts and telemetry, time limit, DNS checks and single-origin credentials. No unrestricted proxy, command field or automatic Git actions.
