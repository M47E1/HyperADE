"""Codex app-server projection of the shared adapter contract."""

import json
import os
import stat
import subprocess
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Condition, Lock, Thread
from time import monotonic, sleep, time
from typing import ClassVar
from uuid import uuid4

from hyperade_adapter_base import (
    EXECUTION_POLICIES,
    AdapterError,
    EventHub,
    IdempotencyLedger,
    normalize_turn_request,
    strict_json_loads,
)
from hyperade_adapter_base.room_process import RoomHomes
from hyperade_adapter_base.room_projection import compact_terminal
from hyperade_adapter_base.discovery import UNCHANGED, discover_cli as find_cli
from hyperade_adapter_base.discovery import launch_executable
from hyperade_adapter_base.probe import (
    ERROR, LOGIN, READY, acquire_probe_lock, check_probe_cancelled, login_required, missing, probe_error, receipt,
)
from hyperade_adapter_base.media import IMAGE_MIMES, media_descriptor, prompt_with_files
from hyperade_adapter_base.models import curated_models, model_catalog, model_row
from hyperade_adapter_base.workspaces import WorkspaceCatalog

from ._projection import Items, messages
from ._room import RoomLink
from .approvals import blocked_prompt, has_secret, require_reviewable
from .rpc import MAX_LINE, RpcConnection, _is_rpc_quota_error, _retry_after

