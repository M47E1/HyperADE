"""Owner-only task downloads from a live embedded workspace, never from a URL path."""

import errno
from hashlib import sha256
import os
from pathlib import Path
import re

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.workspaces import _SENSITIVE
from hyperade_artifact_sandbox._fs import checked_read, normalize_path
from hyperade_artifact_sandbox.policy import download_headers, plain_segment, sensitive_segment
from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_state_store import made

from .local import EmbeddedNode, object_body
from .remote import reply

MADE_ROUTE = re.compile(r"/api/tasks/([^/]{1,128})/made(?:/(art-[0-9a-f]{32})/download)?")
_PRIVATE = _SENSITIVE | {"notify.json"}


def _safe(part):
    folded = part.casefold()
    return (plain_segment(part) and not sensitive_segment(part) and folded not in _PRIVATE
            and not folded.startswith((".env", "id_rsa", "id_ed25519")))


def _relative(raw):
    if not isinstance(raw, str):
        raise ValueError("Expected a relative path")
    if os.name == "nt":
        raw = raw.replace("\\", "/")
    parts = raw.split("/")
    if not all(map(_safe, parts)):
        raise ValueError("Invalid artifact path")
    return "/".join(parts)


def _paths(handler):
    raw = handler._body(16384)
    handler._require_json()
    body = object_body(raw)
    paths = body.get("paths")
    if body.keys() != {"paths"} or not isinstance(paths, list) or not 1 <= len(paths) <= made.MAX_ITEMS:
        raise ValueError("Expected a bounded artifact list")
    return dict.fromkeys(map(_relative, paths))


def _checked_path(path, *, directory=False):
    if not all(map(_safe, path.parts[1:])) or not is_plain_local(path, file=not directory):
        raise OSError("Unavailable artifact")
    # Expand Windows names by handle; never follow a different real path to read it.
    canonical = normalize_path(path, directory=directory)
    if not all(map(_safe, canonical.parts[1:])) or canonical.resolve(strict=True) != canonical:
        raise OSError("Unavailable artifact")
    return canonical


def _checked_root(root):
    try:
        return _checked_path(root, directory=True)
    except OSError:
        raise made.BindingChanged() from None


def _workspace(local, task):
    job, branch = task.get("worktree_task_id"), task.get("worktree_branch")
    if bool(job) != bool(branch):
        raise AdapterError(409, "invalid_worktree_binding", "Incomplete worktree binding")
    aid, wid = task["adapter_id"], task["workspace_id"]
    if task["node_id"] != local.node_id or not wid or aid not in local.adapters:
        raise made.BindingChanged()
    # Resolve only a registered workspace in this adapter's current catalog.
    roots = {row["path"] for row in local.app.list_workspaces(aid)
             if isinstance(row.get("path"), str) and row["path"]
             and (row.get("id") == wid or aid == "codex" and Path(row["path"]) == Path(wid))}
    if len(roots) != 1:
        raise made.BindingChanged()
    root = _checked_root(Path(roots.pop()))
    if not job:
        return root

    # Read Git's registration metadata only; list_worktrees also scans sibling files.
    try:
        from hyperade_git_ops import GitOpError, worktree
    except ModuleNotFoundError:
        raise AdapterError(503, "git_ops_unavailable", "Git operations are unavailable") from None
    try:
        git, rows, directory = worktree._repository(root, local.app.data_dir)
        dest = worktree._destination(directory, job)
        if (not any(Path(row["path"]) == dest and row["branch"] == branch and worktree._managed(row, directory)
                    for row in rows[1:]) or not worktree._plain(dest / ".git").is_file()
                or not worktree._verify_identity(git, git.at(dest), dest, branch)):
            raise made.BindingChanged()
        return _checked_root(dest)
    except (GitOpError, OSError):
        raise made.BindingChanged() from None


def _read(root, rel_path):
    path = _checked_path(root / _relative(rel_path))
    relative = path.relative_to(root).as_posix()
    stamp = checked_read(path, made.MAX_BYTES)
    data = checked_read(path, made.MAX_BYTES, expected=stamp)
    return relative, data, (len(data), sha256(data).hexdigest())


def _fingerprints(root, paths):
    files = {}
    for name in paths:
        path, _, fingerprint = _read(root, name)
        files[path] = fingerprint
    return files


def prepare_room_artifacts(local, seat, task_id, paths):
    """Check files outside DB/Hub locks. A reclaim without files needs just the binding."""
    if paths is not None and (not isinstance(paths, list) or not 1 <= len(paths) <= made.MAX_ITEMS):
        raise ValueError("Expected a bounded artifact list")
    paths = dict.fromkeys(map(_relative, paths or ()))
    try:
        root = _workspace(local, seat)
        files = {}
        if paths:
            with Directory(root) as directory:
                files = _fingerprints(root, paths)
                if _workspace(local, seat) != root:
                    raise made.BindingChanged()
                directory.same_location()
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise AdapterError(413, "artifact_too_large", "Artifact too large") from None
        raise AdapterError(400, "unsafe_artifact", "Unsafe artifact") from None
    return made.Binding(task_id, seat["node_id"], seat["adapter_id"], str(root), scope="room_task"), files


