"""Verified local Hub HTTP client and MCP tool definitions."""

from contextlib import ExitStack, suppress
import hashlib
import http.client
import math
import os
from pathlib import Path
import re
import secrets
import select
import stat
from threading import Event, Lock
import time
from unicodedata import category
from urllib.parse import urlencode

from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop import CHUNK_SIZE, HEADER_OFFSET, HEADER_SESSION, MAX_CHUNK, MAX_FILE
from hyperade_drop.fs import Directory
from hyperade_drop.protocol import BUFFER_SIZE
from hyperade_loopback_auth import DEFAULT_HOST, DEFAULT_PORT, HEADER_TOKEN, checked, current, verify_peer
from hyperade_protocol import (
    DEFAULT_MAX_JSON_BYTES,
    decode_json,
    encode_json,
    validate_adapter_id,
    validate_handoff,
    validate_node_id,
)

from . import room_tools

MAX_HANDOFF_BYTES = 17 << 20
MAX_PATCH_BYTES = 16 << 20
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "::1", "localhost"))
_ROOM_EPOCH_PATHS = frozenset(room_tools.ROOM_MCP + op for op in ("peers", "send", "wait", "read", "work"))
_TASK_STATES = frozenset(("IDLE", "RUNNING", "WAITING_APPROVAL", "DONE", "ABORTED"))
_RISK_LEVELS = frozenset(("low", "medium", "high", "critical"))
_APPROVAL_LIMITS = {"title": 200, "summary": 4000, "command": 2000}
_ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}")
_CONTENT_LENGTH = re.compile(r"[0-9]{1,10}")
_SESSION_ID = re.compile(r"[a-fA-F0-9]{32}")
_APPROVAL_ID = re.compile(r"ext-[0-9a-f]{24}")
_DROP_INIT_TIMEOUT = 10.0
_DROP_RENEW_INTERVAL = 60.0
_MAX_DROP_CHUNKS = 200_000
_ADAPTER_FIELDS = ("id", "display_name", "online", "status", "version", "capabilities")
_CAPABILITY_KEYS = ("steer", "approvals", "media", "models", "workspaces")
_NODE_FIELDS = ("id", "name", "online", "rtt_ms", "transport")
_DROP_INIT_KEYS = frozenset(("session_id", "node_id", "name", "size", "chunk_size"))
_DROP_STATUS_KEYS = frozenset(("ok", "session_id", "node_id", "name", "size", "received", "chunk_size", "busy"))
_DROP_CHUNK_KEYS = frozenset(("ok", "session_id", "received", "size"))
_DROP_FINISH_KEYS = frozenset(("ok", "node_id", "name", "size", "saved_at"))


