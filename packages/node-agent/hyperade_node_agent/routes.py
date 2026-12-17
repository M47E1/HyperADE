"""Shared business routes; callers own transport authentication and body framing."""

import re
from urllib.parse import unquote

from hyperade_adapter_base import AdapterError
from hyperade_artifact_sandbox import ArtifactMissing
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION, DropError
from hyperade_drop.protocol import validate_chunk_headers, validate_session_id
from hyperade_protocol import decode_json, encode_json, validate_adapter_id, validate_node_id, validate_turn_seq
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, validate_ext_id
from hyperade_protocol.extensions import extension_query, extension_subpath

PREFIX = "/node/v1/"
JSON_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
GIT_REMOTE_WRITES = {"push", "pr"}
_GIT_ACTIONS = {
    "stage": ("stage_paths", {"paths"}, set()),
    "unstage": ("unstage_paths", {"paths"}, set()),
    "discard": ("discard_paths", {"paths"}, {"thread_id"}),
    "discard/undo": ("undo_discard", {"seq"}, set()),
    "commit": ("commit_changes", {"message"}, set()),
    "merge": ("merge_worktree", set(), {"target_branch"}),
    "merge/abort": ("abort_merge", set(), set()),
    "push": ("push_branch", set(), {"remote", "set_upstream"}),
    "pr": ("create_pr", {"title", "body"}, {"base", "draft"}),
}


def number(value, digits=10):
    if not re.fullmatch(rf"[0-9]{{1,{digits}}}", value):
        raise ValueError("Invalid decimal field")
    return int(value)


def split_target(target):
    path, _, raw_query = target.partition("?")
    if not path.startswith(PREFIX):
        raise AdapterError(404, "not_found", "Unknown route")
    parts = [unquote(p, errors="strict") for p in path[len(PREFIX):].split("/")]
    if any(not p or re.search(r"[%\\\x00-\x1f\x7f]", p) for p in parts):
        raise ValueError("Invalid request target")
    thread_route = (len(parts) >= 4 and parts[0] == "agents" and parts[2] == "threads"
                    and (parts[4:] in ([], ["steer"], ["stop"], ["approve"], ["checkpoints"])
                         or len(parts) == 7 and parts[4] == "checkpoints" and parts[6] in ("diff", "restore")))
    for i, p in enumerate(parts):
        if ("/" in p and not (thread_route and i == 3)) or any(s in ("", ".", "..") for s in p.split("/")):
            raise ValueError("Invalid request target")
    if len(parts) > 1:
        if parts[0] == "agents":
            validate_adapter_id(parts[1])
        elif parts[0] == "ext":
            validate_ext_id(parts[1])
            extension_subpath("/".join(parts[2:]))
    return parts, extension_query(raw_query)


def json_body(body):
    value = decode_json(body) if body else {}
    if not isinstance(value, dict):
        raise AdapterError(400, "invalid_request", "Expected a JSON object")
    return value


def json_reply(status, value):
    return status, dict(JSON_HEADERS), encode_json(value)


def chunk_args(headers):
    return validate_chunk_headers(headers.get(HEADER_SESSION), headers.get(HEADER_OFFSET),
                                  headers.get("Content-Length"), headers.get("Content-Type"), None)


def worktree_backend():
    try:
        import hyperade_git_ops
    except ModuleNotFoundError as exc:
        if exc.name != "hyperade_git_ops":
            raise
        raise AdapterError(503, "git_ops_unavailable", "Worktree support is not installed") from None
    return hyperade_git_ops


def checkpoint_backend():
    backend = worktree_backend()
    if not hasattr(backend, "snapshot_tree"):
        raise AdapterError(503, "git_ops_unavailable", "Checkpoint support is not installed")
    return backend


def _checkpoints(app, method, aid, tid, tail, query, body):
    match method, tail:
        case "GET", []:
            operation, seq = "list", None
        case ("GET", [raw, "diff"]) | ("POST", [raw, "restore"]):
            seq = number(raw)
            if not seq:
                raise ValueError("Expected a positive checkpoint sequence")
            operation = tail[1]
        case _:
            raise AdapterError(404, "not_found", "Unknown checkpoint route")
    if query or body and (method != "POST" or json_body(body)):
        raise ValueError("Unexpected checkpoint query or body")
    backend = checkpoint_backend()
    try:
        return json_reply(200, app.checkpoints(backend, aid, tid, operation, seq))
    except backend.GitOpError as exc:
        return json_reply(exc.status, {"error": exc.code, "message": str(exc), **exc.details})
    except OSError:
        raise AdapterError(409, "git_failed", "Checkpoint operation could not access the workspace") from None


