"""In-process node contract and the zero-configuration adapter host."""

import base64
import secrets
from collections import OrderedDict
from dataclasses import replace
from functools import partial
from importlib import import_module
from threading import Lock
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

from hyperade_adapter_base import AdapterError, normalize_turn_request
from hyperade_artifact_sandbox import ArtifactMissing, ArtifactStore
from hyperade_drop import DropSessionStore, recent_files
from hyperade_drop.protocol import validate_chunk_headers, validate_session_id
from hyperade_protocol import decode_json

from .assets import THEME_LIMIT, image_matches
from .remote import PREFIX, reply


def object_body(body):
    value = decode_json(body)
    if not isinstance(value, dict):
        raise AdapterError(400, "invalid_request", "Expected a JSON object")
    return value


def dispatch(adapter, method, parts, query, body, attachments=None):
    match method, parts:
        case "GET", ["health"]:
            return dict(adapter.health(), capabilities=dict(adapter.capabilities))
        case "GET", ["workspaces"]:
            return adapter.list_workspaces()
        case "GET", ["threads"]:
            args = parse_qs(query)
            cursor = args.get("cursor", [None])[0]
            if cursor is not None and adapter.id == "claude-code":
                cursor = int(cursor)
            return adapter.list_threads(cursor=cursor, limit=min(100, int(args.get("limit", ["40"])[0])))
        case "GET", ["threads", thread]:
            return adapter.get_thread(thread)
        case "POST", ["turns"]:
            req = normalize_turn_request(object_body(body))
            if req.attachments and attachments:
                req = replace(req, attachments=attachments(adapter.id, req.attachments))
            return adapter.start_turn(req)
        case "POST", ["threads", thread, ("steer" | "stop") as action]:
            text = object_body(body or b"{}").get("text", "")
            if not isinstance(text, str):
                raise AdapterError(400, "invalid_request", "Invalid steering text")
            return adapter.steer_or_stop(thread, action, text)
        case "POST", ["threads", thread, "approve"]:
            req = object_body(body)
            if not isinstance(req.get("request_id"), str) or not isinstance(req.get("decision"), dict):
                raise AdapterError(400, "invalid_request", "Expected request_id and decision")
            return adapter.answer_approval(thread, req["request_id"], req["decision"])
    raise AdapterError(404, "not_found", "Unknown route")


def _default_adapters(node_id):
    # ACP's bundled transport opts out of permission prompts; don't auto-enable it in the hub.
    adapters = {}
    for aid, module, cls in (("codex", "codex", "CodexAdapter"),
                             ("claude-code", "claude_code", "ClaudeCodeAdapter")):
        package = "hyperade_adapter_" + module
        try:
            factory = getattr(import_module(package), cls)
        except ModuleNotFoundError as exc:
            if exc.name != package:
                raise
        else:
            adapters[aid] = factory(node_id=node_id)
    return adapters


class LocalNode:
    node_id = "local"
    name = "Local node"

    def __init__(self, data, *, adapters=None):
        self.adapters = adapters if adapters is not None else _default_adapters(self.node_id)
        directory = data / "drop"
        directory.mkdir(mode=0o700, exist_ok=True)
        self.drop = DropSessionStore(directory, node_id=self.node_id)
        self.artifacts = ArtifactStore((data / "artifacts",), node_id=self.node_id)
        self.media, self.media_lock = OrderedDict(), Lock()

    def _attachments(self, adapter_id, items):
        with self.media_lock:
            if adapter_id != "codex" or len(items) > 4 or any(
                item.keys() != {"media_id"} or not isinstance(item["media_id"], str)
                or item["media_id"] not in self.media for item in items
            ):
                raise ValueError("Expected up to four uploaded image IDs for this adapter")
            return tuple({"type": "image", "url": self.media[item["media_id"]]} for item in items)

    def request(self, method, target, headers, body):
        url = urlsplit(target)
        parts = [unquote(p) for p in url.path[len(PREFIX) + 1:].split("/")]
        match method, parts:
            case _, ["agents", adapter_id, *rest] if adapter_id in self.adapters:
                result = dispatch(self.adapters[adapter_id], method, rest, url.query, body, self._attachments)
                if method == "GET" and len(rest) == 2 and rest[0] == "threads":
                    result = self.artifacts.project_thread(result)
                return reply(result)
            case "GET", ["artifacts", kind, cap]:
                try:
                    data, out = self.artifacts.read(kind, cap)
                except ArtifactMissing:
                    return reply({"error": "artifact_missing"}, 404)
                return 200, out, data
            case "GET", ["drop", "recent"]:
                files, truncated = recent_files(self.drop.directory)
                return reply({"files": files, "truncated": truncated})
            case "POST", ["drop", "init"]:
                status, result = self.drop.init(object_body(body))
            case "POST", ["drop", "chunk"]:
                status, result = self.drop.chunk(*chunk_args(headers), body)
            case "POST", ["drop", ("finish" | "cancel") as action]:
                status, result = getattr(self.drop, action)(validate_session_id(object_body(body)))
            case "POST", ["media"]:
                mime = headers.get("Content-Type")
                if mime not in ("image/png", "image/jpeg", "image/webp") or not image_matches(mime, body):
                    return reply({"error": "unsupported_media"}, 415)
                if len(body) > THEME_LIMIT:
                    return reply({"error": "media_too_large"}, 413)
                key = secrets.token_hex(16)
                with self.media_lock:
                    self.media[key] = f"data:{mime};base64," + base64.b64encode(body).decode("ascii")
                    if len(self.media) > 8:
                        self.media.popitem(last=False)
                return reply({"media_id": key}, 201)
            case _:
                return reply({"error": "not_found"}, 404)
        return reply(result, status)

    def close(self):
        self.drop.reap(closing=True)
        for adapter in self.adapters.values():
            adapter.close()