APPROVALS = {
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/tool/requestUserInput",
}
UNCERTAIN = {"disconnected", "timed_out", "protocol_error"}
MAX_DELTA_EVENT, MAX_STRUCTURED_EVENT = 32 << 10, 256 << 10
_SSE_OVERHEAD = 4096  # Envelope, bounded thread ID and SSE framing.
_SUMMARY_FIELDS = ("threadId", "turnId", "turn_id", "itemId", "request_id", "method", "status", "code")
_ROOM_PAGE = "hyperade.room:"


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _wire_text(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and value.strip() and _json_size(value) <= 1024


def _receipt_field(reply, key, field, default=None):
    record = reply.get(key) if isinstance(reply, dict) else None
    value = record.get(field, default) if isinstance(record, dict) else None
    if not _wire_text(value):
        raise AdapterError(502, "protocol_error", f"Invalid Codex {key}.{field} receipt")
    return value


def _summary_fields(payload):
    return {key: payload[key] for key in _SUMMARY_FIELDS if _wire_text(payload.get(key))}


def _enrich_quota_failure(target, source):
    if not isinstance(target, dict) or not isinstance(source, dict):
        return
    turn = source.get("turn")
    nested = turn.get("error") if isinstance(turn, dict) else None
    candidates = [source]
    for item in (source.get("error"), nested):
        if isinstance(item, dict):
            candidates.append(item)
    hit = False
    for obj in candidates:
        info = obj.get("codexErrorInfo")
        if isinstance(info, dict):
            for detail in (info, *info.values()):
                if isinstance(detail, dict) and _is_rpc_quota_error(detail.get("httpStatusCode"), None, None):
                    hit = True
        for key in ("code", "error_code", "status", "httpStatusCode", "codexErrorInfo"):
            if key in obj and _is_rpc_quota_error(obj[key], None, None):
                hit = True
        for key in ("message", "additionalDetails"):
            if isinstance(obj.get(key), str) and _is_rpc_quota_error(None, obj[key], None):
                hit = True
    if not hit:
        return
    target["code"] = "rate_limited"
    if _retry_after is not None:
        retry_after = None
        for obj in candidates:
            retry_after = _retry_after(obj, obj.get("message") if isinstance(obj.get("message"), str) else None)
            if retry_after is not None:
                break
        if retry_after is not None:
            target["retry_after_s"] = retry_after
            target["retry_at"] = round(time() + retry_after, 3)


def _codex_usage(source):
    if not isinstance(source, dict):
        return {}
    usage = source.get("tokenUsage") or source.get("usage")
    if isinstance(usage, dict) and isinstance(usage.get("last"), dict):
        usage = usage["last"]
    if not isinstance(usage, dict):
        return {}
    metrics = {}
    for field, keys in (("input_tokens", ("input_tokens", "inputTokens", "prompt_tokens")),
                        ("output_tokens", ("output_tokens", "outputTokens", "completion_tokens"))):
        for key in keys:
            val = usage.get(key)
            if type(val) is int and val >= 0:
                metrics[field] = val
                break
    return metrics


def _workspace_rows(items, *, use_row_id=True):
    entries = items.items() if isinstance(items, dict) else (("", item) for item in items)
    for key, row in entries:
        key_is_abs = isinstance(key, str) and os.path.isabs(key)
        if isinstance(row, str):
            row = {"path": row}
        elif not isinstance(row, dict):
            if not key_is_abs:
                continue
            row = {"path": key}
        paths = [row.get("path") or row.get("cwd")]
        if isinstance(row.get("rootPaths"), list):
            paths.extend(row["rootPaths"])
        if isinstance(row.get("roots"), list):
            paths.extend(root.get("path") if isinstance(root, dict) else root for root in row["roots"])
        unique_paths = {}
        for path in paths:
            if isinstance(path, str) and os.path.isabs(path):
                unique_paths.setdefault(os.path.normcase(os.path.normpath(path)), path)
        paths = [key] if key_is_abs and not unique_paths else unique_paths.values()
        for path in paths:
            leaf, name = Path(path).name, row.get("name")
            workspace_id = path
            # A shared project ID must never follow whichever root happens to be first.
            if len(paths) > 1:
                if name and name != leaf:
                    name = f"{name} · {leaf}"
            elif use_row_id:
                workspace_id = str(row.get("id") or ("" if key_is_abs else key) or path)
            yield {"id": workspace_id, "name": str(name or leaf or path), "path": path}


def _bounded_payload(payload, *, terminal=False):
    if _json_size(payload) <= MAX_STRUCTURED_EVENT - _SSE_OVERHEAD:
        return payload
    return compact_terminal(payload) if terminal else dict(_summary_fields(payload), truncated=True)


def _approval_payload(payload):
    # The SSE budget can remove the entire question list, including isSecret.
    sensitive = has_secret(payload)
    if sensitive or blocked_prompt(payload):
        payload["filtered"] = True
    bounded = _bounded_payload(payload)
    if bounded is not payload:
        bounded.update(filtered=True, has_secret=sensitive)
    return bounded


def _delta_payloads(params):
    text = params.get("delta")
    if not isinstance(text, str):
        raise ValueError("Invalid Codex delta")
    payload = dict(params, turn_id=params.get("turnId"))
    limit = MAX_DELTA_EVENT - _SSE_OVERHEAD
    if len(text) <= limit and _json_size(payload) <= limit:
        yield payload
        return
    small = _summary_fields(payload)
    budget = limit - _json_size(dict(small, delta=""))
    start, width = 0, budget
    while start < len(text):
        piece = text[start:start + width]
        size = _json_size(piece)
        if size > budget:
            width = max(1, len(piece) * budget // size)
            continue
        yield dict(small, delta=piece)
        start += len(piece)
    if not text:
        yield dict(small, delta="")


class CodexAdapter:
    id = "codex"
    policy_support = dict.fromkeys(EXECUTION_POLICIES, "enforced")
    display_name = "Codex"
    capabilities: ClassVar[dict[str, bool]] = {
        "steer": True, "approvals": True, "media": True, "models": True, "workspaces": True,
    }

    def __init__(self, node_id="local", *, exe=None, codex_home=None, workspace_roots=None, spawn=None, timeout=15):
        self._explicit_exe = exe
        self.exe = find_cli("codex", exe)
        self.home = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self.spawn, self.timeout = spawn or subprocess.Popen, timeout
        self._home_env = (("CODEX_HOME", str(self.home.absolute())),) if codex_home is not None else ()
        self._pool = {}
        self.conn, self.closed = None, False
        self.connect_lock, self.state_lock, self.submit_lock = Lock(), Condition(Lock()), Lock()
        self.events, self.ledger = EventHub(node_id, self.id), IdempotencyLedger()
        self.active, self.approvals, self.finished = {}, {}, OrderedDict()
        self._homes, self._rooms, self._room_threads = RoomHomes(), set(), OrderedDict()
        self.turn_items = {}
        self.pages, self.generation, self.workspace_ids = {}, 0, {}
        self._last_pages = OrderedDict()
        roots = workspace_roots if workspace_roots is not None else os.environ.get("CODEX_WORKSPACE_ROOTS", "").split(os.pathsep)
        self.roots = tuple(os.path.abspath(p) for p in roots if p)
        self.thread_roots, self.model_cache = {}, None
        self.workspaces = WorkspaceCatalog()
        self.register_workspace = self.workspaces.register

    def unregister_workspace(self, root):
        self.workspaces.unregister(root)
        with self.submit_lock, self.connect_lock, self.state_lock:
            idle = [self._pool.pop(k) for k, c in list(self._pool.items()) if getattr(c, "worktree_root", None) == Path(root)
                    and all(owner is not c for owner, _ in self.active.values())]
        for conn in idle: conn.close()

    def _detach_connections(self):
        connections = list(self._pool.values())
        self._pool.clear()
        if self.conn:
            connections.append(self.conn)
            self.conn = None
        return connections

    def refresh_executable(self, explicit=UNCHANGED, *, before_apply=None):
        with self.submit_lock, self.connect_lock:
            with self.state_lock:
                if self.closed or self.active:
                    return False
                value = self._explicit_exe if explicit is UNCHANGED else explicit
                exe = find_cli("codex", value)
                if before_apply is not None:
                    before_apply()
                connections = ()
                if exe != self.exe:
                    connections = self._detach_connections()
                    self._last_pages.clear()
                    self.model_cache = None
                    self._invalidate()
                self.exe, self._explicit_exe = exe, value
            for conn in connections:
                conn.close()
            return True

    set_executable = refresh_executable
    commit_executable = refresh_executable

    def probe(self, timeout=8.0):
        started = monotonic()
        if not self.health()["online"]:
            return missing(self.id, started)
        deadline = started + timeout
        try:
            conn = self._connection(deadline=deadline)
            try:
                result = conn.call("account/read", {"refreshToken": False}, best_effort=True, deadline=deadline)
            except AdapterError as exc:
                if exc.code != "unsupported":
                    raise
                result = conn.call("model/list", {"limit": 1}, best_effort=True, deadline=deadline)
            if not isinstance(result, dict):
                return receipt(self.id, started, ERROR, "Codex 返回了无效的握手结果")
            if not (login_required(result) or
                    (result.get("requiresOpenaiAuth") is True and result.get("account") is None)):
                return receipt(self.id, started, READY, "Codex app-server 已握手就绪")
        except Exception as exc:
            if not login_required(getattr(exc, "message", "")):
                return probe_error(self.id, started, exc)
        return receipt(self.id, started, LOGIN, "Codex 尚未登录，请运行 codex login")

    def health(self):
        connections = (self.conn, *self._pool.values())
        return {"adapter_id": self.id, "steer_mode": "native", "policy_support": self.policy_support.copy(),
                "online": bool(not self.closed and self.exe and os.path.isfile(self.exe)),
                "connected": not self.closed and any(c and c.ready and c.alive for c in connections)}

    def _connection(self, *, deadline=None, policy="default", worktree_env=()):
        if not (self.connect_lock.acquire() if deadline is None else
                acquire_probe_lock(self.connect_lock, deadline - monotonic())):
            raise AdapterError(504, "timed_out", "Codex connection is busy")
        try:
            exe = launch_executable(self.exe, self._explicit_exe)
            if self.closed or not exe:
                raise AdapterError(503, "offline", "Codex is not available")
            key = policy, worktree_env
            resident = key == ("default", ())
            with self.state_lock:
                conn = self.conn if resident else self._pool.get(key)
            if conn and conn.alive:
                return conn
            if conn:
                conn.close()
            check_probe_cancelled()
            conn = RpcConnection.connect(exe, self.spawn, self._message, self._lost, self.timeout,
                                         deadline=deadline, policy=policy, extra_env=self._home_env + worktree_env)
            with self.state_lock:
                if not conn.alive:
                    raise AdapterError(503, "disconnected", "Codex connection lost")
                if resident:
                    self.conn = conn
                    Thread(target=self._discover_models, args=(conn,), daemon=True).start()
                else:
                    self._pool[key] = conn
            return conn
        finally:
            self.connect_lock.release()

    def list_models(self):
        with self.state_lock:
            return deepcopy(self.model_cache) if self.model_cache else curated_models(self.id)

    def _discover_models(self, conn):
        try:
            result = conn.call("model/list", {"limit": 100}, best_effort=True)
        except AdapterError:
            return
        rows = result.get("data") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            return
        models, default = [], None
        for row in rows:
            if not isinstance(row, dict) or row.get("hidden"):
                continue
            model = row.get("model") or row.get("id")
            if not isinstance(model, str) or not model:
                continue
            effort_rows = row.get("supportedReasoningEfforts")
            levels = [level["reasoningEffort"] for level in (effort_rows if isinstance(effort_rows, list) else [])
                      if isinstance(level, dict) and isinstance(level.get("reasoningEffort"), str)]
            label = row.get("displayName")
            models.append(model_row(model, label if isinstance(label, str) and label else model,
                                    levels, row.get("defaultReasoningEffort")))
            if row.get("isDefault") is True:
                default = model
        if models:
            with self.state_lock:
                if self.conn is conn and not self.closed:
                    self.model_cache = model_catalog(models, default)

    def list_workspaces(self, *, _conn=None):
        with self.state_lock:
            sources = [_workspace_rows([*self.roots, *self.thread_roots])]
        explicit = {os.path.normcase(os.path.normpath(p)): p for p in self.roots}
        try:
            path = self.home / ".codex-global-state.json"
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                with path.open("rb") as source:
                    current = os.fstat(source.fileno())
                    if os.path.samestat(info, current) and current.st_nlink == 1:
                        local = strict_json_loads(source.read(MAX_LINE + 1), max_bytes=MAX_LINE)
                        items = local.get("local-projects") if isinstance(local, dict) else None
                        if isinstance(items, (dict, list)):
                            # Electron IDs are not app-server IDs. Paths remain valid after connection.
                            sources.append(_workspace_rows(items, use_row_id=False))
        except (OSError, ValueError):
            pass
        conn = _conn or self.conn
        if not self.closed and conn and conn.ready and conn.alive:
            try:
                result = conn.call("project/list", {}, best_effort=True)
                if isinstance(result, dict):
                    result = result.get("projects") or result.get("data")
                if isinstance(result, list):
                    sources.append(_workspace_rows(result))
            except AdapterError:
                pass
        sources.append(_workspace_rows(self.workspaces.list()))
        projects, owners = {}, {}
        for rows in sources:
            for row in rows:
                key = os.path.normcase(os.path.normpath(row["path"]))
                if key in explicit:
                    row["id"] = explicit[key]
                if owners.setdefault(row["id"], key) != key:
                    row["id"] = row["path"]
                projects[key] = row
        ids = {key: row["id"] for key, row in projects.items()}
        with self.state_lock:
            if self.workspace_ids != ids:
                self.workspace_ids = ids
                self._invalidate()
        return list(projects.values())

    def _summary(self, thread):
        tid, path = thread["id"], thread.get("cwd") or ""
        if not isinstance(path, str) or not isinstance(thread.get("status") or {}, dict):
            raise AdapterError(502, "protocol_error", "Invalid Codex thread summary")
        if os.path.isabs(path) and path not in self.thread_roots:
            if len(self.thread_roots) >= 256:
                self.thread_roots.pop(next(iter(self.thread_roots)))
            self.thread_roots[path] = None
        stamp = thread.get("updatedAt")
        if isinstance(stamp, (int, float)):
            try:
                stamp = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                stamp = ""
        return {"id": tid, "title": thread.get("name") or thread.get("title") or "Untitled",
                "updated_at": stamp or "", "preview": thread.get("preview") or "",
                "running": tid in self.active or (thread.get("status") or {}).get("type") == "active",
                "workspace_id": self.workspace_ids.get(os.path.normcase(os.path.normpath(path)), path or None)}

    def list_threads(self, *, cursor=None, limit=40):
        if type(limit) is not int or limit < 1 or (cursor is not None and not isinstance(cursor, str)):
            raise AdapterError(400, "invalid_request", "Invalid pagination")
        key, conn = (cursor, limit), None
        for retry in (False, True):
            if retry:
                sleep(min(0.25, self.timeout * 0.05))
            timeout = min(self.timeout, 8.0) if retry else self.timeout
            deadline = monotonic() + timeout
            try:
                if not conn or not conn.alive:
                    conn = self._connection(deadline=deadline)
                with self.state_lock:
                    cached = self.pages.get(key)
                    if cached and cached[0] > monotonic():
                        return deepcopy(cached[1])
                    generation = self.generation
                    rooms = {tid: self._listed(row) for tid, row in reversed(self._room_threads.items())}
                rows, next_cursor = self._thread_page(conn, rooms, cursor, limit, timeout, deadline)
                break
            except AdapterError as exc:
                if exc.code not in ("timed_out", "disconnected"):
                    raise
                if not retry:
                    continue
                with self.state_lock:
                    # A submission may own the resident before turn/started arrives.
                    retire = (exc.code == "timed_out" and conn is not None and conn is self.conn
                              and not self.submit_lock.locked()
                              and all(owner is not conn for owner, _ in self.active.values()))
                    if retire:
                        self.conn = None
                    page = self._fallback_page(key)
                if retire:
                    conn.close()
                if page is None:
                    raise
                return page
        with self.state_lock:
            page = {"threads": rows, "next_cursor": next_cursor, "has_more": next_cursor is not None}
            if conn is self.conn and not self.closed:
                self._last_pages[key] = (monotonic(), page)
                self._last_pages.move_to_end(key)
                if len(self._last_pages) > 64:
                    self._last_pages.popitem(last=False)
            if generation == self.generation:
                if len(self.pages) >= 64:
                    self.pages.pop(next(iter(self.pages)))
                self.pages[key] = (monotonic() + 5, page)
            return deepcopy(page)

    def _fallback_page(self, key):
        # Called under state_lock. Cached membership is useful; stale liveness is not.
        last = self._last_pages.get(key)
        if self.closed or not last or monotonic() - last[0] > 300:
            return None
        page = deepcopy(last[1])
        for index, row in enumerate(page["threads"]):
            tid = row["id"]
            if tid in self._room_threads:
                page["threads"][index] = self._listed(self._room_threads[tid])
            elif tid in self.active:
                row["running"] = True
            else:
                row.pop("running", None)
        return page

    def _thread_page(self, conn, rooms, cursor, limit, timeout, deadline):
        # Private homes are invisible to thread/list. Page the newest Room summaries
        # first, then the resident's native cursors, excluding shadowed IDs throughout.
        rows = []
        if cursor is None or cursor.startswith(_ROOM_PAGE):
            position = "0" if cursor is None else cursor[len(_ROOM_PAGE):]
            if not (len(position) <= 9 and position.isascii() and position.isdecimal()):
                raise AdapterError(400, "invalid_request", "Invalid Room cursor")
            start = int(position)
            rows = list(rooms.values())[start:start + limit]
            if start + limit < len(rooms):
                return rows, _ROOM_PAGE + str(start + limit)
            cursor = None
        seen = set()
        while True:
            if not isinstance(cursor, (str, type(None))) or cursor in seen:
                raise AdapterError(502, "protocol_error", "Invalid Codex thread cursor")
            seen.add(cursor)
            slots = limit - len(rows)
            result = conn.call("thread/list", {"sortKey": "updated_at", "sortDirection": "desc",
                                              "limit": slots or limit, "cursor": cursor},
                               keep_alive_on_timeout=True, timeout=timeout, deadline=deadline)
            native = [row for row in result["data"] if row["id"] not in rooms]
            if not slots and native:
                # Look ahead past duplicate-only pages without consuming the next native row.
                return rows, cursor if cursor is not None else _ROOM_PAGE + str(len(rooms))
            with self.state_lock:
                rows.extend(self._listed(row) for row in native)
            cursor = result.get("nextCursor")
            if cursor is None or not rooms:
                return rows, cursor

    def _listed(self, row):
        if cached := self._room_threads.get(row["id"]):
            return {k: v for k, v in cached.items() if k != "messages"}
        return self._summary(row)

    def get_thread(self, thread_id):
        with self.state_lock:
            active = self.active.get(thread_id)
            conn = active[0] if active else None
            if conn is None and thread_id in self._room_threads:
                return dict(deepcopy(self._room_threads[thread_id]), pending_approvals=[])
        conn = conn or self._connection()
        try:
            return self._read_thread(conn, thread_id)
        except (AttributeError, TypeError, KeyError, ValueError):
            raise AdapterError(502, "protocol_error", "Invalid Codex thread detail") from None
        except AdapterError:
            with self.state_lock:
                if conn.room and thread_id in self._room_threads and thread_id not in self.active:
                    return dict(deepcopy(self._room_threads[thread_id]), pending_approvals=[])
            raise

    def _read_thread(self, conn, thread_id):
        params = {"threadId": thread_id}
        thread = conn.call("thread/read", params)["thread"]
        if thread.get("id") != thread_id:
            raise AdapterError(502, "protocol_error", "Unexpected Codex thread")
        turns, seen = [], set()
        try:
            while True:
                page = conn.call("thread/turns/list", dict(params, sortDirection="asc",
                                                         limit=20, itemsView="full"))
                turns.extend(page["data"])
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                if cursor in seen:
                    raise AdapterError(502, "protocol_error", "Repeated turn cursor")
                seen.add(cursor)
                params["cursor"] = cursor
        except AdapterError as exc:
            if exc.code != "unsupported":
                raise
            turns = conn.call("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]["turns"]
        rows = [message for turn in turns for message in messages(turn, room=bool(conn.room))]
        with self.state_lock:
            if conn.room and self.active.get(thread_id) != (conn, conn.room.turn):
                if thread_id not in self._room_threads:
                    raise AdapterError(404, "not_found", "Room thread retired")
                return dict(deepcopy(self._room_threads[thread_id]), pending_approvals=[])
            detail = dict(self._summary(thread), messages=rows, pending_approvals=[
                row[3] for row in self.approvals.values() if row[:2] == (conn, thread_id) and conn.alive
            ])
        # TurnBlocks may merge across invisible items. The final visible strings,
        # not the native RPC item boundaries, are the authority at egress.
        return conn.room.visible(detail) if conn.room else deepcopy(detail)

    def start_turn(self, req):
        req = normalize_turn_request(req)
        images, paths = [], []
        for part in req.attachments:
            if not isinstance(part, dict):
                raise AdapterError(400, "invalid_request", "Expected a Codex image attachment")
            if "media_id" in part:
                media = media_descriptor(part)
                if media["mime"] in IMAGE_MIMES:
                    images.append({"type": "localImage", "path": media["path"]})
                else:
                    paths.append(media["path"])
                continue
            kind = part.get("type")
            key = {"image": "url", "localImage": "path"}.get(kind)
            if not key or not isinstance(part.get(key), str) or not part[key]:
                raise AdapterError(400, "invalid_request", "Expected a Codex image attachment")
            images.append({"type": kind, key: part[key]})
        inputs = [{"type": "text", "text": prompt_with_files(req.prompt, paths)}, *images]
        with self.submit_lock:
            previous = self.ledger.get(req.request_id) if req.request_id else None
            if isinstance(previous, AdapterError):
                raise AdapterError(previous.status, previous.code, str(previous))
            if previous is not None:
                return dict(previous)
            params = {}
            with self.state_lock:
                if req.thread_id and (current := self.active.get(req.thread_id)):
                    key = req.execution_policy, req.worktree_env
                    owner = self.conn if key == ("default", ()) else self._pool.get(key)
                    if req.room_mcp or current[0] is not owner:
                        raise AdapterError(409, "thread_busy", "Thread already has a turn on another connection")
                # The terminal revokes the capability immediately, but the CLI may still
                # be flushing its transcript. Never resume from the previous snapshot.
                if req.room_mcp and req.thread_id and not self.state_lock.wait_for(
                        lambda: all(c.room.thread != req.thread_id for c in self._rooms), self.timeout):
                    raise AdapterError(409, "thread_busy", "Previous Room process is still exiting")
            conn = None if req.room_mcp else self._connection(policy=req.execution_policy, worktree_env=req.worktree_env)
            if req.workspace_id is not None:
                for workspace in self.list_workspaces(_conn=conn):
                    if req.workspace_id in (workspace["id"], workspace["path"]):
                        params["cwd"] = workspace["path"]
                        break
                else:
                    raise AdapterError(400, "invalid_request", "Unknown workspace")
            if req.room_mcp:
                conn = self._open_room(req, params.setdefault("cwd", os.getcwd()))
            try:
                return self._submit_turn(req, inputs, params, conn)
            finally:
                if conn.room:
                    self._retire_idle(conn)

    def _open_room(self, req, cwd):
        exe = launch_executable(self.exe, self._explicit_exe)
        if self.closed or not exe:
            raise AdapterError(503, "offline", "Codex is not available")
        room = RoomLink(self._homes.prepare(req.room_mcp, cwd, req.thread_id))
        try:
            conn = RpcConnection.connect(exe, self.spawn, self._message, self._lost, self.timeout, room=room,
                                         policy=req.execution_policy, extra_env=req.worktree_env)
        except BaseException as exc:
            self._homes.release(room.process)
            if isinstance(exc, (ValueError, OSError, RuntimeError)):
                raise AdapterError(503, "offline", "Cannot start Room connection") from None
            raise
        with self.state_lock:
            if not self.closed and conn.alive:
                self._rooms.add(conn)
                return conn
        conn.close()
        self._homes.release(room.process)
        raise AdapterError(503, "disconnected", "Room connection lost")

    def _retire_idle(self, conn):
        with self.state_lock:
            if self.active.get(conn.room.thread) == (conn, conn.room.turn):
                return
        conn.close()

    def _submit_turn(self, req, inputs, params, conn):
        dispatched = False
        try:
            if conn.room:
                inputs, _ = conn.room.guard.message(inputs)
            if req.thread_id:
                thread = conn.call("thread/resume", dict(params, threadId=req.thread_id, excludeTurns=True))
            else:
                thread = conn.call("thread/start", params)
            tid = _receipt_field(thread, "thread", "id")
            if req.worktree_env and (cwd := params.get("cwd") or thread["thread"].get("cwd")):
                conn.worktree_root = Path(cwd)
            with self.state_lock:
                if conn.room and (tid in self.active or req.thread_id and tid != req.thread_id):
                    raise AdapterError(409, "thread_busy", "Conflicting Room thread")
                if conn.room:
                    row = self._summary(thread["thread"])
                    # Pin the transcript before dispatch: EOF can race the turn/start reply.
                    conn.room.thread = tid
            params = dict(params, threadId=tid, input=inputs)
            for key in ("model", "effort"):
                if (value := getattr(req, key)) is not None:
                    params[key] = value
            # Reserve the request ID before handing the write to the transport.
            # Any unexpected failure must leave a non-replayable record behind.
            if req.request_id:
                self.ledger.put(req.request_id, AdapterError(
                    503, "disconnected", "Codex turn receipt is uncertain"))
            dispatched = True
            reply = conn.call("turn/start", params)
            if conn.room and isinstance(reply, dict) and reply.get("accepted") is False:
                result = {"accepted": False, "status": "rejected", "thread_id": tid}
                if req.request_id:
                    self.ledger.put(req.request_id, result)
                return result
            turn = _receipt_field(reply, "turn", "id")
            status = _receipt_field(reply, "turn", "status", "inProgress")
            if conn.room and (reply.get("accepted", True) is not True or status not in ("inProgress", "running", "completed")
                              or reply["turn"].get("threadId", tid) != tid):
                raise AdapterError(502, "protocol_error", "Invalid Room turn status")
        except AdapterError as exc:
            if req.request_id and (dispatched or exc.code in UNCERTAIN):
                self.ledger.put(req.request_id, AdapterError(exc.status, exc.code, str(exc)))
            raise
        result = {"thread_id": tid, "turn_id": turn, "status": status}
        if req.request_id:
            self.ledger.put(req.request_id, result)
        with self.state_lock:
            if not self.closed:
                if conn.room:
                    early = conn.room.bind(turn)
                    previous = self._room_threads.get(tid, {}).get("messages", [])
                    row.update(running=True, messages=previous[-63:] + [{"role": "user", "text": inputs[0]["text"]}])
                    self._room_threads[tid] = row
                    self._room_threads.move_to_end(tid)
                else:
                    self._room_threads.pop(tid, None)
                self._started(conn, tid, turn)
                if conn.room:
                    try:
                        for msg in early:
                            self._room_message(conn, msg)
                        if status == "completed":
                            self._ended(conn, tid, turn, status, reply)
                    except (AdapterError, ValueError, TypeError, KeyError, AttributeError):
                        self._ended(conn, tid, turn, "failed", {"code": "protocol_error"})
                if not conn.alive and self.active.get(tid) == (conn, turn):
                    self._ended(conn, tid, turn, "failed", {"code": "disconnected"})
        return dict(result)

    def steer_or_stop(self, thread_id, action, text=""):
        if action not in ("steer", "stop") or (
            action == "steer" and (not isinstance(text, str) or not text.strip())
        ):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.state_lock:
            active = self.active.get(thread_id)
            self._invalidate()
        if not active or not active[0].alive:
            raise AdapterError(404, "not_found", "No active turn on this connection")
        conn, turn = active
        if action == "stop":
            try:
                return conn.call("turn/interrupt", {"threadId": thread_id, "turnId": turn})
            except AdapterError:
                if not conn.room:
                    raise
                return {"ok": True}  # This dedicated connection is being torn down.
            finally:
                if conn.room:
                    conn.close()
        if conn.room:
            text = conn.room.guard.final_text(text)
        return conn.call("turn/steer", {"threadId": thread_id, "expectedTurnId": turn,
                                       "input": [{"type": "text", "text": text}]})

    def _pending_approval(self, thread_id, request_id):
        entry = self.approvals.get(str(request_id))
        if not entry or entry[1] != thread_id or not entry[0].alive:
            raise AdapterError(404, "not_found", "No pending approval on this connection")
        return entry

    def get_pending_approval(self, thread_id, request_id):
        """Let the node check a prompt without an RPC or loading the thread history."""
        with self.state_lock:
            return deepcopy(self._pending_approval(thread_id, request_id)[3])

    def answer_approval(self, thread_id, request_id, decision):
        with self.state_lock:
            conn, _, wire_id, payload = self._pending_approval(thread_id, request_id)
            deny = decision in ("decline", "cancel")
            if not deny:
                require_reviewable(payload)
            if payload["method"] == "item/tool/requestUserInput":
                if deny:
                    questions = payload.get("questions")
                    if not isinstance(questions, list):
                        questions = []
                    decision = {q["id"]: {"answers": []} for q in questions
                                if isinstance(q, dict) and _wire_text(q.get("id"))}
                if not isinstance(decision, dict) or not all(
                    isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("answers"), list)
                    and all(isinstance(a, str) for a in v["answers"]) for k, v in decision.items()
                ):
                    raise AdapterError(400, "invalid_request", "Expected question IDs mapped to answers")
                result = {"answers": {k: {"answers": v["answers"]} for k, v in decision.items()}}
            else:
                if not isinstance(decision, str) or decision not in ("accept", "decline", "cancel"):
                    raise AdapterError(400, "invalid_request", "Expected accept, decline or cancel")
                result = {"decision": decision}
            del self.approvals[str(request_id)]
            self._invalidate()
        conn.send({"id": wire_id, "result": result})

    def _invalidate(self):
        self.pages.clear()
        self.generation += 1

    def _updated(self, tid):
        self._invalidate()
        self.events.publish("thread.updated", {"running": tid in self.active}, thread_id=tid)

    def _started(self, conn, tid, turn):
        if (conn.identity, tid, turn) not in self.finished and self.active.get(tid) != (conn, turn):
            self.active[tid] = (conn, turn)
            self.turn_items[tid] = Items(self.events, tid, turn)
            self.events.publish("turn.started", {"turn_id": turn}, thread_id=tid)
            self._updated(tid)

    def _ended(self, conn, tid, turn, status, payload):
        key = (conn.identity, tid, turn)
        if key in self.finished:
            return
        self.finished[key] = None
        if len(self.finished) > 512:
            self.finished.popitem(last=False)
        # Project any final-only items; don't relay raw tool inputs or outputs.
        native = payload.get("turn")
        remaining = None
        if isinstance(native, dict) and "items" in native:
            native = dict(native)
            remaining = native.pop("items")
            payload = dict(payload, turn=native)
        if self.active.get(tid) == (conn, turn):
            if conn.room:
                for msg in conn.room.flush(remaining):
                    self._dispatch(conn, msg)
                remaining = None
            del self.active[tid]
            items = self.turn_items.pop(tid)
            if isinstance(remaining, list):
                for item in remaining:
                    items.project(item)
            items.finish()
            if conn.room:
                row = self._room_threads[tid]
                text = conn.room.answer
                if not text and isinstance(payload.get("text"), str):
                    text = payload["text"]
                if text:
                    payload = dict(payload, text=text)
                if text or items.blocks:
                    row["messages"].append(conn.room.visible(items.reply(text)))
                row.update(running=False, preview=text[:240] or row["preview"])
                if len(self._room_threads) > 128:
                    for old in list(self._room_threads):
                        if old not in self.active and old != tid:
                            del self._room_threads[old]
                            break
        for req, entry in list(self.approvals.items()):
            if entry[:2] == (conn, tid) and entry[3].get("turnId") == turn:
                del self.approvals[req]
        if metrics := (_codex_usage(native) or _codex_usage(payload)):
            self.events.publish("turn.metrics", dict(metrics, turn_id=turn), thread_id=tid)
        kind = "turn.completed" if status == "completed" else "turn.failed"
        terminal = _bounded_payload(dict(payload, turn_id=turn, status=status), terminal=True)
        if kind == "turn.failed" and status not in ("cancelled", "canceled", "interrupted"):
            _enrich_quota_failure(terminal, payload)
        self.events.publish(kind, terminal, thread_id=tid)
        self._updated(tid)

    def _message(self, conn, msg):
        if "id" in msg and msg["method"] not in APPROVALS:
            conn.send({"id": msg["id"], "error": {"code": -32601, "message": "Method not supported"}})
            return
        with self.state_lock:
            if self.closed or not conn.alive:
                return
            if not conn.room:
                self._dispatch(conn, msg)
                return
            if conn.room.early is not None:
                conn.room.buffer(msg, _json_size(msg))
                return
            self._room_message(conn, msg)
        self._retire_idle(conn)

    def _room_message(self, conn, msg):
        if self.active.get(conn.room.thread) == (conn, conn.room.turn):
            for safe in conn.room.project(msg):
                self._dispatch(conn, safe)

    def _dispatch(self, conn, msg):
        method, p = msg["method"], msg.get("params") or {}
        tid = p.get("threadId") or (p.get("thread") or {}).get("id")
        if (tid is not None or "id" in msg) and not _wire_text(tid):
            raise ValueError("Invalid Codex thread ID")
        if "id" not in msg and method == "item/agentMessage/delta" and tid:
            for payload in _delta_payloads(p):
                if self.active.get(tid) == (conn, p.get("turnId")):
                    self.turn_items[tid].delta("text", p.get("itemId"), payload["delta"])
                if payload["delta"] or not conn.room:
                    self.events.publish("turn.delta", payload, thread_id=tid)
            return
        if "id" in msg:
            key = uuid4().hex
            payload = _approval_payload(dict(p, request_id=key, method=method))
            self.approvals[key] = (conn, tid, msg["id"], payload)
            self.events.publish("turn.approval_required", payload, thread_id=tid)
            self._updated(tid)
        elif method == "serverRequest/resolved":
            for key, entry in list(self.approvals.items()):
                if entry[:3] == (conn, tid, p.get("requestId")):
                    del self.approvals[key]
                    self._updated(tid)
        elif method == "turn/started" and tid:
            self._started(conn, tid, _receipt_field(p, "turn", "id"))
        elif method.startswith("item/") and self.active.get(tid) == (conn, p.get("turnId")):
            items = self.turn_items[tid]
            if method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
                items.delta("thinking", p.get("itemId"), p.get("delta"))
            elif method == "item/commandExecution/outputDelta":
                items.output(p.get("itemId"), p.get("delta"))
            elif method in ("item/started", "item/completed"):
                items.project(p.get("item"), started=method == "item/started")
        elif method == "turn/completed" and tid:
            turn = _receipt_field(p, "turn", "id")
            status = _receipt_field(p, "turn", "status")
            if tid not in self.active:
                self._started(conn, tid, turn)
            self._ended(conn, tid, turn, status, p)
        elif method == "error" and not p.get("willRetry"):
            if tid and _wire_text(p.get("turnId")):
                self._ended(conn, tid, p["turnId"], "failed", p)
            else:
                failed_payload = _bounded_payload(p)
                _enrich_quota_failure(failed_payload, p)
                self.events.publish("turn.failed", failed_payload, thread_id=tid)
        elif method == "thread/tokenUsage/updated" and tid:
            if metrics := _codex_usage(p):
                active = self.active.get(tid)
                turn = p.get("turnId") if _wire_text(p.get("turnId")) else (
                    active[1] if active and active[0] is conn else None)
                if turn:
                    self.events.publish("turn.metrics", dict(metrics, turn_id=turn), thread_id=tid)
        elif method.startswith("thread/") and tid:
            self._updated(tid)

    def _lost(self, conn, code):
        with self.state_lock:
            if self.conn is conn:
                self.conn = None
            for key, pooled in list(self._pool.items()):
                if pooled is conn:
                    del self._pool[key]
            if conn in self._rooms:
                self._rooms.remove(conn)
                self._homes.release(conn.room.process, conn.room.thread)
                self.state_lock.notify_all()
            if self.closed:
                return
            self._invalidate()
            for tid, (owner, turn) in list(self.active.items()):
                if owner is conn:
                    self._ended(conn, tid, turn, "failed", {"code": code})
            for key, entry in list(self.approvals.items()):
                if entry[0] is conn:
                    del self.approvals[key]

    def stream_events(self, *, since_seq=0):
        return self.events.stream(since_seq)

    def close(self):
        with self.connect_lock:
            with self.state_lock:
                if self.closed:
                    return
                self.closed = True
                connections = self._detach_connections() + list(self._rooms)
                self.active.clear()
                self.turn_items.clear()
                self.approvals.clear()
            for conn in connections:
                conn.close()
            self._homes.close()
            self.events.close()
