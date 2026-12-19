"""One private app-server for one accepted (thread, turn), never the resident connection."""

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.text_stream import TextPrefix

from ._projection import _reasoning

_DELTAS = {
    "item/agentMessage/delta": "text",
    "item/reasoning/summaryTextDelta": "thinking",
    "item/reasoning/textDelta": "thinking",
    "item/commandExecution/outputDelta": "output",
}


class RoomLink:
    def __init__(self, process):
        self.process, self.guard = process, process.guard
        self.early, self.budget = [], 8 << 20
        self.thread = self.turn = None
        self.prefixes, self.answer = {}, []

    def buffer(self, msg, size):
        self.budget -= size
        if len(self.early) >= 1024 or self.budget < 0:
            raise ValueError("Too many pre-receipt notifications")
        self.early.append(msg)

    def turn_fields(self, params):
        """Only _ended consumes native items. Don't clip fragments as standalone fields."""
        turn = params.get("turn") if isinstance(params, dict) else None
        if not isinstance(turn, dict) or "items" not in turn:
            return self.guard.message(params)[0]
        turn = dict(turn)
        items = turn.pop("items")
        fields, _ = self.guard.message(dict(params, turn=turn))
        fields["turn"]["items"] = items
        return fields

    def _event(self, method, **params):
        return dict(method=method, params=dict(threadId=self.thread, turnId=self.turn, **params))

    def _content(self, kind=None, key=None, text="", *, final=False):
        # Native snapshots may complete an item whose deltas ended mid-word or mid-secret.
        if kind:
            if not isinstance(text, str) or not text:
                return
            if key is not None:
                identity = kind, key
                if identity not in self.prefixes:
                    self.prefixes[identity] = TextPrefix()
                text = self.prefixes[identity].take(text, snapshot=final)
                if not text:
                    return
        for (block, owner), piece in self.guard.content(kind, key, text):
            if block == "text":
                self.answer.append(piece)
                method = "item/agentMessage/delta"
            else:
                method = "item/reasoning/textDelta"
            yield self._event(method, itemId=owner, delta=piece)

    def _item(self, item, *, started=False):
        if not isinstance(item, dict):
            return
        kind, key = item.get("type"), item.get("id")
        if key is not None and not isinstance(key, str):
            return
        if kind in ("agentMessage", "reasoning"):
            if not started:
                self.guard.message({"itemId": key})
                if kind == "agentMessage":
                    yield from self._content("text", key, item.get("text"), final=True)
                else:
                    text = _reasoning(item.get("summary") or item.get("content"))
                    yield from self._content("thinking", key, text, final=True)
            return
        if kind in ("commandExecution", "mcpToolCall", "dynamicToolCall", "fileChange"):
            yield from self._content()
        if not started:
            for (_, owner), piece in self.guard.finish((("output", key),)):
                yield self._event("item/commandExecution/outputDelta", itemId=owner, delta=piece)
        yield self._event("item/started" if started else "item/completed", item=self.guard.message(item)[0])

    def project(self, msg):
        """Scope before folding deltas: resume notifications may describe older turns."""
        method, params = msg["method"], msg.get("params") or {}
        if params.get("threadId") != self.thread:
            return
        native = params.get("turn") or {}
        if (params.get("turnId", self.turn) != self.turn or native.get("id", self.turn) != self.turn
                or method.startswith("item/") and "turnId" not in params):
            return
        if method in _DELTAS and "id" not in msg:
            delta = params.get("delta")
            item = params.get("itemId")
            if not isinstance(delta, str) or item is not None and not isinstance(item, str):
                raise ValueError("Malformed Room delta")
            # No opaque native fields on public text events.
            self.guard.message({"itemId": item})
            kind = _DELTAS[method]
            if kind == "output":
                yield self._event(method, itemId=item, delta=self.guard.feed((kind, item), delta))
            else:
                yield from self._content(kind, item, delta)
            return
        if "id" not in msg and method in ("item/started", "item/completed"):
            yield from self._item(params.get("item"), started=method == "item/started")
            return
        if "id" not in msg and method == "turn/completed":
            yield dict(method=method, params=self.turn_fields(params))
            return
        msg, changed = self.guard.message(msg)
        if method == "error":
            msg["params"].setdefault("turnId", self.turn)
        if changed and "id" in msg:
            msg["params"].update(filtered=True, has_secret=True)
        yield msg

    def flush(self, remaining):
        if isinstance(remaining, list):
            for item in remaining:
                try:
                    yield from self._item(item)
                except AdapterError:
                    # Unsafe optional items cannot swallow a validated terminal.
                    continue
        self.prefixes.clear()
        yield from self._content()

    def bind(self, turn):
        self.turn = turn
        buffered, self.early = self.early, None
        return buffered
