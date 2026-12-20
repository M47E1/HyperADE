"""Shared business routes; callers own transport authentication and body framing."""

import re
from urllib.parse import unquote

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.protocol import ROOM_ADAPTERS, reject_room_fields
from hyperade_artifact_sandbox import ArtifactMissing
from hyperade_drop import HEADER_OFFSET, HEADER_SESSION, DropError
from hyperade_drop.protocol import validate_chunk_headers, validate_session_id
from hyperade_ops_dx.task_handoff import (
    HANDOFF_ORIGIN_HEADER, HandoffError, MAX_HANDOFF_REQUEST_BYTES,
    apply_handoff, decode_handoff_request, prepare_handoff,
)
from hyperade_protocol import decode_json, encode_json, validate_adapter_id, validate_node_id, validate_turn_seq
from hyperade_protocol import DEFAULT_MAX_JSON_BYTES, validate_ext_id
from hyperade_protocol.extensions import extension_query, extension_subpath

PREFIX = "/node/v1/"
JSON_HEADERS = {"Content-Type": "application/json", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def public_route(method, parts, query):
    if query:
        return False
    if method == "POST":
        return parts in (["pair"], ["handshake"], ["handshake", "v2"])
    return method == "GET" and parts == ["health"]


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


def _git_reply(status, operation, *args, **kwargs):
    try:
        from hyperade_git_ops import GitOpError
    except ModuleNotFoundError:
        raise AdapterError(503, "git_ops_unavailable", "Git operations are unavailable") from None
    try:
        return json_reply(status, operation(*args, **kwargs))
    except GitOpError as exc:
        return json_reply(exc.status, {"error": exc.code, **exc.details})
    except OSError:
        return json_reply(500, {"error": "git_failed"})


# Only these fields cross the wire. The caller cannot supply a root,
# a path validator, Git flags, or an arbitrary operation name.
_GIT_ACTIONS = {
    "stage": ({"paths"}, set()),
    "unstage": ({"paths"}, set()),
    "discard": ({"paths"}, set()),
    "discard/undo": (set(), {"checkpoint_id"}),
    "commit": ({"message"}, set()),
    "merge": ({"target_branch"}, {"source_branch"}),
    "merge/abort": ({"source_branch"}, set()),
    "push": ({"expected_branch"}, {"remote", "set_upstream"}),
    "pr": ({"title", "body", "expected_branch"}, {"base", "draft"}),
}


def _git_action(app, method, aid, action, query, body, borrowed):
    if borrowed:
        raise AdapterError(403, "git_actions_local_only", "Git actions require the desktop owner")
    if action == "pr/status" and method == "GET":
        if body or query.keys() - {"workspace_id"}:
            raise ValueError("Unexpected PR status parameters")
        return _git_reply(200, app.git_action, aid, query.get("workspace_id"), action)
    if method != "POST" or action not in _GIT_ACTIONS:
        raise AdapterError(404, "not_found", "Unknown Git action")
    args = json_body(body)
    required, optional = _GIT_ACTIONS[action]
    workspace_id = args.pop("workspace_id", None)
    if (query or not isinstance(workspace_id, str) or not workspace_id or not required <= args.keys()
            or args.keys() - required - optional or None in args.values()):
        raise ValueError("Invalid Git action parameters")
    return _git_reply(200, app.git_action, aid, workspace_id, action, **args)


def _worktrees(app, method, aid, tail, query, body, remote):
    if method == "GET" and not tail and not body and query.keys() == {"workspace_id"}:
        action, args = "list", query
    elif method == "POST" and not tail and not query:
        action, args = "create", json_body(body)
        if (args.keys() - {"workspace_id", "task_id", "base_ref", "allow_env_include"}
                or "task_id" in args and not isinstance(args["task_id"], str)):
            raise ValueError("Invalid worktree options")
    elif method == "POST" and tail == ["prune"] and not query:
        action, args = "prune", json_body(body)
        if args.keys() - {"workspace_id", "target_ref"} or not isinstance(args.get("target_ref", "HEAD"), str):
            raise AdapterError(400, "invalid_request", "Invalid worktree prune options")
    elif method == "DELETE" and len(tail) == 1 and not body:
        if (query.keys() - {"workspace_id", "force", "delete_branch"}
                or any(query.get(k, "0") not in ("0", "1") for k in ("force", "delete_branch"))):
            raise ValueError("Invalid worktree deletion options")
        if remote and query.get("force") == "1":
            raise AdapterError(403, "worktree_force_local_only", "Force removal requires the local owner")
        action, args = "delete", dict(workspace_id=query.get("workspace_id"), task_id=tail[0],
                                      force=query.get("force") == "1", delete_branch=query.get("delete_branch") == "1")
    else:
        raise AdapterError(400, "invalid_request", "Invalid worktree request")
    if not isinstance(args.get("workspace_id"), str) or not args["workspace_id"]:
        raise AdapterError(400, "invalid_request", "Expected workspace_id")
    return _git_reply(201 if action == "create" else 200, app.worktrees, aid, action=action, **args)


def _checkpoints(app, method, aid, tid, tail, query, body):
    if query or (body if method == "GET" else json_body(body)):
        raise ValueError("Unexpected checkpoint parameters")
    if not tail and method == "GET":
        return _git_reply(200, app.checkpoints, aid, tid, "list")
    if len(tail) == 2 and (method, tail[1]) in (("GET", "diff"), ("POST", "restore")):
        if not re.fullmatch(r"[1-9][0-9]{0,9}", tail[0]):
            raise ValueError("Invalid checkpoint sequence")
        return _git_reply(200, app.checkpoints, aid, tid, tail[1], int(tail[0]))
    raise AdapterError(404, "not_found", "Unknown checkpoint route")


def _agent(app, method, parts, query, payload, cached_health, remote=False, room_mcp=None, allow_full_access=False):
    match method, parts:
        case "GET", [aid, "threads"] if query.keys() <= {"cursor", "limit"}:
            limit = number(query.get("limit", "40"), 3)
            if not 1 <= limit <= 200:
                raise ValueError("Invalid thread limit")
            return app.list_threads(aid, cursor=query.get("cursor"), limit=limit)
        case "GET", [aid, "workspaces"] if not query:
            return app.list_workspaces(aid)
        case "GET", [aid, "files"]:
            if query.keys() - {"workspace_id", "q", "limit"}:
                raise ValueError("Unexpected file query parameter")
            return app.workspace_files(aid, query.get("workspace_id"), query.get("q", ""),
                                       number(query.get("limit", "40"), 3))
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
            reject_room_fields(payload)
            options = {"room_mcp": room_mcp} if room_mcp is not None else {}
            if allow_full_access is True and not remote:
                options["allow_full_access"] = True
            return app.start_turn(aid, payload, **options)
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
             allow_drop_share=False, borrowed=False, room_mcp=None, allow_full_access=False):
    # Even an embedded app can also serve a paired peer. No transport route
    # (including the generic in-process proxy) grants terminal access.
    if parts[:1] == ["terminals"]:
        raise AdapterError(403, "forbidden", "Terminals require the local desktop")
    remote = remote_peer is not None
    if room_mcp is not None and (remote or remote_session is not None or borrowed or method != "POST" or query
                                 or len(parts) != 3 or parts[0] != "agents" or parts[1] not in ROOM_ADAPTERS
                                 or parts[2] != "turns"):
        raise AdapterError(403, "forbidden", "Room launch requires a local turn")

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
    if len(parts) >= 3 and parts[0] == "agents":
        reject_room_fields(headers, query)
        if parts[2] == "git" and parts[3:] not in (["summary"], ["diff"]):
            return _git_action(app, method, parts[1], "/".join(parts[3:]), query, body, borrowed)
        if parts[2] == "worktrees":
            return _worktrees(app, method, parts[1], parts[3:], query, body, remote)
        if len(parts) >= 5 and parts[2] == "threads" and parts[4] == "checkpoints":
            return _checkpoints(app, method, parts[1], parts[3], parts[5:], query, body)
        value = _agent(app, method, parts[1:], query, json_body(body), cached_health, remote, room_mcp,
                       allow_full_access and remote_session is None and not borrowed)
        return json_reply(200, {"ok": True} if value is None else value)
    if not query:
        match method, parts:
            case "POST", ["handoff", ("prepare" | "apply") as action]:
                try:
                    args = decode_handoff_request(action, body or b"")
                    caller_id = remote_peer if remote_peer is not None else "local"
                    flag = lambda name: any(k.lower() == name.lower() and v == "1" for k, v in headers.items())
                    if action == "prepare":
                        result = _git_reply(200, prepare_handoff, app, args,
                                            include_workspace=flag(HANDOFF_ORIGIN_HEADER), caller_id=caller_id)
                    else:
                        result = _git_reply(200, apply_handoff, app, args, caller_id=caller_id)
                    if len(result[2]) > MAX_HANDOFF_REQUEST_BYTES:
                        return json_reply(413, {"error": "payload_too_large"})
                    return result
                except (HandoffError, AdapterError) as exc:
                    return json_reply(exc.status, {"error": exc.code})
                except ValueError:
                    return json_reply(400, {"error": "invalid_request"})
            case "GET", ["agents", "setup"]:
                return json_reply(200, app.setup_state(remote=remote))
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
                return json_reply(200, app.update_custom_acp(json_body(body), remote=remote))
            case "GET", ["artifacts", kind, cap]:
                try:
                    data, out = app.read_artifact(kind, cap, remote=remote)
                except ArtifactMissing:
                    return json_reply(404, {"error": "not_found"})
                return 200, out, data
            case "GET", ["drop", "recent"]:
                return json_reply(200, app.drop_recent())
            case "GET", ["drop", "outbox"]:
                return json_reply(200, {"items": app.outbox.items()})
            case "POST", ["drop", "outbox", "share"]:
                return json_reply(201, app.outbox.share(json_body(body), allow_drop=allow_drop_share and not remote))
            case "DELETE", ["drop", "outbox", sid]:
                return json_reply(200, app.outbox.revoke(sid))
            case "GET", ["drop", "download", sid]:
                return app.outbox.download(sid, headers.get("Range"))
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
