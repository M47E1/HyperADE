"""Codex app-server items, shared by streaming notifications and thread/turns/list."""

from collections import Counter

from hyperade_adapter_base.blocks import MAX_BLOCKS_BYTES, TurnBlocks, output_text

_TOOLS = ("commandExecution", "mcpToolCall", "dynamicToolCall")
_FAILED = ("aborted", "failed", "interrupted", "cancelled", "canceled")


def _unfinished(row):
    # Never forward a native error object or arbitrary status text to history.
    for status in (row.get("turn_status"), row.get("status")):
        if isinstance(status, dict):
            status = status.get("type")
        if status in _FAILED or status == "inProgress":
            return status
    if row.get("error"):
        return "failed"
    return next((key for key in _FAILED if row.get(key) is True), None)


def visible_action(item, started):
    """Only events which can add a tool/file block break a visible text run."""
    if item.get("type") in _TOOLS:
        return isinstance(item.get("id"), str) and bool(item["id"])
    return (not started and item.get("type") == "fileChange" and item.get("status") == "completed"
            and isinstance(item.get("changes"), list) and bool(item["changes"]))


def _reasoning(parts):
    if isinstance(parts, list):
        return "\n".join(part for part in parts if isinstance(part, str))
    return parts


def _history_channels(items):
    # Native adjacency is not visibility. Preserve the two output channels
    # through skipped items and tool upserts, without moving tool positions.
    channels = {"agentMessage": [], "reasoning": []}

    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "userMessage":
            yield from channels.values()
            channels = {"agentMessage": [], "reasoning": []}
        elif kind in ("agentMessage", "reasoning"):
            field, text = "text", item.get("text")
            if kind == "reasoning":
                # Select the source once. An entirely masked continuation must
                # not reactivate a second, unprojected fallback field.
                field = "summary"
                content = item.pop("content", None)
                text = _reasoning(item.get(field) or content)
            if isinstance(text, str):
                item[field] = text
                channels[kind].append((item, field))
    yield from channels.values()


def room_history_channels(method, result):
    """Prepare the owned RPC reply for string projection, before TurnBlocks' byte caps."""
    if not isinstance(result, dict):
        return
    if method == "thread/turns/list":
        turns = result.get("data")
    elif method == "thread/read" and isinstance(result.get("thread"), dict):
        turns = result["thread"].get("turns")
    else:
        return
    if isinstance(turns, list):
        for turn in turns:
            if isinstance(turn, dict) and isinstance(turn.get("items"), list):
                yield from _history_channels(turn["items"])


def _change(blocks, change):
    kind = change.get("kind")
    detail = kind if isinstance(kind, dict) else {"type": kind}
    moved = detail.get("move_path") or detail.get("movePath")
    status = {"add": "A", "delete": "D", "rename": "R"}.get(detail.get("type"), "M")
    blocks.file(moved or change.get("path"), "R" if moved else status,
                additions=change.get("additions"), deletions=change.get("deletions"))


class Items:
    def __init__(self, *stream, turn_status=None):
        self.blocks = TurnBlocks(*stream)
        self.turn_status = turn_status
        self.streamed = set()
        self.completed = set()
        self.outputs = {}

    def delta(self, kind, key, text):
        self.streamed.add((kind, key))
        self.blocks.text(text, kind)

    def output(self, key, delta):
        # Credentials can span chunks. Publish only the redacted, assembled result.
        if isinstance(key, str) and isinstance(delta, str):
            prefix = self.outputs.setdefault(key, bytearray())
            room = MAX_BLOCKS_BYTES + 1 - len(prefix)
            if room > 0:
                prefix.extend(delta[:room].encode()[:room])

    def finish(self):
        # A command with no completion still owns its buffered output. It
        # cannot be marked successful just because the enclosing turn ended.
        for key in list(self.outputs):
            self.project(dict(type="commandExecution", id=key, status="failed"))
        self.blocks.finish()

    def project(self, item, *, started=False):
        # A malformed optional item must not swallow the terminal event or later history.
        try:
            self.item(item, started=started)
        except Exception:
            return

    def item(self, item, *, started=False):
        if not isinstance(item, dict):
            return
        kind, key = item.get("type"), item.get("id")
        if not started and kind == "agentMessage" and self.turn_status is None:
            if (status := _unfinished(item)) in _FAILED:
                self.turn_status = status
        if key and not started and item.get("status") != "inProgress":
            if key in self.completed:
                return
            self.completed.add(key)
        if kind in _TOOLS:
            failed = (item.get("status") in (*_FAILED, "declined") or item.get("exitCode")
                      or item.get("error") or item.get("success") is False)
            status = "running" if started or item.get("status") == "inProgress" else "error" if failed else "ok"
            partial = None if started else self.outputs.pop(key, None)
            output = item.get("aggregatedOutput")
            truncated = False
            if not output and partial:
                # The raw buffer has a separate hard limit. Never expose an
                # unfinished credential on its last line. TurnBlocks redacts
                # the assembled output before applying the 64 KiB wire cap.
                truncated = len(partial) > MAX_BLOCKS_BYTES
                if truncated:
                    partial = partial.rpartition(b"\n")[0]
                output = partial.decode(errors="ignore")
            if output is None:
                result = item.get("result")
                output = item.get("contentItems") or (result.get("content") if isinstance(result, dict) else result)
            summary = item.get("command") or item.get("summary") or item.get("server")
            self.blocks.tool(key, item.get("tool") or kind, status, summary=summary,
                             output=output_text(output), duration_ms=item.get("durationMs"), truncated=truncated)
        elif not started and kind == "fileChange" and item.get("status") == "completed":
            for change in item.get("changes", []):
                _change(self.blocks, change)
        elif not started and kind in ("reasoning", "agentMessage"):
            block = "text" if kind == "agentMessage" else "thinking"
            if (block, key) not in self.streamed and (block, None) not in self.streamed:
                text = item.get("text") if block == "text" else _reasoning(item.get("summary") or item.get("content"))
                self.blocks.text(text, block)

    def reply(self, text=""):
        message = self.blocks.message(text)
        if self.turn_status:
            message["turn_status"] = self.turn_status
        if not text:
            counts = Counter(b["kind"] for b in message["blocks"])
            message["text"] = " · ".join(f"{kind.replace('_', ' ')} × {count}" for kind, count in counts.items())
        return message


def messages(turn, *, room=False):
    # A single native turn can yield several assistant rows, including tool-only tails.
    native = turn.get("items", [])
    status = _unfinished(turn)
    if not status and isinstance(native, (list, tuple)):
        # A terminal agent item may be empty and never yield a row itself.
        status = next((s for item in native if isinstance(item, dict) and item.get("type") == "agentMessage"
                       and (s := _unfinished(item)) in _FAILED), None)
    items, answer = Items(turn_status=status), []
    for item in native:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "userMessage":
            if items.blocks or answer:
                yield items.reply("".join(answer))
                items, answer = Items(turn_status=status), []
            text = "\n".join(part["text"] for part in item["content"] if part["type"] == "text")
            yield {"role": "user", "text": text}
        else:
            items.project(item)
            if item.get("type") == "agentMessage":
                if room:
                    if isinstance(text := item.get("text"), str) and text:
                        answer.append(text)
                elif item.get("text") or items.blocks:
                    yield items.reply(item.get("text") or "")
                    items = Items(turn_status=status)
    if items.blocks or answer:
        yield items.reply("".join(answer))