class EmbeddedNode:
    """Adapt the Wave 3A synchronous API without starting another HTTP server."""

    def __init__(self, app):
        self.app, self.node_id, self.name = app, app.node_id, app.name

    @property
    def adapters(self):
        return self.app.health()["adapters"]

    def request(self, method, target, headers, body):
        url = urlsplit(target)
        parts = [unquote(p) for p in url.path[len(PREFIX) + 1:].split("/")]
        app = self.app
        match method, parts:
            case "GET", ["agents", aid, "health"]:
                metadata = self.adapters.get(aid)
                return reply(metadata) if metadata is not None else reply({"error": "not_found"}, 404)
            case _, ["agents", aid, *rest]:
                methods = ("list_workspaces", "list_threads", "get_thread", "start_turn",
                           "steer_or_stop", "answer_approval")
                adapter = SimpleNamespace(id=aid, **{key: partial(getattr(app, key), aid) for key in methods})
                value = dispatch(adapter, method, rest, url.query, body)
                return reply({"ok": True} if value is None else value)
            case "GET", ["artifacts", kind, cap]:
                try:
                    data, out = app.read_artifact(kind, cap)
                except ArtifactMissing:
                    return reply({"error": "artifact_missing"}, 404)
                return 200, out, data
            case "GET", ["drop", "recent"]:
                return reply(app.drop_recent())
            case "POST", ["drop", "init"]:
                status, value = app.drop_init(object_body(body))
            case "POST", ["drop", "chunk"]:
                status, value = app.drop_chunk(*chunk_args(headers), body)
            case "POST", ["drop", ("finish" | "cancel") as action]:
                status, value = getattr(app, "drop_" + action)(validate_session_id(object_body(body)))
            case "POST", ["media"]:
                if headers.get("Content-Type", "").lower() != "application/octet-stream":
                    return reply({"error": "unsupported_media"}, 415)
                return reply(app.save_media(headers.get("X-HyperADE-Media-Name"), body), 201)
            case _:
                return reply({"error": "not_found"}, 404)
        return reply(value, status)

    def events(self, since):
        return (event.to_dict() for event in self.app.stream_events(since_seq=since) if event is not None)

    def close(self):
        self.app.close()


def create_local_node(data):
    try:
        package = import_module("hyperade_node_agent")
    except ModuleNotFoundError as exc:
        if exc.name != "hyperade_node_agent":
            raise
        return LocalNode(data)
    factory = getattr(package, "NodeApp", None)
    if factory is None:
        return LocalNode(data)
    drop_dir = data / "drop"
    drop_dir.mkdir(mode=0o700, exist_ok=True)
    return EmbeddedNode(factory(data_dir=data / "local-node", drop_dir=drop_dir,
                                allowed_roots=(data / "artifacts",), adapters=_default_adapters("local")))


def chunk_args(headers):
    return validate_chunk_headers(headers.get("X-HyperADE-Drop-Session"), headers.get("X-HyperADE-Drop-Offset"),
                                  headers.get("Content-Length"), headers.get("Content-Type"), None)
