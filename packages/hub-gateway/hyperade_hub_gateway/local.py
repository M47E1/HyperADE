"""Embed NodeApp without opening a second HTTP listener."""

from importlib import import_module
import os

from hyperade_adapter_base import AdapterError
from hyperade_drop.protocol import validate_chunk_headers
from hyperade_protocol import decode_json

from .remote import CursorReset, reply


def object_body(body):
    value = decode_json(body)
    if not isinstance(value, dict):
        raise AdapterError(400, "invalid_request", "Expected a JSON object")
    return value


def chunk_args(headers):
    return validate_chunk_headers(headers.get("X-HyperADE-Drop-Session"), headers.get("X-HyperADE-Drop-Offset"),
                                  headers.get("Content-Length"), headers.get("Content-Type"), None)


class EmbeddedNode:
    def __init__(self, app):
        self.app, self.node_id, self.name = app, app.node_id, app.name
        self.request, self.close = app.request, app.close

    @property
    def adapters(self):
        return self.app.health()["adapters"]

    @property
    def extensions(self):
        return self.app.health().get("extensions", {})

    def events(self, since):
        try:
            for event in self.app.stream_events(since_seq=since):
                if event is not None:
                    yield event.to_dict()
        except AdapterError as exc:
            if exc.code != "event_cursor_out_of_window":
                raise
            raise CursorReset() from exc


class UnavailableNode:
    node_id, name, adapters, drop_enabled = "local", "Local node", {}, False

    def request(self, *_):
        return reply({"error": "node_agent_unavailable"}, 503)

    def close(self):
        pass


def create_local_node(data, *, adapters=None, ext_dirs=None):
    try:
        package = import_module("hyperade_node_agent")
    except ModuleNotFoundError as exc:
        if exc.name != "hyperade_node_agent":
            raise
        return UnavailableNode()
    if adapters is None:
        from hyperade_node_agent.discovery import optional_adapters

        adapters = {}
        for aid, module, cls in (("codex", "codex", "CodexAdapter"),
                                 ("claude-code", "claude_code", "ClaudeCodeAdapter"),
                                 ("agy-acp", "agy_acp", "AgyAcpAdapter")):
            name = "hyperade_adapter_" + module
            try:
                factory = getattr(import_module(name), cls)
            except ModuleNotFoundError as exc:
                if exc.name != name:
                    raise
            else:
                options = {}
                if aid == "agy-acp":
                    options["skip_permissions"] = os.environ.get("HYPERADE_AGY_SKIP_PERMISSIONS") == "1"
                adapters[aid] = factory(node_id="local", **options)
        adapters.update(optional_adapters("local", data / "local-node", adapters))
    return EmbeddedNode(package.NodeApp(data_dir=data / "local-node", drop_dir=data / "drop",
                                        allowed_roots=(data / "artifacts",), adapters=adapters, ext_dirs=ext_dirs))
