# Quota Panel — Agent Setup

ID: `quota-panel` | Target: `hub` | Slot: `nav_tab` | Grant: `usage.read`

## Quick Setup

1. Validate source: `python -B -S -X utf8 scripts/hyperade.py ext check modules/quota-panel`.
2. For a catalog containing this release, run `python -B -S -X utf8 scripts/hyperade.py ext install quota-panel`. Review the tree hash and permissions before owner confirmation with `python -B -S -X utf8 scripts/hyperade.py ext enable quota-panel`.
3. Alternatively, on a compatible development Hub, load reviewed source explicitly with `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/quota-panel`.
4. Outside demo mode, open **Quota Panel**. Check the UTC periods and use **Refresh usage** after a turn finishes. Add a local reset time, save, reopen, then remove and save to verify persistence.

## Integration

`ctx.usage_turns()` returns metric fields only. Preserve the manifest grant declaration. Store settings only through `ctx.data_dir`; never derive a Hub path or query an agent or provider. Use the tab or authenticated [schedule routes](README.md#routes), not the generic settings endpoint.
