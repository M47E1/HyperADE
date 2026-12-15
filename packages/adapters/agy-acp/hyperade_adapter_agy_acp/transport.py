"""Compatibility exports for the original Antigravity ACP transport."""

from hyperade_adapter_acp.transport import MAX_LINE, UNCERTAIN, AcpConnection, AcpClient as _Client, _rpc_error


def _agy_args(app_data_dir, skip_permissions):
    return ["acp", "--app-data-dir", str(app_data_dir), *(
        ["--dangerously-skip-permissions"] if skip_permissions is True else [])]


class AcpClient(_Client):
    def __init__(self, exe, app_data_dir, on_update, *, spawn=None, timeout=15,
                 skip_permissions=False, on_lost=None, on_permission=None):
        super().__init__([exe, *_agy_args(app_data_dir, skip_permissions)], on_update,
                         spawn=spawn, timeout=timeout, on_lost=on_lost,
                         on_permission=on_permission)
