"""Optional adapters for both the standalone node and embedded node."""

import logging
import os
from importlib import import_module

_LOG = logging.getLogger(__name__)


def optional_adapters(node_id, data_dir, occupied=()):
    enabled = {aid.strip() for aid in os.environ.get("HYPERADE_ENABLE_ADAPTERS", "").split(",")}
    try:
        from hyperade_adapter_acp import ACP_PRESETS, AcpAdapter, load_custom_acp_presets
    except Exception:  # A broken ACP installation must not hide independent engines.
        _LOG.warning("ACP presets unavailable")
        presets = {}
    else:
        try:
            custom = load_custom_acp_presets(os.environ.get("HYPERADE_ACP_CUSTOM"))
        except Exception:
            _LOG.warning("Ignoring invalid HYPERADE_ACP_CUSTOM")
            custom = []
        presets = ACP_PRESETS | {p["id"]: p for p in custom}
    independent = {"pi-rpc": "PiRpcAdapter", "dsh": "DshAdapter"}
    for aid in (*presets, *independent):
        if aid in occupied:
            continue
        options = {"node_id": node_id, "data_dir": data_dir / "adapters" / aid}
        try:
            if aid in presets:
                preset = presets[aid]
                adapter = AcpAdapter(adapter_id=aid, display_name=preset["display_name"],
                                     cli_name=preset["command"], cli_args=preset["args"], **options)
            else:
                module = import_module("hyperade_adapter_" + aid.replace("-", "_"))
                adapter = getattr(module, independent[aid])(**options)
            if aid in enabled or adapter.health()["online"]:
                yield aid, adapter
            else:
                adapter.close()
        except ModuleNotFoundError as exc:
            if exc.name != "hyperade_adapter_" + aid.replace("-", "_"):
                _LOG.warning("Adapter discovery failed for %s", aid)
        except Exception:  # Optional CLIs must not prevent node startup.
            _LOG.warning("Adapter discovery failed for %s", aid)
