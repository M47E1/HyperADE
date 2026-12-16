"""Read-only discovery; cached results stay available during refresh."""

import ipaddress
import os
import subprocess
import time
from copy import deepcopy
from threading import Lock, Thread

from hyperade_mesh_auth import TAILNET_CIDRS as TAILNET, is_allowed_ip
from hyperade_protocol import decode_json

COMMAND = ["tailscale", "status", "--json"]
_CACHE, _BUSY, _LOCK = {}, set(), Lock()
_EMPTY = {"tailscale_available": False, "self": None, "peers": []}


def _ip(record):
    addresses = [ipaddress.ip_address(value) for value in record.get("TailscaleIPs") or ()
                 if is_allowed_ip(value, TAILNET)]
    return str(min(addresses, key=lambda address: address.version)) if addresses else None


def _row(record):
    ip = _ip(record)
    if ip:
        return {"hostname": record.get("HostName") or record.get("DNSName", "").rstrip("."),
                    "tailscale_ip": ip, "online": record.get("Online") is True, "os": record.get("OS", "")}
    return None


def _status(runner, timeout):
    try:
        result = runner(COMMAND[:], capture_output=True, check=True, timeout=timeout)
        value = decode_json(result.stdout, max_bytes=8 << 20)
        local = _row(value.get("Self") or {})
        peers = [row for peer in (value.get("Peer") or {}).values() if (row := _row(peer))]
        return {"tailscale_available": True, "self": local, "peers": peers}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return _EMPTY


def _refresh(runner, timeout):
    try:
        result = _status(runner, timeout)
        with _LOCK:
            if runner not in _CACHE and len(_CACHE) >= 16:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[runner] = time.monotonic(), result
        return result
    finally:
        with _LOCK:
            _BUSY.discard(runner)


def _run_status(*args, **kwargs):
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(*args, **kwargs)


def discover_peers(paired_nodes, *, runner=None, timeout=3.0, cache_ttl=10.0):
    runner = runner or _run_status
    with _LOCK:
        stamp, result = _CACHE.get(runner, (float("-inf"), _EMPTY))
        refresh = runner not in _BUSY and time.monotonic() - stamp >= cache_ttl
        if refresh:
            _BUSY.add(runner)
    if refresh:
        if stamp == float("-inf"):
            result = _refresh(runner, timeout)
        else:
            Thread(target=_refresh, args=(runner, timeout), daemon=True).start()
    result = deepcopy(result)
    paired = {str(ipaddress.ip_address(node["tailscale_ip"])): node["id"] for node in paired_nodes}
    for peer in result["peers"]:
        node_id = paired.get(peer["tailscale_ip"])
        peer.update(paired=node_id is not None, node_id=node_id)
    return result