class ToolError(Exception):
    """Safe, structured tool failure suitable for returning to an MCP client."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": self.code, "status": self.status, "message": self.message}


class _Cancelled(Exception):
    pass


def validate_loopback_host(host: str) -> str:
    if not isinstance(host, str) or not host or any(ch.isspace() or ch == "%" or ord(ch) < 32 for ch in host):
        raise ValueError("Host must be 127.0.0.1, ::1, or localhost")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        if ":" not in host:
            raise ValueError("Only IPv6 literals may use brackets")
    lower = host.lower()
    if lower not in _LOOPBACK_HOSTS:
        raise ValueError("Non-loopback host is not allowed; use 127.0.0.1, ::1, or localhost")
    return lower


def _authority(host: str, port: int) -> str:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Port must be in 1..65535")
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _pinned(conn: http.client.HTTPConnection, sock, fd: int) -> None:
    if sock is None or fd < 0 or conn.sock is not sock or sock.fileno() != fd:
        raise ConnectionError("Hub connection changed or closed")


def _read_json_response(response: http.client.HTTPResponse, max_bytes: int):
    if response.chunked or response.headers.get_all("Transfer-Encoding") is not None:
        raise ConnectionError("Unexpected chunked response from Hub")
    lengths = response.headers.get_all("Content-Length", [])
    expected = None
    if lengths:
        if len(lengths) != 1 or not _CONTENT_LENGTH.fullmatch(lengths[0]):
            raise ConnectionError("Invalid Content-Length from Hub")
        expected = int(lengths[0])
        if expected > max_bytes:
            raise ToolError(502, "response_too_large", "Hub response exceeded size limit")
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ToolError(502, "response_too_large", "Hub response exceeded size limit")
    if expected is not None and len(raw) != expected:
        raise ConnectionError("Incomplete response from Hub")
    if not raw:
        return None
    try:
        return decode_json(raw, max_bytes=max_bytes)
    except ValueError as exc:
        raise ToolError(502, "invalid_hub_response", "Hub returned invalid JSON") from exc


def _wait_readable(sock, timeout: float, cancel_event: Event) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if cancel_event.is_set():
            raise _Cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Hub wait timed out")
        ready, _, errored = select.select([sock], [], [sock], min(0.05, remaining))
        if cancel_event.is_set():
            raise _Cancelled()
        if ready or errored:
            return


def _hub_error(status: int, data) -> ToolError:
    raw_code = data.get("error") if isinstance(data, dict) else None
    code = raw_code if isinstance(raw_code, str) and _ERROR_CODE.fullmatch(raw_code) else "hub_error"
    return ToolError(status, code, f"Hub rejected request: {code}")


def _check_epochs(seat_epoch: int | None, room_epoch: int | None) -> None:
    for flag, epoch in (("--seat-epoch", seat_epoch), ("--room-epoch", room_epoch)):
        if epoch is not None and (type(epoch) is not int or epoch < 1):
            raise ValueError(f"{flag} must be a positive integer")


class HubClient:
    """Loopback HTTP/1.1 client that proves the Hub peer before sending the token."""

    def __init__(self, *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 token: str | None = None, token_file: str | os.PathLike | None = None,
                 timeout: float = 15.0):
        self.host = validate_loopback_host(host)
        self.port = port
        self.authority = _authority(self.host, port)
        self._token = checked(token) if token is not None else None
        self._token_file = token_file
        self.timeout = timeout

    def load_token(self) -> str:
        return self._token if self._token is not None else current(self._token_file)

    def _connect(self, timeout: float | None = None) -> tuple[http.client.HTTPConnection, str]:
        try:
            token = self.load_token()
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise ToolError(503, "hub_auth_unavailable", "Local Hub token is unavailable or invalid") from exc
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout if timeout is None else timeout)
        try:
            verify_peer(conn, token, host=self.authority)
        except TimeoutError as exc:
            raise ToolError(504, "hub_timeout", "Local Hub verification timed out") from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise ToolError(503, "hub_unavailable", "Could not verify local Hub listener") from exc
        return conn, token

    def request_json(self, method: str, path: str, *, body=None, max_bytes: int = DEFAULT_MAX_JSON_BYTES,
                     timeout: float | None = None, cancel_event: Event | None = None, room_token: str | None = None,
                     seat_epoch: int | None = None, room_epoch: int | None = None):
        room_request = (isinstance(room_token, str) and method == "POST" and path.startswith(room_tools.ROOM_MCP)
                        and re.fullmatch(r"[!-~]{1,128}", room_token) is not None)
        if seat_epoch is not None or room_epoch is not None:
            if not room_request or path not in _ROOM_EPOCH_PATHS:
                raise ValueError("Epochs require a Room MCP request with a Room token")
            room_tools.validate_room_token(room_token)
            _check_epochs(seat_epoch, room_epoch)
        if cancel_event is not None and cancel_event.is_set():
            raise _Cancelled()
        payload = encode_json(body) if body is not None else None
        effective = self.timeout if timeout is None else timeout
        conn, token = self._connect(effective)
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise _Cancelled()
            sock = conn.sock
            fd = sock.fileno() if sock is not None else -1
            headers = {"Host": self.authority, HEADER_TOKEN: token, "Connection": "close"}
            if room_token is not None:
                if not room_request:
                    raise ToolError(400, "invalid_request", "Invalid Room request")
                headers["X-HyperADE-Room-Token"] = room_token
                if seat_epoch is not None:
                    headers["X-HyperADE-Seat-Epoch"] = str(seat_epoch)
                if room_epoch is not None:
                    headers["X-HyperADE-Room-Epoch"] = str(room_epoch)
            if payload is not None:
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = str(len(payload))
            _pinned(conn, sock, fd)
            conn.request(method, path, body=payload, headers=headers)
            _pinned(conn, sock, fd)
            if cancel_event is not None:
                _wait_readable(sock, effective, cancel_event)
            with conn.getresponse() as response:
                status = response.status
                try:
                    return status, _read_json_response(response, max_bytes)
                except ToolError as exc:
                    if status == 409:
                        raise ToolError(409, exc.code, exc.message) from exc
                    raise
                except TimeoutError as exc:
                    if status == 409:
                        raise ToolError(409, "incomplete_hub_response", "Local Hub returned 409 conflict before response body timed out") from exc
                    raise
                except (OSError, http.client.HTTPException) as exc:
                    if status == 409:
                        raise ToolError(409, "incomplete_hub_response", "Local Hub returned 409 conflict before response body completed") from exc
                    raise
        except (_Cancelled, ToolError):
            raise
        except TimeoutError as exc:
            raise ToolError(504, "hub_timeout", "Local Hub request timed out") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ToolError(503, "hub_unavailable", "Local Hub request failed") from exc
        finally:
            conn.close()

    def send_chunk(self, path: str, headers: dict[str, str], fd: int, offset: int, length: int,
                   expected_sha256: str, *, timeout: float = 90.0, cancel_event: Event | None = None):
        if cancel_event is not None and cancel_event.is_set():
            raise _Cancelled()
        if length <= 0 or length > CHUNK_SIZE:
            raise ToolError(400, "invalid_request", "Invalid Drop chunk size")
        buf = bytearray()
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            while len(buf) < length:
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled()
                block = os.read(fd, min(BUFFER_SIZE, length - len(buf)))
                if not block:
                    raise ToolError(409, "file_changed", "Source file changed during upload")
                buf.extend(block)
        except OSError as exc:
            raise ToolError(503, "hub_unavailable", "Drop chunk upload failed") from exc
        if len(buf) != length or hashlib.sha256(buf).hexdigest() != expected_sha256:
            raise ToolError(409, "file_changed", "Source file changed during upload")
        if cancel_event is not None and cancel_event.is_set():
            raise _Cancelled()
        conn, token = self._connect(timeout)
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise _Cancelled()
            sock = conn.sock
            sock_fd = sock.fileno() if sock is not None else -1
            _pinned(conn, sock, sock_fd)
            conn.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", self.authority)
            conn.putheader(HEADER_TOKEN, token)
            conn.putheader("Connection", "close")
            conn.putheader("Content-Length", str(length))
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            _pinned(conn, sock, sock_fd)
            with memoryview(buf) as view:
                sent = 0
                while sent < length:
                    if cancel_event is not None and cancel_event.is_set():
                        raise _Cancelled()
                    stop = min(sent + BUFFER_SIZE, length)
                    conn.send(view[sent:stop])
                    sent = stop
            if cancel_event is not None:
                _wait_readable(sock, timeout, cancel_event)
            with conn.getresponse() as response:
                return response.status, _read_json_response(response, 64 << 10)
        except (_Cancelled, ToolError):
            raise
        except TimeoutError as exc:
            raise ToolError(504, "hub_timeout", "Drop chunk upload timed out") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ToolError(503, "hub_unavailable", "Drop chunk upload failed") from exc
        finally:
            conn.close()


def _check_keys(args, required, optional=()):
    if not isinstance(args, dict):
        raise ToolError(400, "invalid_arguments", "Expected a JSON object for tool arguments")
    req, opt = set(required), set(optional)
    if not req <= args.keys() or args.keys() - req - opt:
        raise ToolError(400, "invalid_arguments", "Missing or unexpected tool arguments")


def _nonempty_str(value, name: str, *, max_len: int | None = 4096) -> str:
    if not isinstance(value, str) or not value.strip() or (max_len is not None and len(value) > max_len):
        raise ToolError(400, "invalid_arguments", f"Invalid {name}")
    return value


def _str_list(value, name: str, *, max_items: int = 64, max_len: int = 4096) -> list[str]:
    if not isinstance(value, list) or len(value) > max_items:
        raise ToolError(400, "invalid_arguments", f"Invalid {name}")
    for item in value:
        if not isinstance(item, str) or len(item) > max_len:
            raise ToolError(400, "invalid_arguments", f"Invalid item in {name}")
    return value


def _bool_arg(value, name: str) -> bool:
    if type(value) is not bool:
        raise ToolError(400, "invalid_arguments", f"Expected boolean for {name}")
    return value


def _node_id(value, name: str = "node_id") -> str:
    try:
        return validate_node_id(value)
    except ValueError as exc:
        raise ToolError(400, "invalid_arguments", f"Invalid {name}") from exc


def _adapter_id(value, name: str = "adapter_id") -> str:
    try:
        return validate_adapter_id(value)
    except ValueError as exc:
        raise ToolError(400, "invalid_arguments", f"Invalid {name}") from exc


def _approval_text(value, name: str, *, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise ToolError(400, "invalid_arguments", f"Expected string for {name}")
    allowed = ("\n", "\t") if multiline else ()
    if any(ch == "\x00" or (category(ch) in ("Cc", "Cs") and ch not in allowed) for ch in value):
        raise ToolError(400, "invalid_arguments", f"Invalid control character in {name}")
    text = value.strip()
    if not 1 <= len(text) <= _APPROVAL_LIMITS[name]:
        raise ToolError(400, "invalid_arguments", f"Invalid length for {name}")
    return text


def _sanitize_adapter(entry):
    if isinstance(entry, str):
        return entry
    clean = {}
    for key in _ADAPTER_FIELDS:
        if key not in entry:
            continue
        if key == "capabilities":
            caps = entry["capabilities"]
            clean["capabilities"] = (
                {k: caps[k] for k in _CAPABILITY_KEYS if type(caps.get(k)) is bool}
                if isinstance(caps, dict) else {}
            )
        else:
            clean[key] = entry[key]
    return clean


def _sanitize_node(entry: dict) -> dict:
    adapters = entry.get("adapters")
    clean = {key: entry.get(key) for key in _NODE_FIELDS}
    clean["adapters"] = [_sanitize_adapter(item) for item in adapters if isinstance(item, (str, dict))] if isinstance(adapters, list) else []
    return clean


def _check_safe_segment(segment: str) -> None:
    if (segment.startswith(".") or not plain_segment(segment)
            or sensitive_segment(segment) or segment.casefold() == "notify.json"):
        raise ToolError(403, "unsafe_path", "Refusing sensitive or unsafe file path")


def _open_drop_file(raw):
    if not isinstance(raw, str) or not 0 < len(raw) <= 4096 or "\x00" in raw:
        raise ToolError(400, "invalid_path", "Invalid local file path")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw) or raw.startswith(("\\\\", "//")) or raw.endswith(("/", "\\")):
        raise ToolError(400, "invalid_path", "Unsupported local file path")
    supplied = Path(raw)
    if ".." in supplied.parts:
        raise ToolError(400, "invalid_path", "Parent traversal is not allowed")
    path = supplied.absolute()
    if ".." in path.parts or not path.name or path.name.startswith("."):
        raise ToolError(403, "unsafe_path", "Refusing hidden or unsafe file path")
    for segment in path.parts[1:]:
        _check_safe_segment(segment)
    stack = ExitStack()
    try:
        try:
            parent = stack.enter_context(Directory(path.parent))
        except FileNotFoundError as exc:
            raise ToolError(404, "not_found", "Local file is unavailable") from exc
        except OSError as exc:
            raise ToolError(403, "unsafe_path", "Path must be a plain local regular file") from exc
        name = path.name
        for segment in (*parent.path.parts[1:], name):
            _check_safe_segment(segment)
        try:
            stream = stack.enter_context(parent.open_read(name))
        except FileNotFoundError as exc:
            raise ToolError(404, "not_found", "Local file is unavailable") from exc
        except OSError as exc:
            raise ToolError(403, "unsafe_path", "Path must be a plain local regular file") from exc
        return stack, name, stream
    except BaseException:
        stack.close()
        raise


def _stat_sig(fd: int) -> tuple[int, int, int, int]:
    info = os.fstat(fd)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


_TOOL_SCHEMAS = (
    {
        "name": "hyperade_list_nodes",
        "description": "List known HyperADE nodes with sanitized status and adapter metadata.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "hyperade_list_tasks",
        "description": "Read-only projection of HyperADE tasks, optionally filtered by node, adapter, or state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "adapter_id": {"type": "string"},
                "state": {"type": "string", "enum": sorted(_TASK_STATES)},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "hyperade_create_handoff",
        "description": "Prepare a redacted task handoff JSON envelope with optional unified diff patch.",
        "inputSchema": {
            "type": "object",
            "required": ["node_id", "adapter_id", "thread_id", "done_items", "next_step"],
            "properties": {
                "node_id": {"type": "string"},
                "adapter_id": {"type": "string"},
                "thread_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "done_items": {"type": "array", "items": {"type": "string"}},
                "next_step": {"type": "string"},
                "open_questions": {"type": "array", "items": {"type": "string"}},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "include_patch": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "hyperade_apply_handoff",
        "description": "Validate and apply a task handoff (and optional patch) onto a target node and adapter.",
        "inputSchema": {
            "type": "object",
            "required": ["target_node_id", "target_adapter_id", "target_workspace_id", "handoff"],
            "properties": {
                "target_node_id": {"type": "string"},
                "target_adapter_id": {"type": "string"},
                "target_workspace_id": {"type": "string"},
                "handoff": {"type": "object"},
                "patch": {"type": "string"},
                "use_worktree": {"type": "boolean"},
                "allow_base_mismatch": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "hyperade_request_approval",
        "description": "Request explicit human approval through the Hub and block until approved or denied. Never auto-approves on timeout.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "summary", "risk_level"],
            "properties": {
                "title": {"type": "string", "maxLength": 200},
                "summary": {"type": "string", "maxLength": 4000},
                "risk_level": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                "command": {"type": "string", "maxLength": 2000},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "hyperade_drop_send",
        "description": "Stream a plain, non-sensitive local file to a target node via Drop v2.",
        "inputSchema": {
            "type": "object",
            "required": ["target_node_id", "local_path"],
            "properties": {
                "target_node_id": {"type": "string"},
                "local_path": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
)

_SPAWN_SCHEMA = {
    "name": "hyperade_spawn_worker",
    "description": "Create an optional isolated worktree and start a new agent turn (requires --allow-spawn).",
    "inputSchema": {
        "type": "object",
        "required": ["node_id", "adapter_id", "workspace_id", "prompt"],
        "properties": {
            "node_id": {"type": "string"},
            "adapter_id": {"type": "string"},
            "workspace_id": {"type": "string"},
            "prompt": {"type": "string"},
            "use_worktree": {"type": "boolean", "default": True},
            "model": {"type": "string"},
            "effort": {"type": "string"},
        },
        "additionalProperties": False,
    },
}


class ToolRegistry:
    """Dispatch baseline tools and optional seat-bound Room tools via a verified HubClient."""

    def __init__(self, hub: HubClient, *, allow_spawn: bool = False, approval_timeout: float | None = None,
                 room_token: str | None = None, room_only: bool = False, seat_epoch: int | None = None,
                 room_epoch: int | None = None):
        if room_only:
            room_tools.validate_room_token(room_token)
            if allow_spawn:
                raise ValueError("--room-only cannot be used with --allow-spawn")
            _check_epochs(seat_epoch, room_epoch)
        elif seat_epoch is not None or room_epoch is not None:
            raise ValueError("--seat-epoch and --room-epoch require --room-only")
        self.hub = hub
        self._room_token = room_token
        self._room_only = room_only
        self._room_epochs = {"seat_epoch": seat_epoch, "room_epoch": room_epoch} if room_only else {}
        self.allow_spawn = bool(allow_spawn)
        self.approval_timeout = approval_timeout
        self._lock = Lock()
        self._active_approvals: set[str] = set()

    def list_tools(self) -> list[dict]:
        if self._room_only:
            return list(room_tools.TOOLS.values())
        tools = list(_TOOL_SCHEMAS)
        if self.allow_spawn:
            tools.append(_SPAWN_SCHEMA)
        if self._room_token:
            tools.extend(room_tools.TOOLS.values())
        return tools

    def _expect_ok(self, status: int, data) -> dict:
        if not 200 <= status < 300:
            raise _hub_error(status, data)
        if not isinstance(data, dict):
            raise ToolError(502, "invalid_hub_response", "Hub returned an unexpected payload")
        return data

    def _cancel_on_hub(self, approval_id: str) -> None:
        with suppress(ToolError, _Cancelled, OSError, http.client.HTTPException):
            self.hub.request_json("POST", f"/api/approvals/external/{approval_id}/cancel", timeout=3.0)

    def cancel_active(self) -> None:
        with self._lock:
            pending = tuple(self._active_approvals)
        for aid in pending:
            self._cancel_on_hub(aid)

    def call(self, name: str, arguments: dict, *, cancel_event: Event | None = None) -> dict:
        if self._room_only and name not in room_tools.TOOLS:
            raise ToolError(403, "forbidden", "Tool is disabled in --room-only mode")
        if self._room_token and name in room_tools.TOOLS:
            schema = room_tools.TOOLS[name]["inputSchema"]
            _check_keys(arguments, schema["required"], schema["properties"])
            path = room_tools.ROOM_MCP + name.removeprefix("hyperade_room_")
            try:
                status, data = self.hub.request_json(
                    "POST", path, body=arguments, room_token=self._room_token, cancel_event=cancel_event,
                    **self._room_epochs, **room_tools.request_options(name, arguments))
            except ValueError as exc:
                raise ToolError(400, "invalid_arguments", "Invalid Room arguments; check types and required epochs") from exc
            except _Cancelled:
                raise ToolError(499, "cancelled", "Room request cancelled") from None
            if status == 501 and isinstance(data, dict) and data.get("error") == "use_drop_v2_or_handoff":
                raise ToolError(status, data["error"], "Use Drop v2 or handoff for remote artifacts")
            return self._expect_ok(status, data)
        if name == "hyperade_spawn_worker":
            if not self.allow_spawn:
                raise ToolError(403, "forbidden", "hyperade_spawn_worker is disabled; pass --allow-spawn to enable")
            return self._spawn_worker(arguments, cancel_event=cancel_event)
        if name == "hyperade_request_approval":
            return self._request_approval(arguments, cancel_event=cancel_event)
        if name == "hyperade_drop_send":
            return self._drop_send(arguments, cancel_event=cancel_event)
        handlers = {
            "hyperade_list_nodes": self._list_nodes,
            "hyperade_list_tasks": self._list_tasks,
            "hyperade_create_handoff": self._create_handoff,
            "hyperade_apply_handoff": self._apply_handoff,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ToolError(404, "unknown_tool", "Unknown tool name")
        return handler(arguments)

    def _list_nodes(self, args: dict) -> dict:
        _check_keys(args, ())
        data = self._expect_ok(*self.hub.request_json("GET", "/api/mesh/state"))
        rows = data.get("nodes")
        if not isinstance(rows, list):
            raise ToolError(502, "invalid_hub_response", "Hub returned invalid node list")
        return {"nodes": [_sanitize_node(row) for row in rows if isinstance(row, dict)]}

    def _list_tasks(self, args: dict) -> dict:
        _check_keys(args, (), ("node_id", "adapter_id", "state"))
        params = {}
        if args.get("node_id") is not None:
            params["node_id"] = _node_id(args["node_id"])
        if args.get("adapter_id") is not None:
            params["adapter_id"] = _adapter_id(args["adapter_id"])
        if args.get("state") is not None:
            state = args["state"]
            if not isinstance(state, str) or state not in _TASK_STATES:
                raise ToolError(400, "invalid_arguments", "Invalid task state")
            params["state"] = state
        path = "/api/tasks" + ("?" + urlencode(params) if params else "")
        data = self._expect_ok(*self.hub.request_json("GET", path))
        rows = data.get("tasks")
        if not isinstance(rows, list):
            raise ToolError(502, "invalid_hub_response", "Hub returned invalid task list")
        return {"tasks": rows}

    def _create_handoff(self, args: dict) -> dict:
        _check_keys(args, ("node_id", "adapter_id", "thread_id", "done_items", "next_step"),
                    ("workspace_id", "open_questions", "constraints", "include_patch"))
        payload = {
            "node_id": _node_id(args["node_id"]),
            "adapter_id": _adapter_id(args["adapter_id"]),
            "thread_id": _nonempty_str(args["thread_id"], "thread_id", max_len=DEFAULT_MAX_JSON_BYTES),
            "done_items": _str_list(args["done_items"], "done_items"),
            "next_step": _nonempty_str(args["next_step"], "next_step", max_len=8192),
        }
        if "workspace_id" in args:
            payload["workspace_id"] = _nonempty_str(args["workspace_id"], "workspace_id", max_len=DEFAULT_MAX_JSON_BYTES)
        for key in ("open_questions", "constraints"):
            if key in args:
                payload[key] = _str_list(args[key], key)
        if "include_patch" in args:
            payload["include_patch"] = _bool_arg(args["include_patch"], "include_patch")
        data = self._expect_ok(*self.hub.request_json(
            "POST", "/api/handoff/prepare", body=payload, max_bytes=MAX_HANDOFF_BYTES, timeout=60.0))
        try:
            handoff = validate_handoff(data.get("handoff"))
        except ValueError as exc:
            raise ToolError(502, "invalid_hub_response", "Hub returned invalid handoff payload") from exc
        patch = data.get("patch")
        if patch is None:
            if handoff["patch_sha256"] is not None or handoff["patch_bytes"] != 0:
                raise ToolError(502, "invalid_hub_response", "Hub handoff digest does not match missing patch")
        else:
            if not isinstance(patch, str):
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid handoff patch")
            try:
                raw_patch = patch.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid handoff patch") from exc
            if (len(raw_patch) > MAX_PATCH_BYTES
                    or handoff["patch_bytes"] != len(raw_patch)
                    or handoff["patch_sha256"] != hashlib.sha256(raw_patch).hexdigest()):
                raise ToolError(502, "invalid_hub_response", "Hub handoff patch failed integrity check")
        result = {"handoff": handoff, "patch_sha256": handoff["patch_sha256"]}
        if patch is not None:
            result["patch"] = patch
        if "warnings" in data:
            warnings = data["warnings"]
            if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid handoff warnings")
            result["warnings"] = warnings
        return result

    def _apply_handoff(self, args: dict) -> dict:
        _check_keys(args, ("target_node_id", "target_adapter_id", "target_workspace_id", "handoff"),
                    ("patch", "use_worktree", "allow_base_mismatch"))
        try:
            handoff = validate_handoff(args["handoff"])
        except ValueError as exc:
            raise ToolError(400, "invalid_handoff", "Handoff payload failed schema validation") from exc
        payload = {
            "target_node_id": _node_id(args["target_node_id"], "target_node_id"),
            "adapter_id": _adapter_id(args["target_adapter_id"], "target_adapter_id"),
            "workspace_id": _nonempty_str(args["target_workspace_id"], "target_workspace_id",
                                          max_len=DEFAULT_MAX_JSON_BYTES),
            "handoff": handoff,
        }
        if "patch" in args:
            patch = args["patch"]
            if not isinstance(patch, str) or len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
                raise ToolError(400, "invalid_arguments", "Patch must be UTF-8 text within 16 MiB")
            payload["patch"] = patch
        for key in ("use_worktree", "allow_base_mismatch"):
            if key in args:
                payload[key] = _bool_arg(args[key], key)
        return self._expect_ok(*self.hub.request_json("POST", "/api/handoff/apply", body=payload, timeout=60.0))

    def _request_approval(self, args: dict, *, cancel_event: Event | None = None) -> dict:
        _check_keys(args, ("title", "summary", "risk_level"), ("command",))
        risk = args["risk_level"]
        if not isinstance(risk, str) or risk not in _RISK_LEVELS:
            raise ToolError(400, "invalid_arguments", "risk_level must be low, medium, high, or critical")
        payload = {
            "title": _approval_text(args["title"], "title"),
            "summary": _approval_text(args["summary"], "summary", multiline=True),
            "risk_level": risk,
        }
        if args.get("command") is not None:
            payload["command"] = _approval_text(args["command"], "command", multiline=True)
        if cancel_event is not None and cancel_event.is_set():
            return {"approved": False, "status": "cancelled", "reason": "client_disconnected"}
        client_id = "ext-" + secrets.token_hex(12)
        payload["client_id"] = client_id
        aid: str | None = None
        deadline = None if self.approval_timeout is None else time.monotonic() + self.approval_timeout
        with self._lock:
            self._active_approvals.add(client_id)
        try:
            create_timeout = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"approved": False, "status": "cancelled", "approval_id": client_id, "reason": "timeout"}
                create_timeout = min(15.0, remaining)
            try:
                status, created = self.hub.request_json(
                    "POST", "/api/approvals/external", body=payload,
                    timeout=create_timeout, cancel_event=cancel_event,
                )
                if status != 201:
                    if 200 <= status < 300:
                        raise ToolError(502, "invalid_hub_response", f"Hub returned unexpected status {status} creating approval")
                    raise _hub_error(status, created)
                if not isinstance(created, dict):
                    raise ToolError(502, "invalid_hub_response", "Hub returned an unexpected payload")
                raw_aid = created.get("id")
                if not isinstance(raw_aid, str) or not _APPROVAL_ID.fullmatch(raw_aid) or raw_aid == client_id:
                    raise ToolError(502, "invalid_hub_response", "Hub returned invalid approval ID")
            except _Cancelled:
                self._cancel_on_hub(client_id)
                return {"approved": False, "status": "cancelled", "approval_id": client_id, "reason": "client_disconnected"}
            except ToolError as exc:
                if exc.status >= 500:
                    self._cancel_on_hub(client_id)
                if exc.status == 504 and exc.code == "hub_timeout" and deadline is not None and time.monotonic() >= deadline:
                    return {"approved": False, "status": "cancelled", "approval_id": client_id, "reason": "timeout"}
                raise
            aid = raw_aid
            with self._lock:
                self._active_approvals.discard(client_id)
                self._active_approvals.add(aid)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "client_disconnected"}
                wait_timeout = 30.0
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._cancel_on_hub(aid)
                        return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "timeout"}
                    wait_timeout = min(wait_timeout, remaining)
                try:
                    status, data = self.hub.request_json(
                        "GET", f"/api/approvals/external/{aid}?wait=1",
                        timeout=wait_timeout, cancel_event=cancel_event,
                    )
                except _Cancelled:
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "client_disconnected"}
                except ToolError as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        self._cancel_on_hub(aid)
                        return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "client_disconnected"}
                    if exc.code == "hub_timeout" and deadline is not None and time.monotonic() >= deadline:
                        self._cancel_on_hub(aid)
                        return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "timeout"}
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": exc.code}
                if cancel_event is not None and cancel_event.is_set():
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "client_disconnected"}
                if deadline is not None and time.monotonic() >= deadline:
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "timeout"}
                if not 200 <= status < 300 or not isinstance(data, dict) or data.get("id") != aid:
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid, "reason": "hub_error"}
                state = data.get("status")
                if state == "approved":
                    return {"approved": True, "status": "approved", "approval_id": aid}
                if state == "denied":
                    return {"approved": False, "status": "denied", "approval_id": aid}
                if state == "cancelled":
                    return {"approved": False, "status": "cancelled", "approval_id": aid}
                if state != "pending":
                    self._cancel_on_hub(aid)
                    return {"approved": False, "status": "cancelled", "approval_id": aid}
        finally:
            with self._lock:
                self._active_approvals.discard(client_id)
                if aid is not None:
                    self._active_approvals.discard(aid)

    def _drop_send(self, args: dict, *, cancel_event: Event | None = None) -> dict:
        _check_keys(args, ("target_node_id", "local_path"))
        node_id = _node_id(args["target_node_id"], "target_node_id")
        if cancel_event is not None and cancel_event.is_set():
            raise ToolError(499, "cancelled", "Drop upload was cancelled")
        stack, name, stream = _open_drop_file(args["local_path"])
        session_id = None
        finished = False
        base = f"/api/nodes/{node_id}/drop"
        try:
            fd = stream.fileno()
            finfo = os.fstat(fd)
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                raise ToolError(403, "unsafe_path", "Path must be a single-link regular file")
            size = finfo.st_size
            if size <= 0:
                raise ToolError(400, "invalid_request", "File must not be empty")
            if size > MAX_FILE:
                raise ToolError(413, "payload_too_large", "File exceeds Drop size limit")
            initial_sig = (finfo.st_dev, finfo.st_ino, size, finfo.st_mtime_ns)
            if cancel_event is not None and cancel_event.is_set():
                raise _Cancelled()
            last_renew = time.monotonic()
            init = self._expect_ok(*self.hub.request_json(
                "POST", f"{base}/init", body={"name": name, "size": size},
                timeout=_DROP_INIT_TIMEOUT, cancel_event=None))
            sid = init.get("session_id")
            if isinstance(sid, str) and _SESSION_ID.fullmatch(sid):
                session_id = sid.lower()
            else:
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid Drop session ID")
            if cancel_event is not None and cancel_event.is_set():
                raise _Cancelled()
            if (init.keys() != _DROP_INIT_KEYS
                    or init["node_id"] != node_id
                    or not isinstance(init["name"], str) or not init["name"]
                    or type(init["size"]) is not int or init["size"] != size):
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid Drop init receipt")
            declared_chunk = init["chunk_size"]
            if type(declared_chunk) is not int or not 1 <= declared_chunk <= MAX_CHUNK:
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid Drop chunk size")
            chunk_size = min(CHUNK_SIZE, declared_chunk)
            if (size + chunk_size - 1) // chunk_size > _MAX_DROP_CHUNKS:
                raise ToolError(502, "invalid_hub_response", "Hub negotiated excessively small Drop chunk size")

            def renew_if_due() -> None:
                nonlocal last_renew
                now = time.monotonic()
                if now - last_renew < _DROP_RENEW_INTERVAL:
                    return
                st_resp = self._expect_ok(*self.hub.request_json(
                    "POST", f"{base}/status", body={"session_id": session_id},
                    timeout=10.0, cancel_event=cancel_event))
                prefix = st_resp.get("prefix_sha256")
                if (st_resp.keys() - {"prefix_sha256"} != _DROP_STATUS_KEYS
                        or ("prefix_sha256" in st_resp and (
                            not isinstance(prefix, str) or not re.fullmatch(r"[0-9a-f]{64}", prefix)))
                        or st_resp["ok"] is not True
                        or not isinstance(st_resp["session_id"], str)
                        or st_resp["session_id"].lower() != session_id
                        or st_resp["node_id"] != node_id
                        or not isinstance(st_resp["name"], str) or not st_resp["name"]
                        or type(st_resp["size"]) is not int or st_resp["size"] != size
                        or type(st_resp["received"]) is not int or st_resp["received"] != 0
                        or type(st_resp["chunk_size"]) is not int or not 1 <= st_resp["chunk_size"] <= MAX_CHUNK
                        or st_resp["busy"] is not False):
                    raise ToolError(502, "invalid_hub_response", "Hub returned invalid Drop status receipt")
                last_renew = now

            os.lseek(fd, 0, os.SEEK_SET)
            file_digest = hashlib.sha256()
            chunk_hashes: list[bytes] = []
            hashed = 0
            while hashed < size:
                want = min(chunk_size, size - hashed)
                chunk_digest = hashlib.sha256()
                left = want
                while left > 0:
                    if cancel_event is not None and cancel_event.is_set():
                        raise _Cancelled()
                    renew_if_due()
                    block = os.read(fd, min(BUFFER_SIZE, left))
                    if not block:
                        raise ToolError(409, "file_changed", "Source file changed during upload")
                    chunk_digest.update(block)
                    file_digest.update(block)
                    left -= len(block)
                chunk_hashes.append(chunk_digest.digest())
                hashed += want
            if os.read(fd, 1) or _stat_sig(fd) != initial_sig:
                raise ToolError(409, "file_changed", "Source file changed during upload")
            renew_if_due()
            file_sha256 = file_digest.hexdigest()
            for index, chunk_raw in enumerate(chunk_hashes):
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled()
                chunk_sha = chunk_raw.hex()
                offset = index * chunk_size
                chunk_len = min(chunk_size, size - offset)
                headers = {
                    "Content-Type": "application/octet-stream",
                    HEADER_SESSION: session_id,
                    HEADER_OFFSET: str(offset),
                    "X-HyperADE-Content-SHA256": chunk_sha,
                }
                chunk_resp = self._expect_ok(*self.hub.send_chunk(
                    f"{base}/chunk", headers, fd, offset, chunk_len, chunk_sha, cancel_event=cancel_event))
                if (chunk_resp.keys() != _DROP_CHUNK_KEYS
                        or chunk_resp["ok"] is not True
                        or not isinstance(chunk_resp["session_id"], str)
                        or chunk_resp["session_id"].lower() != session_id
                        or type(chunk_resp["received"]) is not int
                        or chunk_resp["received"] != offset + chunk_len
                        or type(chunk_resp["size"]) is not int
                        or chunk_resp["size"] != size):
                    raise ToolError(502, "invalid_hub_response", "Hub returned invalid Drop chunk receipt")
            if _stat_sig(fd) != initial_sig:
                raise ToolError(409, "file_changed", "Source file changed during upload")
            receipt = self._expect_ok(*self.hub.request_json(
                "POST", f"{base}/finish", body={"session_id": session_id}, cancel_event=cancel_event))
            saved_at = receipt.get("saved_at")
            if (receipt.keys() != _DROP_FINISH_KEYS
                    or receipt["ok"] is not True
                    or receipt["node_id"] != node_id
                    or not isinstance(receipt["name"], str) or not receipt["name"]
                    or type(receipt["size"]) is not int or receipt["size"] != size
                    or type(saved_at) not in (int, float)
                    or not math.isfinite(saved_at) or saved_at <= 0):
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid Drop finish receipt")
            finished = True
            return {
                "ok": True,
                "node_id": node_id,
                "name": receipt["name"],
                "size": size,
                "sha256": file_sha256,
                "saved_at": saved_at,
            }
        except _Cancelled as exc:
            raise ToolError(499, "cancelled", "Drop upload was cancelled") from exc
        finally:
            stack.close()
            if session_id is not None and not finished:
                with suppress(ToolError, _Cancelled, OSError, http.client.HTTPException):
                    self.hub.request_json("POST", f"{base}/cancel", body={"session_id": session_id}, timeout=5.0)

    def _spawn_worker(self, args: dict, *, cancel_event: Event | None = None) -> dict:
        _check_keys(args, ("node_id", "adapter_id", "workspace_id", "prompt"),
                    ("use_worktree", "model", "effort"))
        node_id = _node_id(args["node_id"])
        adapter_id = _adapter_id(args["adapter_id"])
        workspace_id = _nonempty_str(args["workspace_id"], "workspace_id", max_len=512)
        prompt = _nonempty_str(args["prompt"], "prompt", max_len=DEFAULT_MAX_JSON_BYTES)
        use_worktree = _bool_arg(args["use_worktree"], "use_worktree") if "use_worktree" in args else True
        options = {}
        for key in ("model", "effort"):
            if key in args:
                options[key] = _nonempty_str(args[key], key, max_len=256)
        if cancel_event is not None and cancel_event.is_set():
            raise ToolError(499, "cancelled", "Request was cancelled")
        target_workspace = workspace_id
        task_id = None
        worktree_branch = None
        if use_worktree:
            task_id = "mcp-" + secrets.token_hex(6)
            try:
                wt = self._expect_ok(*self.hub.request_json(
                    "POST", f"/api/nodes/{node_id}/agents/{adapter_id}/worktrees",
                    body={"workspace_id": workspace_id, "task_id": task_id},
                    timeout=60.0, cancel_event=cancel_event,
                ))
            except _Cancelled as exc:
                raise ToolError(499, "cancelled", "Request was cancelled") from exc
            wt_workspace = wt.get("workspace_id")
            if not isinstance(wt_workspace, str) or not wt_workspace:
                raise ToolError(502, "invalid_hub_response", "Hub returned invalid worktree receipt")
            target_workspace = wt_workspace
            worktree_branch = wt.get("branch")
        if cancel_event is not None and cancel_event.is_set():
            if task_id is not None:
                raise ToolError(499, "cancelled", f"Request was cancelled; worktree {task_id} was left intact")
            raise ToolError(499, "cancelled", "Request was cancelled")
        turn_body = {"workspace_id": target_workspace, "prompt": prompt, **options}
        try:
            receipt = self._expect_ok(*self.hub.request_json(
                "POST", f"/api/nodes/{node_id}/agents/{adapter_id}/turns",
                body=turn_body, timeout=60.0, cancel_event=cancel_event,
            ))
        except _Cancelled as exc:
            if task_id is not None:
                raise ToolError(499, "cancelled", f"Request was cancelled; worktree {task_id} was left intact") from exc
            raise ToolError(499, "cancelled", "Request was cancelled") from exc
        except ToolError as exc:
            if task_id is not None:
                raise ToolError(exc.status, exc.code, f"Turn start failed; worktree {task_id} was left intact") from exc
            raise
        result = {
            "node_id": node_id,
            "adapter_id": adapter_id,
            "workspace_id": target_workspace,
            "thread_id": receipt.get("thread_id"),
            "task_id": receipt.get("task_id") or receipt.get("turn_id") or task_id or receipt.get("thread_id"),
        }
        if receipt.get("turn_id") is not None:
            result["turn_id"] = receipt["turn_id"]
        if worktree_branch is not None:
            result["worktree_branch"] = worktree_branch
        return result
