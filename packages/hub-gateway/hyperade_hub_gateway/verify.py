"""Desktop-only verification with Hub-owned commands and Node-owned workspace roots."""

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import re

from hyperade_adapter_base import AdapterError
from hyperade_drop import is_plain_local
from hyperade_git_ops import GitOpError
from hyperade_git_ops.worktree import _task
from hyperade_loopback_auth.fs import read_private, write_private
from hyperade_protocol import decode_json, encode_json
from hyperade_ops_dx.verify_runner import (
    DEFAULT_TIMEOUT_S, MAX_REPAIR_ROUNDS, VerifyProfile, decide_next_step, format_repair_prompt,
    run_verify, validate_argv, validate_timeout,
)

STATE = "verify-state.json"
EMPTY = {"round_idx": 0, "circuit_broken": False}


@contextmanager
def _records(hub, name, *, protect=None):
    path = hub.data / name
    with hub._verify_lock:
        hub._instance_lock.verify_dir(hub.data)
        rows = {}
        if os.path.lexists(path):
            if not is_plain_local(path, file=True):
                raise PermissionError("Unsafe verify file")
            size = path.lstat().st_size
            rows = decode_json(read_private(path, max_bytes=size), max_bytes=size)
            if not isinstance(rows, dict):
                raise ValueError("Invalid verify file")
        # Entries are replaced, never mutated. Order records LRU touches too.
        before = list(rows.items())
        yield rows
        if name == STATE and len(rows) > 256:
            for old, state in list(rows.items()):
                if old == protect or (isinstance(state, dict) and state.get("circuit_broken")):
                    continue
                del rows[old]
                if len(rows) <= 256:
                    break
            else:
                raise AdapterError(409, "verify_state_full", "Too many circuit-broken verify threads")
        if before != list(rows.items()):
            hub._instance_lock.verify_dir(hub.data)
            write_private(path, encode_json(rows))


def verify_profile(hub, wid, update=None):
    with _records(hub, "verify-profiles.json") as profiles:
        if update is not None:
            if "argv" not in update:
                raise ValueError("Missing argv")
            argv = update["argv"]
            if argv is None or argv == []:
                profiles.pop(wid, None)
            else:
                profiles[wid] = dict(argv=list(validate_argv(argv)),
                                     timeout_s=validate_timeout(update.get("timeout_s", DEFAULT_TIMEOUT_S)))
        profile = profiles.get(wid)
        if profile is not None and (not isinstance(profile, dict) or profile.keys() != {"argv", "timeout_s"}):
            raise ValueError("Invalid verify profile")
        return profile


def identifier(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        raise ValueError("Invalid identifier")
    return value


def thread_key(adapter, wid, fields):
    if "thread_id" not in fields:
        return None
    if adapter is None:
        raise ValueError("Missing adapter_id")
    return json.dumps([adapter, wid, identifier(fields["thread_id"], 256)])


def breaker_state(hub, key, *, reset=False):
    with _records(hub, STATE) as rows:
        state = rows.pop(key, None)
        if reset or state is None:
            return EMPTY
        if (not isinstance(state, dict) or state.keys() != EMPTY.keys()
                or type(state["round_idx"]) is not int or state["round_idx"] < 0
                or type(state["circuit_broken"]) is not bool):
            raise ValueError("Invalid breaker state")
        rows[key] = state
        return state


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


def run(hub, app, adapter, wid, body):
    idx, limit = body.get("round_idx", 0), body.get("max_rounds", MAX_REPAIR_ROUNDS)
    reset, only = body.get("reset_rounds", False), body.get("reset_only", False)
    if (body.keys() - {"workspace_id", "worktree_path", "round_idx", "max_rounds", "thread_id", "reset_rounds", "reset_only"}
            or type(reset) is not bool or type(only) is not bool or (only and "thread_id" not in body)
            or type(idx) is not int or idx < 0 or type(limit) is not int or not 0 <= limit <= MAX_REPAIR_ROUNDS):
        raise ValueError("Invalid verify request")
    key = thread_key(adapter, wid, body)
    saved = breaker_state(hub, key, reset=reset or only) if key is not None else EMPTY
    if only:
        return dict(ok=True, **EMPTY)
    config = verify_profile(hub, wid)
    if config is None:
        raise AdapterError(404, "verify_profile_not_found", "No verification profile")
    cwd = _cwd(app, adapter, wid, body.get("worktree_path"))
    spec = VerifyProfile(id=wid, argv=validate_argv(config["argv"]), cwd=str(cwd),
                         timeout_s=validate_timeout(config["timeout_s"]))
    try:
        result = run_verify(spec, (cwd,))
    except OSError:
        raise AdapterError(400, "verify_exec_failed", "Cannot execute verification") from None
    # A concurrent failure may have advanced the breaker while the process ran.
    with (_records(hub, STATE, protect=key) if key is not None else nullcontext({})) as rows:
        for entry in (saved, rows.pop(key, EMPTY)):
            idx = max(idx, entry["round_idx"], limit if entry["circuit_broken"] else 0)
        step = decide_next_step(result.exit_code, result.timed_out, idx, limit)
        if key is not None and step != "verified_green":
            broken = step == "circuit_broken_needs_human"
            next_round = limit if broken else idx + 1
            rows[key] = dict(round_idx=next_round, circuit_broken=broken)
    prompt = format_repair_prompt(result, idx + 1, limit) if step == "retry_turn" else None
    return dict(exit_code=result.exit_code, timed_out=result.timed_out, duration_ms=result.duration_ms,
                output_tail=result.output_tail, next_step=step, repair_prompt=prompt, round_idx=idx, max_rounds=limit)