def _worktrees(app, method, aid, tail, query, body):
    git_ops = worktree_backend()
    try:
        if method == "POST" and not tail and not query:
            payload = json_body(body)
            if (payload.keys() - {"workspace_id", "task_id", "base_ref", "allow_env_include"}
                    or not isinstance(payload.get("workspace_id"), str) or not payload["workspace_id"]):
                raise ValueError("Invalid worktree request")
            if "task_id" in payload:
                git_ops.task_id(payload["task_id"])
            return json_reply(201, app.create_worktree(aid, payload))
        if method == "GET" and not tail and not body and query.keys() == {"workspace_id"}:
            return json_reply(200, app.list_worktrees(aid, query["workspace_id"]))
        if (method == "DELETE" and len(tail) == 1 and not body and "workspace_id" in query
                and query.keys() <= {"workspace_id", "force", "delete_branch"}):
            force, branch = query.get("force", "0"), query.get("delete_branch", "0")
            if force not in ("0", "1") or branch not in ("0", "1"):
                raise ValueError("Invalid worktree delete options")
            return json_reply(200, app.delete_worktree(aid, query["workspace_id"], git_ops.task_id(tail[0]),
                                                       force=force == "1", delete_branch=branch == "1"))
    except git_ops.GitOpError as exc:
        return json_reply(exc.status, {"error": exc.code, "message": str(exc), **exc.details})
    raise AdapterError(400, "invalid_request", "Invalid worktree request")


def _git_action(app, method, aid, action, query, body, trusted_remote):
    if action == "pr/status" and method == "GET":
        if query.keys() != {"workspace_id"} or body:
            raise ValueError("Expected workspace_id")
        name, payload = "pr_status", dict(query)
    elif action in _GIT_ACTIONS and method == "POST":
        if action in GIT_REMOTE_WRITES and not trusted_remote:
            raise AdapterError(403, "git_remote_local_only", "Requires an authenticated local desktop session")
        name, required, optional = _GIT_ACTIONS[action]
        payload = json_body(body)
        required = required | {"workspace_id"}
        if query or not required <= payload.keys() <= required | optional:
            raise ValueError("Invalid Git action fields")
    else:
        raise AdapterError(404, "not_found", "Unknown Git action")
    backend = worktree_backend()
    if not callable(function := getattr(backend, name, None)):
        raise AdapterError(503, "git_ops_unavailable", "Git write support is not installed")
    workspace = payload.pop("workspace_id")
    try:
        return json_reply(200, app.git_action(backend, aid, workspace, action, function, payload))
    except backend.GitOpError as exc:
        code = "git_ops_unavailable" if exc.code == "git_unavailable" else exc.code
        return json_reply(exc.status, {"error": code, "message": str(exc), **exc.details})
    except OSError:
        raise AdapterError(409, "git_failed", "Git operation could not access the workspace") from None


def _agent(app, method, parts, query, payload, cached_health, remote=False):
    match method, parts:
        case "GET", [aid, "threads"] if query.keys() <= {"cursor", "limit"}:
            limit = number(query.get("limit", "40"), 3)
            if not 1 <= limit <= 200:
                raise ValueError("Invalid thread limit")
            return app.list_threads(aid, cursor=query.get("cursor"), limit=limit)
        case "GET", [aid, "workspaces"] if not query:
            return app.list_workspaces(aid)
        case "GET", [aid, "git", "summary"] if query.keys() <= {"workspace_id"}:
            return app.git_summary(aid, query.get("workspace_id"))
        case "GET", [aid, "git", "diff"] if query.keys() <= {"workspace_id", "scope", "path", "include_untracked"}:
            return app.git_diff(aid, query.get("workspace_id"), query.get("path"),
                                query.get("scope", "all"), query.get("include_untracked", "0"))
        case "GET", [_, "git", "summary" | "diff"]:
            raise AdapterError(400, "invalid_request", "Unexpected Git query parameter")
        case "GET", [aid, "models"] if not query:
            return app.list_models(aid)
        case "GET", [aid, "health"] if not query:
            return app.adapter_metadata(aid) if cached_health else app.agent_health(aid)
        case "POST", [aid, "probe"] if not query and not payload:
            return app.probe_adapter(aid)
        case "GET", [aid, "threads", tid] if not query:
            return app.get_thread(aid, tid, remote=True) if remote else app.get_thread(aid, tid)
        case "POST", [aid, "turns"] if not query:
            return app.start_turn(aid, payload)
        case "POST", [aid, "threads", tid, ("steer" | "stop") as action] if not query:
            text = payload.get("text", "")
            if payload.keys() - {"text", "expected_turn_seq"} or not isinstance(text, str):
                raise ValueError("Expected optional text")
            expected = validate_turn_seq(payload["expected_turn_seq"]) if "expected_turn_seq" in payload else None
            return app.steer_or_stop(aid, tid, action, text, expected_turn_seq=expected)
        case "POST", [aid, "threads", tid, "approve"] if not query:
            decision = payload.get("decision")
            if (payload.keys() != {"request_id", "decision"} or not isinstance(payload["request_id"], str)
                    or not (isinstance(decision, dict) or decision in ("accept", "decline", "cancel"))):
                raise ValueError("Expected request_id and a valid approval decision")
            return app.answer_approval(aid, tid, payload["request_id"], decision)
    raise AdapterError(404, "not_found", "Unknown route")


