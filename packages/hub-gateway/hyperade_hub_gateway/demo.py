"""An offline, in-memory simulation. No CLI, filesystem, or network effects."""

import secrets
import time
from collections import deque
from copy import deepcopy
from pathlib import Path
from threading import RLock, Thread
from urllib.parse import parse_qs, quote, unquote, urlsplit

from hyperade_adapter_base import AdapterError, normalize_turn_request, utc_now
from hyperade_adapter_base.models import curated_models
from hyperade_adapter_base.workspaces import workspace_request
from hyperade_artifact_sandbox import response_headers
from hyperade_drop.protocol import DropError, clean_drop_name, validate_init, validate_session_id
from hyperade_git_diff.policy import relative_path
from hyperade_ops_dx.handoff import plan_cross_node_handoff
from hyperade_protocol import CHUNK_SIZE
from hyperade_protocol.extensions import extension_query

from .local import chunk_args, object_body
from .remote import MEDIA_LIMIT, PREFIX, reply

_APPROVAL_REASON = "Approve simulated action?"
_HTML = (b"<!doctype html><title>Demo report</title><h1>Release checklist</h1><p>Three simulated checks passed.</p>"
         b"<script>addEventListener('keydown', e => {"
         b"if (e.key === 'Escape' && !e.isComposing) parent.postMessage('preview:close', location.origin);"
         b"});</script>")
_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 90">'
        b'<rect width="240" height="90" fill="seagreen"/><text x="30" y="50" fill="white">Demo preview</text></svg>')
_GIT_CHANGES = (("app.py", "M", " ", "-status = 'draft'\n+status = 'ready'\n"),
                ("docs/status.txt", " ", "M", "-Pending\n+Ready for review\n"),
                ("notes.txt", "?", "?", "+Demo release checklist\n"))


