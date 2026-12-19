"""Room tools have no client-supplied identity. The Hub owns the seat binding."""

import math
import os
import re

from hyperade_loopback_auth.fs import read_private

ROOM_MCP = "/api/rooms/mcp/"


def load_room_token(path):
    token = os.environ.pop("HYPERADE_ROOM_TOKEN", None)
    if path is not None:
        try:
            token = read_private(path, max_bytes=128).decode("ascii").rstrip("\r\n")
        except (ValueError, OSError):
            raise ValueError("Could not read private Room token file") from None
    if token is not None and not re.fullmatch(r"rmtok-[0-9a-f]{64}", token):
        raise ValueError("Invalid Room token")
    return token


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
    _tool("work", "Claim a task or write back with the latest task.epoch. Remote files require Drop v2 or handoff.",
          {"action": {"type": "string", "enum": ["claim", "update", "done", "need"]},
           "task_id": {"type": "string"}, "summary": {"type": "string"},
           "made_paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12},
           "expected_task_epoch": {"type": "integer", "minimum": 1,
                                   "description": "Required for update, done and need; use the latest task.epoch."}},
          "action", "task_id"),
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
        if args["action"] != "claim" and "expected_task_epoch" not in args:
            raise ValueError("Pass the latest task.epoch as expected_task_epoch")
        return {"timeout": 60.0, "max_bytes": 2 << 20}
    return {}
