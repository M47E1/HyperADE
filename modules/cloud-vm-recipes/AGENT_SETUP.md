# Cloud VM Recipes — Agent Setup

ID: `cloud-vm-recipes` · Hub · `nav_tab` · text generation only.

1. Run `python -B -S -X utf8 scripts/hyperade.py ext check modules/cloud-vm-recipes`.
2. For development, load reviewed source with `python -B -S -X utf8 scripts/hyperade.py up --ext-dir modules/cloud-vm-recipes`. For catalog installs use `ext install cloud-vm-recipes`, then owner-confirmed `ext enable cloud-vm-recipes`.
3. Outside demo mode, use the [example](README.md) to inspect the three rendered cards. Check that the Hub identity placeholders and interactive prompt label remain in the command. No invitation, cloud account or running worker is required.

Never ask for a real invite, run the recipe automatically or add remote execution flags. The operator must confirm the Hub identity and worker digest independently.