class DemoAdapter:
    def __init__(self, node, adapter, publish):
        self.node, self.id, self.publish = node, adapter, publish
        self.capabilities = {"steer": True, "approvals": True, "media": True, "models": True, "workspaces": True}
        self.lock, self.active = RLock(), {}
        self.workspaces = {"sample-project": {"id": "sample-project", "name": "Sample project",
                                              "path": str(Path(Path.cwd().anchor) / "hyperade-demo" / "sample-project")}}
        self.threads = {
            key: {"id": key, "title": title, "workspace_id": "sample-project", "updated_at": utc_now(),
                  "messages": [{"role": "user", "text": prompt}, {"role": "assistant", "text": response}]}
            for key, title, prompt, response in (
                ("release-notes", "Prepare release notes", "Summarize the release.", "I drafted a checklist."),
                ("preview-review", "Review the dashboard", "What needs a second look?", "Check the labels on small screens."),
            )
        }

    def health(self):
        return {"adapter_id": self.id, "online": True, "steer_mode": "native"}

    def list_models(self):
        return curated_models(self.id)

    def list_workspaces(self):
        with self.lock:
            return deepcopy(list(self.workspaces.values()))

    def create_workspace(self, payload):
        name, parent_id, _ = workspace_request(payload)
        with self.lock:
            parent = self.workspaces.get(parent_id or "sample-project")
            if parent is None:
                raise AdapterError(400, "invalid_request", "No valid workspace parent")
            path = str(Path(parent["path"]) / name)
            if any(row["path"].casefold() == path.casefold() for row in self.workspaces.values()):
                raise AdapterError(409, "already_exists", "Workspace already exists")
            if len(self.workspaces) >= 128:
                raise AdapterError(409, "demo_limit", "Demo workspace limit reached")
            key = secrets.token_hex(10)
            self.workspaces[key] = {"id": key, "name": name, "path": path}
            return dict(self.workspaces[key], git_initialized=False)

    def list_threads(self, *, cursor=None, limit=40):
        with self.lock:
            start = int(cursor or 0)
            if start < 0 or limit < 1:
                raise ValueError("Invalid page")
            rows = [{k: v for k, v in row.items() if k not in ("messages", "artifacts")}
                    for row in reversed(self.threads.values())]
            end = start + limit
            return {"threads": rows[start:end], "next_cursor": str(end) if end < len(rows) else None,
                        "has_more": end < len(rows)}

    def get_thread(self, thread):
        with self.lock:
            if thread not in self.threads:
                raise AdapterError(404, "not_found", "Unknown demo thread")
            detail = deepcopy(self.threads[thread])
            active = self.active.get(thread)
            detail["running"] = active is not None
            req_id = active["approval"] if active else None
            detail["pending_approvals"] = [{"request_id": req_id, "reason": _APPROVAL_REASON}] if req_id else []
            return detail

    def _emit(self, thread, event_type, **payload):
        self.publish({"node_id": self.node, "adapter_id": self.id, "thread_id": thread, "type": event_type,
                          "ts": utc_now(), "payload": payload})

    def _complete(self, thread, text, status="completed"):
        active = self.active.pop(thread)
        text += f" Model: {active['model']}; effort: {active['effort']}."
        if active["files"]:
            text += " Attached files: " + ", ".join(active["files"]) + "."
        self.threads[thread]["messages"].append({"role": "assistant", "text": text})
        self._emit(thread, "turn.completed", status=status, text=text)

    def start_turn(self, req, files=()):
        with self.lock:
            thread = req.thread_id or secrets.token_hex(10)
            if req.thread_id:
                self.get_thread(thread)
            workspace = req.workspace_id or self.threads.get(thread, {}).get("workspace_id") or "sample-project"
            if workspace not in self.workspaces:
                raise AdapterError(400, "invalid_request", "Unknown demo workspace")
            if thread in self.active or len(self.active) >= 8 or (not req.thread_id and len(self.threads) >= 128):
                raise AdapterError(409, "demo_limit", "Demo thread is busy or capacity reached")
            row = self.threads.setdefault(thread, {"id": thread, "title": req.prompt[:80],
                                                       "workspace_id": workspace, "messages": []})
            row["updated_at"] = utc_now()
            del row["messages"][:-38]
            row["messages"].append({"role": "user", "text": req.prompt[:4000]})
            turn = secrets.token_hex(10)
            catalog = self.list_models()
            model = req.model or catalog["default_model"]
            effort = req.effort or catalog["default_effort"]
            active = self.active[thread] = {"turn": turn, "approval": None, "model": model, "effort": effort,
                                           "files": files}
            self._emit(thread, "turn.started", turn_id=turn, model=model, effort=effort)
            Thread(target=self._run, args=(thread, active, req.prompt), daemon=True).start()
            return {"thread_id": thread, "turn_id": turn, "status": "started", "model": model, "effort": effort}

    def _run(self, thread, active, prompt):
        for text in ("Checking the sample project. ", "Preparing a sandboxed preview."):
            time.sleep(0.06)
            with self.lock:
                if self.active.get(thread) is not active:
                    return
                self._emit(thread, "turn.delta", text=text)
        with self.lock:
            if self.active.get(thread) is not active:
                return
            artifacts = self.threads[thread].setdefault("artifacts", [])
            for kind, mark in (("html", "1"), ("img", "2")):
                url = f"/api/nodes/{self.node}/artifacts/{kind}/{self.node}_{mark * 32}"
                if not any(item["url"] == url for item in artifacts):
                    artifacts.append({"kind": kind, "url": url})
                self._emit(thread, "turn.artifact", kind=kind, url=url)
            if "approval" in prompt.lower() or "approve" in prompt.lower():
                active["approval"] = request_id = secrets.token_hex(10)
                self._emit(thread, "turn.approval_required", request_id=request_id,
                           reason=_APPROVAL_REASON, text=_APPROVAL_REASON)
            else:
                self._complete(thread, "Demo preview is ready.")

    def steer_or_stop(self, thread, action, text):
        if action not in ("steer", "stop") or (action == "steer" and (not isinstance(text, str) or not text.strip())):
            raise AdapterError(400, "invalid_request", "Expected stop or steer with text")
        with self.lock:
            if thread not in self.active:
                raise AdapterError(404, "not_found", "No active demo turn")
            if action == "stop":
                self._complete(thread, "Stopped in the demo.", "stopped")
            else:
                self._emit(thread, "turn.delta", text="Steered: " + text[:4000])
            return {"ok": True}

    def answer_approval(self, thread, request_id, decision):
        if isinstance(decision, dict) and "approved" in decision:
            if type(decision["approved"]) is not bool:
                raise ValueError("Expected approved boolean")
            decision = "accept" if decision["approved"] else "decline"
        with self.lock:
            if self.active.get(thread, {}).get("approval") != request_id:
                raise AdapterError(404, "not_found", "Unknown approval")
            if decision == "cancel":
                self._complete(thread, "Simulated action cancelled.", "stopped")
            elif isinstance(decision, dict):
                self._complete(thread, "Simulated answers received.")
            elif decision in ("accept", "decline"):
                self._complete(thread, "Simulated action approved." if decision == "accept" else "Simulated action declined.")
            else:
                raise ValueError("Invalid approval decision")
            return {"ok": True}

    def _git(self, operation, query):
        args = extension_query(query)
        workspace_id = args.get("workspace_id")
        allowed = {"workspace_id"} if operation == "summary" else {"workspace_id", "scope", "path", "include_untracked"}
        if not workspace_id or args.keys() - allowed:
            raise AdapterError(400, "invalid_request", "Invalid Git query")
        scope, untracked = args.get("scope", "all"), args.get("include_untracked", "0")
        if scope not in ("all", "staged", "unstaged") or untracked not in ("0", "1"):
            raise AdapterError(400, "invalid_request", "Invalid Git diff options")
        with self.lock:
            row = self.workspaces.get(workspace_id)
        if row is None:
            raise AdapterError(404, "not_found", "Workspace not found")
        repo = workspace_id == "sample-project"
        changes = _GIT_CHANGES if repo else ()
        base = dict(git_available=True, is_git_repo=repo, workspace_id=workspace_id, truncated=False)
        if operation == "summary":
            counts = dict.fromkeys(("staged", "unstaged", "untracked"), int(repo)) | {"conflicted": 0}
            return dict(base, workspace_name=row["name"], branch="main" if repo else None,
                        head="0123456789abcdef" * 2 + "01234567" if repo else None,
                        unborn=False, dirty=repo, counts=counts,
                        files=[dict(path=path, orig_path=None, index_status=x, worktree_status=y, redacted=False)
                               for path, x, y, _ in changes])
        selected = relative_path(args["path"]) if args.get("path") else None
        files = []
        for path, x, y, patch in changes:
            if selected is not None and selected != path:
                continue
            is_untracked = x == "?"
            if is_untracked:
                if scope == "staged" or (selected is None and untracked != "1"):
                    continue
            elif (scope == "staged" and x == " ") or (scope == "unstaged" and y == " "):
                continue
            before, hunk = ("/dev/null", "-0,0") if is_untracked else (f"a/{path}", "-1")
            diff = f"diff --git a/{path} b/{path}\n--- {before}\n+++ b/{path}\n@@ {hunk} +1 @@\n{patch}"
            files.append(dict(path=path, orig_path=None, diff=diff, additions=1, deletions=int(not is_untracked),
                              binary=False, truncated=False, redacted=False, untracked=is_untracked))
        return dict(base, scope=scope, files=files, diff="".join(row["diff"] for row in files),
                    additions=len(files), deletions=sum(row["deletions"] for row in files), binary=False, redacted=False)

    def request(self, method, parts, query, body, media=None):
        match method, parts:
            case "GET", ["health"]:
                return dict(self.health(), capabilities=self.capabilities)
            case "GET", ["workspaces"]:
                return self.list_workspaces()
            case "GET", ["worktrees"]:
                args = extension_query(query)
                if args.keys() != {"workspace_id"} or not args["workspace_id"]:
                    raise ValueError("Expected workspace_id")
                if args["workspace_id"] not in self.workspaces:
                    raise AdapterError(404, "not_found", "Unknown workspace")
                return []
            case "GET", ["git", ("summary" | "diff") as operation]:
                return self._git(operation, query)
            case "POST", ["workspaces"] if not query:
                return self.create_workspace(object_body(body))
            case "GET", ["models"] if not query:
                return self.list_models()
            case "GET", ["threads"]:
                args = parse_qs(query, max_num_fields=4)
                return self.list_threads(cursor=args.get("cursor", [None])[0],
                                         limit=min(100, int(args.get("limit", ["40"])[0])))
            case "GET", ["threads", thread]:
                return self.get_thread(thread)
            case "POST", ["turns"]:
                req = normalize_turn_request(object_body(body))
                if req.attachments:
                    raise AdapterError(400, "invalid_request", "Use media_ids instead of client attachments")
                if req.media_ids and media is None:
                    raise AdapterError(404, "media_not_found", "Uploaded media not found")
                return self.start_turn(req, media(req.media_ids) if req.media_ids else ())
            case "POST", ["threads", thread, ("steer" | "stop") as action]:
                text = object_body(body or b"{}").get("text", "")
                if not isinstance(text, str):
                    raise ValueError("Expected steering text")
                return self.steer_or_stop(thread, action, text)
            case "POST", ["threads", thread, "approve"]:
                req = object_body(body)
                if req.keys() != {"request_id", "decision"} or not isinstance(req["request_id"], str):
                    raise ValueError("Expected request_id and decision")
                return self.answer_approval(thread, req["request_id"], req["decision"])
        raise AdapterError(404, "not_found", "Unknown route")


