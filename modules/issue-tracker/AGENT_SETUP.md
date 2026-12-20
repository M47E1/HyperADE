# Issue Tracker — Agent Setup

ID: `issue-tracker` · Hub · `nav_tab` · on-demand network access.

1. Run `python -B -S -X utf8 scripts/hyperade.py ext check modules/issue-tracker`. Expect only `network_import` warnings and no errors: the module uses the Python standard library for HTTPS requests to the issue tracker you configure.
2. Choose one:
   - Managed install: `python -B -S -X utf8 scripts/hyperade.py ext install issue-tracker`. After the owner reviews the installed directory hash and warnings, run `python -B -S -X utf8 scripts/hyperade.py ext enable issue-tracker --accept-warnings`.
   - Development only, from reviewed source: `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/issue-tracker`.
3. Outside demo mode, choose a [template](README.md) and save in this tab, not generic extension settings. Jira uses Bearer unless an email is stored alongside the token. Verify the email and key fields stay blank after reload. Do not send credentials in chat.
4. Only with permission, use **Pull issues** and review the plan before pasting. Otherwise, dry-run the review with offline sample issues, without credentials or a network request.

GitHub requires a trusted local `gh`, `gh.exe` or Windows `gh.cmd` on an absolute path. Keep the fixed argument list, disabled shell, disabled prompts and telemetry, time limit, DNS checks and single-origin credentials. No unrestricted proxy, command field or automatic Git actions.