def _item(items, artifact_id):
    for item in items:
        if item["artifact_id"] == artifact_id:
            return item
    raise AdapterError(404, "not_found", "Unknown task artifact")


def _load_local_task(hub, task_id):
    if hub.demo_mode or hub.store is None:
        raise AdapterError(403, "forbidden", "Artifacts are disabled in demo mode")
    with hub.lock, hub.store.transaction() as db:
        task = made.task(db, task_id)
        hidden = hub.room_runner.blind_workspaces(db)
        if task and (hub.room_runner.blind_threads(db)(task) or hidden and hidden(task)):
            raise AdapterError(403, "blind_phase_isolated", "Blind turn artifacts are isolated")
    if task is None:
        raise AdapterError(404, "not_found", "Unknown task")
    local = hub.local
    if (not isinstance(local, EmbeddedNode) or task["node_id"] != hub.local_id
            or task["node_generation"] or local.node_id != hub.local_id):
        raise AdapterError(403, "local_task_only", "Expected a local task")
    # A different catalog ID may still name a participant's checkout. Resolve outside both locks.
    root = None
    if hidden:
        try:
            root = _workspace(local, task)
        except (made.BindingChanged, OSError):
            raise AdapterError(403, "workspace_unavailable", "Workspace unavailable") from None
        if hidden(task, root):
            raise AdapterError(403, "blind_phase_isolated", "Blind turn artifacts are isolated")
    return task, local, root


def _serve(hub, task_id, artifact_id, paths):
    task, local, root = _load_local_task(hub, task_id)
    root = root or _workspace(local, task)
    binding = made.Binding(task_id, task["node_id"], task["adapter_id"], str(root))
    with hub.lock, hub.store.transaction() as db:
        if made.task(db, task_id) != task or hub.room_runner.blind_task(db, task, root):
            raise made.BindingChanged()
        items = made.list_items(db, binding)
    if not paths and not artifact_id:
        return reply({"items": items})

    # No database or Hub lock during catalog lookups, handle walks or hashing.
    with Directory(root) as directory:
        if artifact_id:
            item = _item(items, artifact_id)
            path, data, fingerprint = _read(root, item["rel_path"])
            if path != item["rel_path"] or fingerprint != (item["size_bytes"], item["sha256"]):
                raise AdapterError(409, "artifact_changed", "Artifact changed")
        else:
            files = _fingerprints(root, paths)
        if local is not hub.local or str(_workspace(local, task)) != binding.workspace_root_real:
            raise made.BindingChanged()
        directory.same_location()

    with hub.lock, hub.store.transaction() as db:
        if paths:
            items = made.register(db, binding, files)
        elif _item(made.list_items(db, binding), artifact_id) != item:
            raise AdapterError(409, "artifact_changed", "Artifact changed")
        if made.task(db, task_id) != task or hub.room_runner.blind_task(db, task, root):
            raise made.BindingChanged()  # Roll back the whole batch if the task moved.
    if artifact_id:
        return 200, download_headers(Path(path).name), data
    return reply({"items": items})


def handle_made(handler, hub, match, *, epoch):
    task_id, artifact_id = match.groups()
    if handler.command != "GET" and (handler.command != "POST" or artifact_id):
        if handler.command == "POST":
            handler._drain_reject()
        raise AdapterError(405, "method_not_allowed", "Invalid artifact method")
    if handler.command == "POST":
        # Check task existence, revocation, and local ownership before reading the body
        # so oversized requests on remote/revoked/demo tasks get 403/404 instead of 413.
        try:
            with hub.write_scope(expected_epoch=epoch):
                _load_local_task(hub, task_id)
        except AdapterError:
            handler._drain_reject()
            raise
        paths = _paths(handler)
    else:
        paths = None
    with hub.write_scope(expected_epoch=epoch):
        try:
            return _serve(hub, task_id, artifact_id, paths)
        except made.ArtifactLimitReached:
            raise AdapterError(409, "artifact_limit_reached", "Task artifact limit reached") from None
        except made.BindingChanged:
            raise AdapterError(403, "workspace_unavailable", "Workspace unavailable") from None
        except OSError as exc:
            if artifact_id:
                raise AdapterError(409, "artifact_changed", "Artifact unavailable") from None
            if exc.errno == errno.EFBIG:
                raise AdapterError(413, "artifact_too_large", "Artifact too large") from None
            raise AdapterError(400, "unsafe_artifact", "Unsafe artifact") from None
