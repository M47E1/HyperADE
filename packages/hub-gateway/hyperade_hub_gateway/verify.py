"""Desktop-only verification with Hub-owned commands and Node-owned workspace roots."""

import os
from pathlib import Path
import re
from urllib.parse import parse_qs

from hyperade_adapter_base import AdapterError
from hyperade_drop import is_plain_local
from hyperade_git_ops import GitOpError
from hyperade_git_ops.worktree import _task
from hyperade_loopback_auth import HEADER_TOKEN, accepts
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_protocol import decode_json, encode_json, validate_adapter_id
from hyperade_ops_dx.verify_runner import (
    DEFAULT_TIMEOUT_S, MAX_REPAIR_ROUNDS, VerifyProfile, decide_next_step, format_repair_prompt,
    run_verify, validate_argv, validate_timeout,
)

from .auth_tiers import VERIFY_PROFILES_GET, VERIFY_PROFILES_PUT, VERIFY_RUN, require_loopback_owner
from .local import EmbeddedNode, object_body

PROFILE_ROUTES = {VERIFY_PROFILES_GET[:2], VERIFY_PROFILES_PUT[:2]}
RUN_ROUTE = re.compile(r"/api/nodes/([^/]+)/agents/([^/]+)" + VERIFY_RUN.path)
LIMIT = 16 << 10


def _profile(hub, wid, update=None):
    path = hub.data / "verify-profiles.json"
    with hub._verify_lock:
        hub._instance_lock.verify_dir(hub.data)
        profiles = {}
        if os.path.lexists(path):
            if not is_plain_local(path, file=True):
                raise PermissionError("Unsafe verify profiles")
            size = path.lstat().st_size
            profiles = decode_json(read_private(path, max_bytes=size), max_bytes=size)
            if not isinstance(profiles, dict):
                raise ValueError("Invalid verify profiles")
        if update is not None:
            argv = update.get("argv")
            if argv is None or argv == []:
                profiles.pop(wid, None)
            else:
                profiles[wid] = dict(argv=list(validate_argv(argv)),
                                     timeout_s=validate_timeout(update.get("timeout_s", DEFAULT_TIMEOUT_S)))
            hub._instance_lock.verify_dir(hub.data)
            write_private(path, encode_json(profiles))
        profile = profiles.get(wid)
        if profile is not None and (not isinstance(profile, dict) or profile.keys() != {"argv", "timeout_s"}):
            raise ValueError("Invalid verify profile")
        return profile


def _cwd(app, adapter, wid, requested):
    app._require_configured(adapter)
    _, root = app._git_workspace(adapter, wid)
    if requested is None:
        return root
    invalid = AdapterError(403, "invalid_verify_cwd", "Expected a verified workspace or managed worktree")
    if not isinstance(requested, str) or not requested.strip() or "\0" in requested:
        raise invalid
    path = Path(requested)
    if ".." in path.parts or not is_plain_local(path):
        raise invalid
    try:
        if os.path.samefile(path, root):
            return root
        for row in app.worktrees(adapter, wid, "list"):
            if row.get("is_hyperade") is not True or not isinstance(row.get("path"), str):
                continue
            task = _task(row.get("task_id"))
            tree = Path(row["path"])
            if row.get("branch") == "hyperade/" + task and is_plain_local(tree) and os.path.samefile(path, tree):
                return tree
    except (OSError, ValueError, GitOpError, AdapterError):
        raise invalid from None
    raise invalid


def _run(hub, app, adapter, wid, body):
    idx, limit = body.get("round_idx", 0), body.get("max_rounds", MAX_REPAIR_ROUNDS)
    if (body.keys() - {"workspace_id", "worktree_path", "round_idx", "max_rounds"}
            or type(idx) is not int or idx < 0 or type(limit) is not int or not 0 <= limit <= MAX_REPAIR_ROUNDS):
        raise ValueError("Invalid verify request")
    profile = _profile(hub, wid)
    if profile is None:
        raise AdapterError(404, "verify_profile_not_found", "No verification profile")
    cwd = _cwd(app, adapter, wid, body.get("worktree_path"))
    spec = VerifyProfile(id=wid, argv=validate_argv(profile["argv"]), cwd=str(cwd),
                         timeout_s=validate_timeout(profile["timeout_s"]))
    try:
        result = run_verify(spec, (cwd,))
    except OSError:
        raise AdapterError(400, "verify_exec_failed", "Cannot execute verification") from None
    step = decide_next_step(result.exit_code, result.timed_out, idx, limit)
    prompt = format_repair_prompt(result, idx + 1, limit) if step == "retry_turn" else None
    return dict(exit_code=result.exit_code, timed_out=result.timed_out, duration_ms=result.duration_ms,
                output_tail=result.output_tail, next_step=step, repair_prompt=prompt, round_idx=idx, max_rounds=limit)


def handle(handler, path, query, run, epoch):
    server = handler.server
    hub = server.gateway
    peer = handler._ingress(hub)
    node_id = run[1] if run else hub.local_id
    node = hub._node(node_id, False) if node_id == hub.local_id else None
    require_loopback_owner(peer is not None and not server.tunnel_mode and handler._direct_desktop(peer)
                           and isinstance(node, EmbeddedNode) and node is hub.local)
    if not handler._owner(peer, accepts(server.token, handler._one(HEADER_TOKEN))):
        raise AdapterError(401, "authentication_required", "Authentication required")
    if handler.command == "GET":
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1, errors="strict")
        if handler._length() or set(params) != {"workspace_id"}:
            raise ValueError("Expected workspace_id")
        wid, body = params["workspace_id"][0], None
    else:
        if handler.path != path:
            raise ValueError("Unexpected query")
        handler._require_json()
        body = object_body(handler._body(LIMIT))
        wid = body.get("workspace_id")
    if not isinstance(wid, str) or not wid.strip() or len(wid) > 512 or re.search(r"[\x00-\x1f\x7f-\x9f]", wid):
        raise ValueError("Invalid workspace_id")
    with hub.write_scope(expected_epoch=epoch, allow_demo=False):
        if run:
            return _run(hub, node.app, validate_adapter_id(run[2]), wid, body)
        if body is not None and body.keys() - {"workspace_id", "argv", "timeout_s"}:
            raise ValueError("Unexpected profile fields")
        return dict(workspace_id=wid, profile=_profile(hub, wid, body))
