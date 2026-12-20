"""One private app-server for one accepted (thread, turn), never the resident connection."""

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.text_stream import OrderedContent

from ._projection import _reasoning, visible_action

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
        self.source, self._parts, self.answer = OrderedContent(), [], ""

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

    def visible(self, value):
        # TurnBlocks can split a single channel at a tool. Project its visible
        # fragments together, but never across messages or into reasoning.
        channels = ([(b, "text") for b in message.get("blocks", ()) if b["kind"] == kind]
                    for message in value.get("messages", (value,)) for kind in ("text", "thinking"))
        return self.guard.message(value, channels=channels)[0]

    def _content(self, updates, *, final=False):
        for kind, key, value in self.guard.ordered(updates, final=final):
            if kind == "item":
                yield value
            elif kind == "text":
                self._parts.append(value)
                yield self._event("item/agentMessage/delta", itemId=key, delta=value)
            elif kind == "thinking":
                yield self._event("item/reasoning/textDelta", itemId=key, delta=value)

    def _part(self, kind, key, text, *, snapshot=False):
        if isinstance(text, str) and (text or key is not None):
            updates = (self.source.event(kind, key, text) if key is None else
                       self.source.part(kind, key, text, snapshot=snapshot,
                                        release_empty=snapshot and kind == "thinking" and not text))
            yield from self._content(updates)

    def _item(self, item, *, started=False):
        if not isinstance(item, dict):
            return
        kind, key = item.get("type"), item.get("id")
        if key is not None and not isinstance(key, str):
            return
        if kind in ("agentMessage", "reasoning"):
            self.guard.message({"itemId": key})
            block = "text" if kind == "agentMessage" else "thinking"
            text = item.get("text") if block == "text" else _reasoning(item.get("summary") or item.get("content"))
            yield from self._part(block, key, "" if started or text is None else text, snapshot=not started)
            return block, key
        safe = self.guard.message(item)[0]
        if not started:
            for (_, owner), piece in self.guard.finish((("output", key),)):
                yield self._event("item/commandExecution/outputDelta", itemId=owner, delta=piece)
        if not visible_action(safe, started):
            return
        event = self._event("item/started" if started else "item/completed", item=safe)
        yield from self._content(self.source.event("item", key, event))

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
                yield from self._part(kind, item, delta)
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
        order, snapshot = [], []
        if isinstance(remaining, list):
            for item in remaining:
                try:
                    identity = yield from self._item(item)
                except AdapterError:
                    # Unsafe optional items cannot swallow a validated terminal.
                    continue
                if identity:
                    order.append(identity)
                    if identity[0] == "text" and isinstance(text := item.get("text"), str) and text:
                        snapshot.append(text)
        yield from self._content(self.source.boundary(order), final=True)
        # The wire is append-only, but the final answer is an independent
        # ordered projection, not a replay of native arrival order.
        self.answer = self.guard.final_text("".join(snapshot or self._parts))
        for (kind, key), piece in self.guard.finish():
            if kind == "output":
                yield self._event("item/commandExecution/outputDelta", itemId=key, delta=piece)

    def bind(self, turn):
        self.turn = turn
        buffered, self.early = self.early, None
        return buffered