class DemoNode:
    def __init__(self, node_id, name, publish):
        self.node_id, self.name = node_id, name
        self.adapters = {key: DemoAdapter(node_id, key, publish) for key in ("codex", "agy-acp", "claude-code")}
        self.uploads, self.recent, self.lock = {}, deque(maxlen=25), RLock()
        self.media = {}

    def _media_names(self, ids):
        with self.lock:
            try:
                return tuple(self.media[key][0] for key in ids)
            except KeyError as exc:
                raise AdapterError(404, "media_not_found", "Uploaded media not found") from exc

    def _save_media(self, name, size):
        key = secrets.token_hex(16)
        with self.lock:
            if len(self.media) >= 64:
                self.media.pop(next(iter(self.media)))
            self.media[key] = name, size
        return {"media_id": key, "name": name, "size": size, "demo": True}

    def request(self, method, target, headers, body):
        url = urlsplit(target)
        parts = [unquote(p) for p in url.path[len(PREFIX) + 1:].split("/")]
        match method, parts:
            case _, ["agents", adapter, *rest] if adapter in self.adapters:
                result = self.adapters[adapter].request(method, rest, url.query, body, self._media_names)
                return reply(result, 201 if method == "POST" and rest == ["workspaces"] else 200)
            case "GET", ["artifacts", kind, cap]:
                if kind == "html" and cap == self.node_id + "_" + "1" * 32:
                    return 200, response_headers(kind, "text/html; charset=utf-8", "inline"), _HTML
                if kind == "img" and cap == self.node_id + "_" + "2" * 32:
                    return 200, response_headers(kind, "image/svg+xml", "inline"), _SVG
            case "POST", ["media"] if not url.query:
                if headers.get("Content-Type", "").lower() != "application/octet-stream":
                    raise DropError(415, "Expected application/octet-stream")
                if not isinstance(body, bytes) or len(body) > MEDIA_LIMIT:
                    raise DropError(413, "Media exceeds size limit")
                raw_name = headers.get("X-HyperADE-Media-Name")
                if not isinstance(raw_name, str):
                    raise DropError(400, "Missing media filename")
                try:
                    decoded_name = unquote(raw_name, errors="strict")
                except UnicodeDecodeError as exc:
                    raise DropError(400, "Invalid media filename encoding") from exc
                return reply(self._save_media(clean_drop_name(decoded_name), len(body)), 201)
            case _, ["drop", action] if action not in ("status", "read", "handoff") or not url.query:
                return self._drop(method, action, headers, body)
        return reply({"error": "not_found"}, 404)

    def _drop(self, method, action, headers, body):
        with self.lock:
            now = time.monotonic()
            self.uploads = {k: v for k, v in self.uploads.items() if now - v[3] < 120}
            if method == "GET" and action == "recent":
                return reply({"files": list(self.recent), "truncated": False})
            if method == "POST" and action in ("read", "handoff"):
                payload = object_body(body)
                if payload.keys() != {"filename"}:
                    raise DropError(400, "Expected filename")
                name = plan_cross_node_handoff(self.node_id, self.node_id, payload["filename"], 0)["filename"]
                item = next((row for row in self.recent if row["name"] == name), None)
                if item is None:
                    return reply({"error": "not_found"}, 404)
                if item["size"] > MEDIA_LIMIT:
                    raise DropError(413, "Drop file exceeds media size limit")
                mime = "application/octet-stream"
                if action == "handoff":
                    return reply(dict(self._save_media(name, item["size"]), mime=mime, source_drop_name=name), 201)
                return 200, {"Content-Type": mime, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                             "X-HyperADE-Media-Name": quote(name, safe=""), "X-HyperADE-Media-Mime": mime}, bytes(item["size"])
            if method == "POST" and action == "init":
                if len(self.uploads) >= 32:
                    return reply({"error": "too_many_uploads"}, 429)
                name, size = validate_init(object_body(body))
                sid = secrets.token_hex(16)
                self.uploads[sid] = name, size, 0, now
                return reply({"node_id": self.node_id, "session_id": sid, "name": name, "size": size, "chunk_size": CHUNK_SIZE}, 201)
            if method == "POST" and action == "chunk":
                sid, offset, length = chunk_args(headers)
                name, size, received, _ = self.uploads.get(sid, ("", 0, -1, 0))
                if offset != received or offset + length > size:
                    return reply({"error": "invalid_offset"}, 409)
                left = length
                while left:
                    left -= len(body.read(left))
                received += length
                self.uploads[sid] = name, size, received, now
                return reply({"ok": True, "session_id": sid, "received": received, "size": size})
            if method == "POST" and action in ("cancel", "finish", "status"):
                sid = validate_session_id(object_body(body))
                if action == "cancel":
                    self.uploads.pop(sid, None)
                    return reply({"ok": True})
                name, size, received, _ = self.uploads.get(sid, ("", 0, -1, 0))
                if action == "status":
                    if received < 0:
                        return reply({"error": "not_found"}, 404)
                    self.uploads[sid] = name, size, received, now
                    return reply(dict(ok=True, session_id=sid, node_id=self.node_id, name=name,
                                      size=size, received=received, chunk_size=CHUNK_SIZE, busy=False))
                if received != size:
                    return reply({"error": "incomplete"}, 409)
                del self.uploads[sid]
                item = {"ok": True, "node_id": self.node_id, "name": name, "size": size, "saved_at": time.time()}
                self.recent.appendleft(item)
                return reply(item, 201)
        return reply({"error": "not_found"}, 404)
