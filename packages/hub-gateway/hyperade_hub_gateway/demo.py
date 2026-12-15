"""An offline, in-memory simulation. No CLI, filesystem, or network effects."""

import secrets
import time
from collections import deque
from copy import deepcopy
from threading import RLock, Thread
from urllib.parse import parse_qs, unquote, urlsplit

from hyperade_adapter_base import AdapterError, normalize_turn_request, utc_now
from hyperade_artifact_sandbox import response_headers
from hyperade_drop.protocol import validate_init, validate_session_id
from hyperade_protocol import ADAPTER_IDS, CHUNK_SIZE

from .local import chunk_args, object_body
from .remote import PREFIX, reply

_HTML = b"<!doctype html><title>Demo report</title><h1>Release checklist</h1><p>Three simulated checks passed.</p>"
_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 90">'
        b'<rect width="240" height="90" fill="seagreen"/><text x="30" y="50" fill="white">Demo preview</text></svg>')


class DemoAdapter:
    def __init__(self, node, adapter, publish):
        self.node, self.id, self.publish = node, adapter, publish
        self.capabilities = {"steer": True, "approvals": True, "media": True, "models": False, "workspaces": True}
        self.lock, self.active = RLock(), {}
        self.threads = {
            key: {"id": key, "title": title, "workspace_id": "sample-project", "updated_at": utc_now(),
                  "messages": [{"role": "user", "text": prompt}, {"role": "assistant", "text": response}]}
            for key, title, prompt, response in (
                ("release-notes", "Prepare release notes", "Summarize the release.", "I drafted a checklist."),
                ("preview-review", "Review the dashboard", "What needs a second look?", "Check the labels on small screens."),
            )
        }

    def health(self):
        return {"adapter_id": self.id, "online": True}

    def list_workspaces(self):
        return [{"id": "sample-project", "name": "Sample project"}]

    def list_threads(self, *, cursor=None, limit=40):
        with self.lock:
            start = int(cursor or 0)
            if start < 0 or limit < 1:
                raise ValueError("Invalid page")
            rows = [{k: v for k, v in row.items() if k != "messages"} for row in reversed(self.threads.values())]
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
            detail["pending_approvals"] = [{"request_id": req_id, "reason": "Approve simulated action?"}] if req_id else []
            return detail

    def _emit(self, thread, event_type, **payload):
        self.publish({"node_id": self.node, "adapter_id": self.id, "thread_id": thread, "type": event_type,
                          "ts": utc_now(), "payload": payload})

    def _complete(self, thread, text, status="completed"):
        self.active.pop(thread, None)
        self.threads[thread]["messages"].append({"role": "assistant", "text": text})
        self._emit(thread, "turn.completed", status=status, text=text)

    def start_turn(self, req):
        with self.lock:
            thread = req.thread_id or secrets.token_hex(10)
            if req.thread_id:
                self.get_thread(thread)
            if thread in self.active or len(self.active) >= 8 or (not req.thread_id and len(self.threads) >= 128):
                raise AdapterError(409, "demo_limit", "Demo thread is busy or capacity reached")
            row = self.threads.setdefault(thread, {"id": thread, "title": req.prompt[:80],
                                                       "workspace_id": "sample-project", "messages": []})
            row["updated_at"] = utc_now()
            del row["messages"][:-38]
            row["messages"].append({"role": "user", "text": req.prompt[:4000]})
            turn = secrets.token_hex(10)
            active = self.active[thread] = {"turn": turn, "approval": None}
            self._emit(thread, "turn.started", turn_id=turn)
            Thread(target=self._run, args=(thread, active, req.prompt), daemon=True).start()
            return {"thread_id": thread, "turn_id": turn, "status": "started"}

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
            for kind, mark in (("html", "1"), ("img", "2")):
                url = f"/api/nodes/{self.node}/artifacts/{kind}/{self.node}_{mark * 32}"
                self._emit(thread, "turn.artifact", kind=kind, url=url)
            if "approval" in prompt.lower() or "approve" in prompt.lower():
                active["approval"] = request_id = secrets.token_hex(10)
                self._emit(thread, "turn.approval_required", request_id=request_id, text="Approve simulated action?")
            else:
                self._complete(thread, "Demo preview is ready.")

    def steer_or_stop(self, thread, action, text):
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

    def request(self, method, parts, query, body):
        match method, parts:
            case "GET", ["health"]:
                return dict(self.health(), capabilities=self.capabilities)
            case "GET", ["workspaces"]:
                return self.list_workspaces()
            case "GET", ["threads"]:
                args = parse_qs(query, max_num_fields=4)
                return self.list_threads(cursor=args.get("cursor", [None])[0],
                                         limit=min(100, int(args.get("limit", ["40"])[0])))
            case "GET", ["threads", thread]:
                return self.get_thread(thread)
            case "POST", ["turns"]:
                return self.start_turn(normalize_turn_request(object_body(body)))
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
        self.adapters = {key: DemoAdapter(node_id, key, publish) for key in ADAPTER_IDS}
        self.uploads, self.recent, self.lock = {}, deque(maxlen=25), RLock()

    def request(self, method, target, headers, body):
        url = urlsplit(target)
        parts = [unquote(p) for p in url.path[len(PREFIX) + 1:].split("/")]
        match method, parts:
            case _, ["agents", adapter, *rest] if adapter in self.adapters:
                return reply(self.adapters[adapter].request(method, rest, url.query, body))
            case "GET", ["artifacts", kind, cap]:
                if kind == "html" and cap == self.node_id + "_" + "1" * 32:
                    return 200, response_headers(kind, "text/html; charset=utf-8", "inline"), _HTML
                if kind == "img" and cap == self.node_id + "_" + "2" * 32:
                    return 200, response_headers(kind, "image/svg+xml", "inline"), _SVG
            case "POST", ["media"]:
                return reply({"media_id": secrets.token_hex(16), "demo": True}, 201)
            case _, ["drop", action]:
                return self._drop(method, action, headers, body)
        return reply({"error": "not_found"}, 404)

    def _drop(self, method, action, headers, body):
        with self.lock:
            now = time.monotonic()
            self.uploads = {k: v for k, v in self.uploads.items() if now - v[3] < 120}
            if method == "GET" and action == "recent":
                return reply({"files": list(self.recent), "truncated": False})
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
            if method == "POST" and action in ("cancel", "finish"):
                sid = validate_session_id(object_body(body))
                if action == "cancel":
                    self.uploads.pop(sid, None)
                    return reply({"ok": True})
                name, size, received, _ = self.uploads.get(sid, ("", 0, -1, 0))
                if received != size:
                    return reply({"error": "incomplete"}, 409)
                del self.uploads[sid]
                item = {"ok": True, "node_id": self.node_id, "name": name, "size": size, "saved_at": time.time()}
                self.recent.appendleft(item)
                return reply(item, 201)
        return reply({"error": "not_found"}, 404)
