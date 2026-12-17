"""Local adapter thread records and turn projection."""

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Event, RLock
from time import time
from uuid import uuid4

from hyperade_drop import is_plain_local
from hyperade_protocol import validate_adapter_id, validate_message, validate_node_id

from .blocks import TurnBlocks
from .events import EventHub, IdempotencyLedger, strict_json_loads
from .protocol import AdapterError
from .workspaces import WorkspaceCatalog

MAX_RECORD = 8 << 20


def _local_message(message):
    if "blocks" not in message:
        return message
    if not isinstance(message["blocks"], list):
        raise ValueError("Message blocks must be a list")
    blocks = TurnBlocks()
    for block in message["blocks"]:
        blocks.add(block)
    return validate_message(dict(message, blocks=blocks.items))


class LocalThreads:
    def __init__(self, directory, roots=None):
        self.path = Path(directory).absolute()
        self.workspaces = WorkspaceCatalog()
        for root in roots if roots is not None else (Path.cwd(),):
            self.workspaces.register(Path(root).absolute(), is_plain_local)

    def list_workspaces(self):
        return self.workspaces.list()

    def _file(self, tid):
        return self.path / (hashlib.sha256(tid.encode()).hexdigest() + ".json")

    def _read(self, path, *, summary=False):
        try:
            info = path.lstat()
            if info.st_nlink != 1 or not is_plain_local(path, file=True):
                return None
            with path.open("rb") as src:
                opened = os.fstat(src.fileno())
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(info, opened):
                    return None
                row = strict_json_loads(src.read(MAX_RECORD + 1), max_bytes=MAX_RECORD)
            if (self._file(row["id"]) == path and type(row["stamp"]) in (int, float)
                    and 0 < row["stamp"] < 1e11 and isinstance(row["workspace"], str)
                    and (row["native"] is None or isinstance(row["native"], str))
                    and isinstance(row["messages"], list)
                    and all(m["role"] in ("user", "assistant") and isinstance(m["text"], str)
                            for m in row["messages"])):
                if summary:
                    row["messages"] = [{"role": m["role"], "text": m["text"]} for m in row["messages"]]
                else:
                    row["messages"] = [_local_message(m) for m in row["messages"]]
                return row
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            pass
        return None

    def record(self, tid, *, summary=False):
        try:
            return self._read(self._file(tid), summary=summary) if isinstance(tid, str) else None
        except ValueError:
            return None

    def timestamps(self):
        if not is_plain_local(self.path):
            return {}
        return {row["id"]: row["stamp"] for p in self.path.glob("*.json")
                if re.fullmatch("[0-9a-f]{64}", p.stem) and (row := self._read(p, summary=True))}

    def read(self, tid):
        row = self.record(tid)
        return (row["messages"], row["stamp"]) if row else (None, 0)

    def write(self, row):
        staged = None
        try:
            target = self._file(row["id"])
            parent = next(p for p in (self.path, *self.path.parents) if p.exists() or p.is_symlink())
            if not is_plain_local(parent):
                return False
            self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not is_plain_local(self.path):
                return False
            if os.path.lexists(target) and (not is_plain_local(target, file=True) or target.lstat().st_nlink != 1):
                return False
            # Keep recent history when the projection reaches its disk budget.
            messages = [_local_message(m) for m in row["messages"]]
            row = dict(row, messages=messages)
            data = json.dumps(row, ensure_ascii=False).encode()
            while len(data) > MAX_RECORD and messages:
                messages = messages[max(1, len(messages) // 2):]
                data = json.dumps(dict(row, messages=messages), ensure_ascii=False).encode()
            if len(data) > MAX_RECORD:
                return False
            with NamedTemporaryFile(dir=self.path, delete=False) as stream:
                staged = Path(stream.name)
                stream.write(data)
            os.replace(staged, target)
            return True
        except (OSError, ValueError, TypeError, KeyError):
            return False
        finally:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    pass


def thread_summary(tid, rows, stamp, workspace, running):
    title = next((row["text"].splitlines()[0] for row in rows
                  if row["role"] == "user" and row["text"].splitlines()), "Untitled")
    return {"id": tid, "title": title[:120], "preview": rows[-1]["text"][:240] if rows else "",
            "updated_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
            "workspace_id": workspace, "running": running, "messages": rows}


def thread_page(stamps, detail, cursor, limit):
    try:
        stamp, tid = cursor.split(":", 1) if cursor is not None else ("inf", "")
        bound = (float(stamp), tid)
        if type(limit) is not int or limit < 1 or (cursor is not None and (not tid or not math.isfinite(bound[0]))):
            raise ValueError()
    except (AttributeError, TypeError, ValueError) as exc:
        raise AdapterError(400, "invalid_request", "Invalid pagination") from exc
    keys = sorted(((t, tid) for tid, t in stamps.items() if (t, tid) < bound), reverse=True)
    page = []
    for stamp, tid in keys[:limit]:
        try:
            row = detail(tid)
        except AdapterError:
            continue
        del row["messages"]
        page.append(row)
    more = len(keys) > limit
    return {"threads": page, "next_cursor": "%s:%s" % keys[limit - 1] if more else None, "has_more": more}


def adapter_data(node_id, aid):
    env, relative = ("LOCALAPPDATA", "AppData/Local") if os.name == "nt" else ("XDG_STATE_HOME", ".local/state")
    base = Path(os.environ.get(env, ""))
    root = (base if base.is_absolute() else Path.home() / relative) / "hyperade" / "nodes"
    return root / validate_node_id(node_id) / "adapters" / validate_adapter_id(aid)


def approval_choice(decision):
    if isinstance(decision, dict):
        approved = decision.get("approved")
        if isinstance(decision.get("optionId"), str) and decision["optionId"]:
            return "select", decision["optionId"]
        if type(approved) is bool:
            return ("accept" if approved else "decline"), None
    if decision in ("accept", "decline", "cancel"):
        return decision, None
    raise AdapterError(400, "invalid_request", "Invalid approval decision")


class LocalAdapter:
    capabilities = {"steer": True, "approvals": False, "media": True, "models": True, "workspaces": True}

    def __init__(self, node_id, data_dir, workspace_roots):
        self.store = LocalThreads(data_dir or adapter_data(node_id, self.id), workspace_roots)
        self.register_workspace = self.store.workspaces.register
        self.unregister_workspace = self.store.workspaces.unregister
        self.events, self.ledger, self.lock = EventHub(node_id, self.id), IdempotencyLedger(), RLock()
        self.rows, self.active, self.closed = {}, {}, False

    def list_workspaces(self):
        return self.store.list_workspaces()

    def set_executable(self, explicit_path):
        return self.refresh_executable(explicit=explicit_path)

    def get_thread(self, tid):
        return self._detail(tid)

    def _detail(self, tid, *, summary=False):
        if not isinstance(tid, str):
            raise AdapterError(404, "not_found", "Unknown thread")
        with self.lock:
            row = self.rows.get(tid) or self.store.record(tid, summary=summary)
            if row is None:
                raise AdapterError(404, "not_found", "Unknown thread")
            messages = list(row["messages"])
            if (run := self.active.get(tid)) and run["text"]:
                messages.append({"role": "assistant", "text": run["text"]})
            return thread_summary(tid, messages, row["stamp"], row["workspace"], bool(run))

    def list_threads(self, *, cursor=None, limit=40):
        def summary(tid):
            return self.get_thread(tid) if tid in self.rows else self._detail(tid, summary=True)

        with self.lock:
            stamps = self.store.timestamps() | {tid: row["stamp"] for tid, row in self.rows.items()}
            return thread_page(stamps, summary, cursor, limit)

    def _prepare(self, req):
        tid = req.thread_id or uuid4().hex
        if self.closed:
            raise AdapterError(503, "offline", "Adapter is closed")
        if tid in self.active:
            raise AdapterError(409, "session_busy", "Thread already has a turn")
        row = self.rows.get(tid) or self.store.record(tid)
        if req.thread_id and row is None:
            raise AdapterError(404, "not_found", "Unknown thread")
        roots = {r["id"]: r["path"] for r in self.list_workspaces()}
        workspace = req.workspace_id or (row["workspace"] if row else next(iter(roots), None))
        if workspace not in roots or (row and row["workspace"] != workspace):
            raise AdapterError(400, "invalid_request", "Unknown or different workspace")
        return tid, row or {"id": tid, "workspace": workspace, "messages": [], "native": None}, roots[workspace]

    def _begin(self, tid, row, prompt, **fields):
        run = self.active[tid] = dict(fields, id=uuid4().hex, text="", done=Event(), stopping=False)
        self.rows[tid] = row
        row["messages"].append({"role": "user", "text": prompt})
        row["stamp"] = time()
        self.events.publish("turn.started", {"turn_id": run["id"]}, thread_id=tid)
        self.events.publish("thread.updated", {"running": True}, thread_id=tid)
        return run, {"thread_id": tid, "turn_id": run["id"], "status": "running"}

    def _delta(self, tid, run, text):
        if self.closed or not text:
            return
        remaining = (2 << 20) - len(run["text"])
        for offset in range(0, len(text := text[:remaining]), 32768):
            part = text[offset:offset + 32768]
            run["text"] += part
            self.events.publish("turn.delta", {"delta": part, "turn_id": run["id"]}, thread_id=tid)

    def _finish(self, tid, run, error=None):
        if self.active.get(tid) is not run:
            return
        del self.active[tid]
        row = self.rows[tid]
        if run["text"]:
            row["messages"].append({"role": "assistant", "text": run["text"]})
        row["stamp"] = time()
        if self.store.write(row):
            self.rows.pop(tid)
        if not self.closed:
            status = "cancelled" if run["stopping"] else "failed" if error else "completed"
            payload = {"turn_id": run["id"], "status": status}
            if error and not run["stopping"]:
                payload.update(code=error.code, message=str(error))
            self.events.publish("turn.failed" if status == "failed" else "turn.completed", payload, thread_id=tid)
            self.events.publish("thread.updated", {"running": False}, thread_id=tid)
        run["done"].set()

    def stream_events(self, *, since_seq=0):
        return self.events.stream(since_seq)
