"""Antigravity's ACP launch options and native transcript projection."""

import os
from pathlib import Path

from hyperade_adapter_acp.adapter import IMAGE_BUDGET, UPDATES, AcpAdapter
from hyperade_adapter_base.discovery import find_cli

from .store import TranscriptStore
from .transport import AcpClient, UNCERTAIN, _agy_args


class AgyAcpAdapter(AcpAdapter):
    id = "agy-acp"
    display_name = "Antigravity ACP"

    def __init__(self, node_id="local", *, exe=None, app_data_dir=None, brain_dir=None,
                 workspace_roots=None, spawn=None, timeout=15, prompt_timeout=300, skip_permissions=False):
        app_data = Path(app_data_dir or Path.home() / ".gemini" / "antigravity")
        roots = workspace_roots if workspace_roots is not None else (
            os.environ.get("AGY_WORKSPACE_ROOTS") or os.getcwd()).split(os.pathsep)
        store = TranscriptStore(brain_dir or app_data / "brain", filter(None, roots))
        super().__init__(node_id, adapter_id=self.id, display_name=self.display_name, cli_name="agy",
                         cli_args=_agy_args(app_data, skip_permissions), exe=exe, cli_suffixes=None,
                         history_store=store, spawn=spawn, timeout=timeout,
                         prompt_timeout=prompt_timeout, skip_permissions=skip_permissions)
