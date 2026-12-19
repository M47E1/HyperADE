from collections import deque
import os
from pathlib import Path
from time import monotonic
from hyperade_adapter_base import strict_json_loads
from hyperade_adapter_base.blocks import TurnBlocks, output_text
from hyperade_adapter_base.transcript import TranscriptIndex, clean, offset, sample_lines, stamp, title as session_title, workspace
LINE_LIMIT = 4 << 20

def frame(raw):
    try:
        return obj(strict_json_loads(raw, max_bytes=LINE_LIMIT))
    except ValueError:
        return {}
def obj(value):
    return value if isinstance(value, dict) else {}
def parts(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return list(map(obj, content)) if isinstance(content, list) else []

class Reply(TurnBlocks):
    def __init__(self, *stream):
        super().__init__(*stream)
        self.changes = {}
    def tool_part(self, part, row=None):
        if part.get("type") == "tool_use":
            key, name, args = part.get("id"), part.get("name"), obj(part.get("input"))
            if not isinstance(key, str) or not key or not isinstance(name, str):
                return
            path = args.get("file_path") or args.get("notebook_path")
            self.tool(key, name, summary=args.get("command") or path)
            if path and name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                self.changes[key] = path, name
        elif part.get("type") == "tool_result" and isinstance(key := part.get("tool_use_id"), str):
            failed = part.get("is_error")
            output = output_text(part.get("content"))
            self.tool(key, status="error" if failed else "ok", output=output)
            change = self.changes.pop(key, None)
            if change and not failed:
                path, name = change
                row = row or part
                result = obj(row.get("toolUseResult") or row.get("tool_use_result"))
                created = result.get("type") == "create"
                if "type" not in result:
                    created = (result["originalFile"] is None if "originalFile" in result
                               else (output or "").startswith("File created successfully"))
                self.file(path, "A" if name == "Write" and created else "M")
def title(text):
    return session_title(text, "Claude Code session")
def session(path, *, detail=True):
    modified, lines = sample_lines(path, 64 << 10, 448 << 10)
    name, cwd, messages = None, None, deque(maxlen=129)
    reply, answer = Reply(), ""
    for raw in lines:
        if not detail and name and cwd:
            break
        if raw is None:
            if reply:
                messages.append(reply.message(answer))
            reply, answer = Reply(), ""
            continue
        row = frame(raw)
        value, role = row.get("cwd"), row.get("type")
        if not cwd and isinstance(value, str) and "\0" not in value and os.path.isabs(value):
            cwd = os.path.normpath(value)
        if role not in ("user", "assistant") or row.get("isSidechain") is True:
            continue
        if not detail and (name or role != "user"):
            continue
        content = parts(obj(row.get("message")).get("content"))
        text = output_text([p for p in content if p.get("type") == "text" and p.get("text")]) or ""
        if role == "user" and text.strip():
            name = name or title(text)
        if not detail:
            continue
        if text.strip() and (role == "user" or answer) and reply:
            messages.append(reply.message(answer))
            reply, answer = Reply(), ""
        if role == "user" and text.strip():
            messages.append({"role": role, "text": text})
        separator = ""
        for part in content:
            kind = part.get("type")
            if role == "assistant" and kind == "text" and isinstance(piece := part.get("text"), str) and piece:
                reply.text(separator + piece)
                separator, answer = "\n", text
            elif role == "assistant" and kind == "thinking":
                reply.text(part.get(kind), kind)
            else:
                reply.tool_part(part, row)
    if reply:
        messages.append(reply.message(answer))
    item = dict(id=path.stem, title=name or title(""), running=False, updated_at=stamp(modified), cwd=cwd)
    return dict(item, messages=list(messages)[-128:], truncated=None in lines or len(messages) > 128) if detail else item

class Projection(TranscriptIndex):
    def read(self, thread_id=None):
        return self.snapshot(monotonic(), session, thread_id)
