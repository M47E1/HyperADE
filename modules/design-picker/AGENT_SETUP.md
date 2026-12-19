# Design Picker — Agent Setup

ID: `design-picker` · Hub · `nav_tab` · no special grant or browser dependency.

1. Run `python -B -S -X utf8 scripts/hyperade.py ext check modules/design-picker`.
2. After reviewing the source, load it on a development Hub with `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/design-picker`. For a managed catalog install, use `ext install design-picker`, then have the owner review the tree hash and confirm `ext enable design-picker`.
3. Outside demo mode, import the [example](README.md), review the Commander text, then clear the list. No page access is needed for this smoke test.

Keep the page-to-Hub step manual. Do not inject credentials, add an unauthenticated route, automate a browser or send the copied prompt.
