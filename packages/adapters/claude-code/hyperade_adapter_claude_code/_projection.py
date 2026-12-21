from collections import deque
import math, os, re
from time import monotonic
from hyperade_adapter_base import strict_json_loads
from hyperade_adapter_base.blocks import TurnBlocks, output_text
from hyperade_adapter_base.transcript import TranscriptIndex, clean, offset, sample_lines, stamp, title as session_title, workspace
try: from hyperade_ops_dx.usage_ledger import classify_quota_failure as _quota_fn, extract_retry_after as _retry_fn
except ImportError: _quota_fn = _retry_fn = None
LINE_LIMIT = 4 << 20
_Q_CODES = {"429", "rate_limit", "rate_limited", "rate_limit_exceeded", "rate_limit_error", "too_many_requests",
            "quota_exceeded", "insufficient_quota", "usage_limit", "usage_limit_reached", "usage_limit_exceeded", "resource_exhausted"}
_Q_MSG = re.compile(
    r"^429$|(?<!\w)\(\s*429\s*\)(?!\s*:)|\b(?P<ex>(?:not|no|never|without)\s+(?:(?:a|an|the|any|being|longer)\s+){0,2}"
    r"|(?:disk|media\s+vault|storage|upload)\s+(?=quota)"
    r"|(?:exit(?:ed)?(?:\s+with)?(?:\s+return)?|return|(?:(?:sub)?process|command|worker)(?:\s+returned)?)\s+(?=code|status|returned))?"
    r"(?:(?:http(?:/\d+(?:\.\d+)?)?|status(?:[_ -]?code)?|code|error|returned)\b\s*(?:[:=]\s*)?429"
    r"|rate[_ -]?limit(?:ed|s|ing|_exceeded|_error)?|too[_ -]?many[_ -]?requests|quota[_ -]?exceeded|insufficient[_ -]?quota"
    r"|usage[_ -]?limit(?:ed|s|_reached|_exceeded)?|resource[_ -]?exhausted|exceeded (?:your |the )?(?:current )?(?:api )?quota"
    r"|out of quota|credit balance is too low|hit (?:your |the )?(?:usage|rate) limit)\b", re.I)

def frame(raw):
    try: return obj(strict_json_loads(raw, max_bytes=LINE_LIMIT))
    except ValueError: return {}
def obj(value): return value if isinstance(value, dict) else {}
def parts(content):
    if isinstance(content, str): return [{"type": "text", "text": content}]
    return list(map(obj, content)) if isinstance(content, list) else []

def usage_metrics(row):
    kind, ev = row.get("type"), obj(row.get("event"))
    usage = (obj(row.get("usage")) if kind == "result" else obj(obj(row.get("message")).get("usage")) or obj(row.get("usage")) if kind == "assistant"
             else obj(obj(ev.get("message")).get("usage")) if kind == "stream_event" and ev.get("type") == "message_start"
             else obj(ev.get("usage")) if kind == "stream_event" and ev.get("type") == "message_delta" else {})
    out = {k: v for k in ("input_tokens", "output_tokens") if type(v := usage.get(k)) is int and v >= 0}
    ms = row.get("duration_ms") if kind == "result" else None
    if type(ms) in (int, float) and math.isfinite(ms) and ms >= 0: out["duration_ms"] = ms
    return out

def _quota_hit(code, msg):
    if _quota_fn is not None: return _quota_fn(code, msg).is_quota_error
    norm = re.sub(r"[-\s]+", "_", code.strip().lower()) if isinstance(code, str) else ""
    return (type(code) is int and code == 429) or norm in _Q_CODES or (isinstance(msg, str) and any(not m["ex"] for m in _Q_MSG.finditer(msg.strip())))

