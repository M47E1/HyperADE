"""Room tools have no client-supplied identity. The Hub owns the seat binding."""

import math
import os
from pathlib import Path
import re

from hyperade_artifact_sandbox.policy import AGENT_PRIVATE, plain_segment
from hyperade_loopback_auth.fs import read_private

ROOM_MCP = "/api/rooms/mcp/"


def _check_token_path(path):
    # Room tokens themselves may live under .hyperade-private and end in .token.
    if path.drive.startswith("\\\\") or path.anchor == "//" or any(
        not plain_segment(part) or part.casefold() in AGENT_PRIVATE or ".sqlite" in part.casefold()
        for part in path.parts[1:]
    ):
        raise ValueError


def validate_room_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"rmtok-[0-9a-f]{64}", token):
        raise ValueError("Invalid Room token")
    return token


def load_room_token(path, *, fallback=None):
    # The CLI consumes the environment before parsing; direct callers must also clear it.
    token = os.environ.pop("HYPERADE_ROOM_TOKEN", fallback)
    if path is not None:
        try:
            path = Path(path)
            if not path.name:
                raise ValueError
            path = path.absolute()
            _check_token_path(path)
            if path.is_symlink():
                raise ValueError
            _check_token_path(path.resolve())
            token = read_private(path, max_bytes=128).decode("ascii").rstrip("\r\n")
        except (ValueError, OSError, RuntimeError):
            raise ValueError("Could not read private Room token file") from None
    return validate_room_token(token) if token is not None else None


def _tool(operation, description, properties, *required):
    return {"name": "hyperade_room_" + operation, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                            "additionalProperties": False}}


_SCHEMAS = (
    _tool("peers", "List seats in this room and flag busy seats silent for at least 90 seconds.", {}),
    _tool("send", "Send up to 256 KiB UTF-8. Set expect_reply=false and reply_to_msg_id to answer.",
          {"to_seat_id": {"type": "string"}, "message": {"type": "string"},
           "expect_reply": {"type": "boolean", "default": True},
           "reply_to_msg_id": {"type": "integer", "minimum": 1}}, "to_seat_id", "message"),
    _tool("wait", "Wait for answers to your questions, an incoming question, or timeout (1–150 seconds).",
          {"msg_ids": {"type": "array", "items": {"type": "integer", "minimum": 1},
                       "minItems": 1, "maxItems": 64},
           "timeout_s": {"type": "number", "default": 150}}, "msg_ids"),
    _tool("read", "Read a room message by Unicode code point, up to 16000 per page.",
          {"msg_id": {"type": "integer", "minimum": 1}, "offset": {"type": "integer", "minimum": 0, "default": 0},
           "limit": {"type": "integer", "default": 16000}}, "msg_id"),
    _tool("work", "Claim a ready task or update leased work. Remote files require Drop v2 or handoff.",
          {"action": {"type": "string", "enum": ["claim", "update", "done", "need"]},
           "task_id": {"type": "string", "description": "Defaults to the first ready task for claim, "
                                                      "otherwise the only task leased by this scope."},
           "summary": {"type": "string"},
           "made_paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12},
           "expected_task_epoch": {"type": "integer", "minimum": 1,
                                   "description": "For writeback, pass task.epoch or use this scope's last lease."}},
          "action"),
)
TOOLS = {schema["name"]: schema for schema in _SCHEMAS}


def request_options(name, args):
    if name == "hyperade_room_wait":
        timeout = args.get("timeout_s", 150)
        if type(timeout) not in (int, float) or isinstance(timeout, float) and not math.isfinite(timeout):
            raise ValueError("Invalid timeout_s")
        # 64 previews of 4000 code points, including JSON escapes and metadata.
        return {"timeout": max(1, min(150, timeout)) + 10, "max_bytes": 2 << 20}
    if name == "hyperade_room_work":
        return {"timeout": 60.0, "max_bytes": 2 << 20}
    return {}