def dispatch(app, method, parts, query, headers, body, *, cached_health=False, remote_peer=None, remote_session=None,
             trusted_git_remote=False):
    remote = remote_peer is not None

    def drop_reply(status, receipt):
        # Keep one session store. Only the identity on the wire depends on the route.
        if remote and "node_id" in receipt:
            receipt = dict(receipt, node_id=app.mesh_node_id)
        return json_reply(status, receipt)

    if method in ("GET", "POST") and len(parts) >= 3 and parts[0] == "ext":
        if body and len(body) > DEFAULT_MAX_JSON_BYTES:
            raise DropError(413, "Body exceeds size limit")
        extensions = app.extensions
        if extensions is not None:
            return extensions.dispatch(parts[1], method, "/".join(parts[2:]), query, headers, body)
        return json_reply(404, {"error": "not_found"})
    if method == "POST" and len(parts) == 3 and parts[0] == "agents" and parts[2] == "workspaces" and not query:
        return json_reply(201, app.create_workspace(parts[1], json_body(body)))
    if len(parts) >= 3 and parts[0] == "agents" and parts[2] == "worktrees":
        return _worktrees(app, method, parts[1], parts[3:], query, body)
    if len(parts) >= 5 and parts[0] == "agents" and parts[2] == "threads" and parts[4] == "checkpoints":
        return _checkpoints(app, method, parts[1], parts[3], parts[5:], query, body)
    if len(parts) >= 4 and parts[0] == "agents" and parts[2] == "git":
        action = "/".join(parts[3:])
        if action in _GIT_ACTIONS or action == "pr/status":
            return _git_action(app, method, parts[1], action, query, body, trusted_git_remote and not remote)
    if len(parts) >= 3 and parts[0] == "agents":
        value = _agent(app, method, parts[1:], query, json_body(body), cached_health, remote)
        return json_reply(200, {"ok": True} if value is None else value)
    if not query:
        match method, parts:
            case "GET", ["agents", "setup"]:
                return json_reply(200, app.setup_state())
            case "POST", ["agents", "rescan"]:
                if json_body(body):
                    raise ValueError("Unexpected rescan payload")
                return json_reply(200, {"diagnostics": app.rescan_adapters()})
            case "POST", ["agents", "path"]:
                payload = json_body(body)
                if payload.keys() != {"adapter_id", "path"}:
                    raise ValueError("Expected adapter_id and path")
                return json_reply(200, app.set_adapter_path(validate_adapter_id(payload["adapter_id"]), payload["path"]))
            case "POST", ["agents", "custom-acp"]:
                return json_reply(200, app.update_custom_acp(json_body(body)))
            case "GET", ["artifacts", kind, cap]:
                try:
                    data, out = app.read_artifact(kind, cap, remote=remote)
                except ArtifactMissing:
                    return json_reply(404, {"error": "not_found"})
                return 200, out, data
            case "GET", ["drop", "recent"]:
                return json_reply(200, app.drop_recent())
            case "GET", ["drop", "outbox"]:
                app._drop_store()
                return json_reply(200, app.outbox.list())
            case "POST", ["drop", "outbox", "share"]:
                app._drop_store()
                return json_reply(201, app.outbox.share(json_body(body)))
            case "DELETE", ["drop", "outbox", share_id]:
                app._drop_store()
                return json_reply(200, app.outbox.revoke(share_id))
            case "GET", ["drop", "download", share_id]:
                app._drop_store()
                return app.outbox.download(share_id, headers.get("Range"))
            case "POST", ["drop", ("handoff" | "read") as action]:
                payload = json_body(body)
                if payload.keys() != {"filename"}:
                    raise DropError(400, "Expected filename")
                if action == "read":
                    return app.drop_handoff(payload["filename"], read=True)
                return json_reply(201, app.drop_handoff(payload["filename"]))
            case "POST", ["drop", "init"]:
                return drop_reply(*app.drop_init(json_body(body)))
            case "POST", ["drop", "chunk"]:
                return drop_reply(*app.drop_chunk(*chunk_args(headers), body))
            case "POST", ["mesh", "revoke"]:
                payload = json_body(body)
                if payload.keys() != {"peer_id"}:
                    raise ValueError("Expected peer_id")
                peer = validate_node_id(payload["peer_id"])
                if remote_peer is not None and (peer != remote_peer or remote_session is None):
                    raise AdapterError(403, "forbidden", "Only the authenticated peer may revoke itself")
                return json_reply(200, app.revoke_peer(peer, session_id=remote_session))
            case "POST", ["drop", ("finish" | "cancel" | "status") as op]:
                return drop_reply(*getattr(app, "drop_" + op)(validate_session_id(json_body(body))))
            case "POST", ["media"]:
                if headers.get("Content-Type", "").lower() != "application/octet-stream":
                    raise DropError(415, "Expected application/octet-stream")
                raw_name = headers.get("X-HyperADE-Media-Name")
                if not isinstance(raw_name, str):
                    raise DropError(400, "Missing media filename")
                try:
                    decoded_name = unquote(raw_name, errors="strict")
                except UnicodeDecodeError as exc:
                    raise DropError(400, "Invalid media filename encoding") from exc
                return json_reply(201, app.save_media(decoded_name, body))
    raise AdapterError(404, "not_found", "Unknown route")