def is_quota_error(row=None, stderr=""):
    codes, msgs = [], [stderr] if isinstance(stderr, str) and stderr else []
    if isinstance(row, dict):
        err = row.get("error")
        sources = (row, err) if isinstance(err, dict) else (row,)
        codes.extend(s.get(k) for s in sources for k in ("code", "error_code", "subtype", "status", "status_code", "type") if s is err or k != "type")
        if type(err) in (int, str): codes.append(err)
        msgs.extend(v for s in sources for k in ("result", "message", "detail", "error") if isinstance(v := s.get(k), str))
        if isinstance(errs := row.get("errors"), list): msgs.extend(v for v in errs if isinstance(v, str))
    return any(_quota_hit(c, None) for c in codes) or _quota_hit(None, "\n".join(msgs))
def retry_after_s(row=None, stderr=""): return None if _retry_fn is None else (_retry_fn(row, row.get("result") if isinstance(row, dict) else None) if isinstance(row, dict) else None) or (_retry_fn(None, stderr) if stderr else None)

class Reply(TurnBlocks):
    def __init__(self, *stream):
        super().__init__(*stream)
        self.changes = {}
    def tool_part(self, part, row=None):
        if part.get("type") == "tool_use":
            key, name, args = part.get("id"), part.get("name"), obj(part.get("input"))
            if not isinstance(key, str) or not key or not isinstance(name, str): return
            path = args.get("file_path") or args.get("notebook_path")
            self.tool(key, name, summary=args.get("command") or path)
            if path and name in ("Edit", "MultiEdit", "Write", "NotebookEdit"): self.changes[key] = path, name
        elif part.get("type") == "tool_result" and isinstance(key := part.get("tool_use_id"), str):
            failed, output = part.get("is_error"), output_text(part.get("content"))
            self.tool(key, status="error" if failed else "ok", output=output)
            change = self.changes.pop(key, None)
            if change and not failed:
                path, name = change
                result = obj((row or part).get("toolUseResult") or (row or part).get("tool_use_result"))
                created = result.get("type") == "create" if "type" in result else (
                    result["originalFile"] is None if "originalFile" in result else (output or "").startswith("File created successfully"))
                self.file(path, "A" if name == "Write" and created else "M")

def title(text): return session_title(text, "Claude Code session")
def session(path, *, detail=True):
    modified, lines = sample_lines(path, 64 << 10, 448 << 10)
    name, cwd, messages, reply, answer = None, None, deque(maxlen=129), Reply(), ""
    for raw in lines:
        if not detail and name and cwd: break
        if raw is None:
            if reply: messages.append(reply.message(answer))
            reply, answer = Reply(), ""
            continue
        row = frame(raw)
        value, role = row.get("cwd"), row.get("type")
        if not cwd and isinstance(value, str) and "\0" not in value and os.path.isabs(value): cwd = os.path.normpath(value)
        if role not in ("user", "assistant") or row.get("isSidechain") is True or not detail and (name or role != "user"): continue
        content = parts(obj(row.get("message")).get("content"))
        text = output_text([p for p in content if p.get("type") == "text" and p.get("text")]) or ""
        if role == "user" and text.strip(): name = name or title(text)
        if not detail: continue
        if text.strip() and (role == "user" or answer) and reply:
            messages.append(reply.message(answer))
            reply, answer = Reply(), ""
        if role == "user" and text.strip(): messages.append({"role": role, "text": text})
        separator = ""
        for part in content:
            kind = part.get("type")
            if role == "assistant" and kind == "text" and isinstance(piece := part.get("text"), str) and piece:
                reply.text(separator + piece); separator, answer = "\n", text
            elif role == "assistant" and kind == "thinking": reply.text(part.get(kind), kind)
            else: reply.tool_part(part, row)
    if reply: messages.append(reply.message(answer))
    item = dict(id=path.stem, title=name or title(""), running=False, updated_at=stamp(modified), cwd=cwd)
    return dict(item, messages=list(messages)[-128:], truncated=None in lines or len(messages) > 128) if detail else item

class Projection(TranscriptIndex):
    def read(self, thread_id=None): return self.snapshot(monotonic(), session, thread_id)
