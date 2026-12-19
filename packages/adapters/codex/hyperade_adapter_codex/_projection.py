"""Codex app-server items, shared by streaming notifications and thread/turns/list."""

from collections import Counter

from hyperade_adapter_base.blocks import MAX_BLOCKS_BYTES, TurnBlocks, output_text


def _reasoning(parts):
    if isinstance(parts, list):
        return "\n".join(part for part in parts if isinstance(part, str))
    return parts


def _change(blocks, change):
    kind = change.get("kind")
    detail = kind if isinstance(kind, dict) else {"type": kind}
    moved = detail.get("move_path") or detail.get("movePath")
    status = {"add": "A", "delete": "D", "rename": "R"}.get(detail.get("type"), "M")
    blocks.file(moved or change.get("path"), "R" if moved else status,
                additions=change.get("additions"), deletions=change.get("deletions"))


class Items:
    def __init__(self, *stream):
        self.blocks = TurnBlocks(*stream)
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
        if key and not started and item.get("status") != "inProgress":
            if key in self.completed:
                return
            self.completed.add(key)
        if kind in ("commandExecution", "mcpToolCall", "dynamicToolCall"):
            failed = (item.get("status") in ("failed", "declined", "cancelled") or item.get("exitCode")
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
        if not text:
            counts = Counter(b["kind"] for b in message["blocks"])
            message["text"] = " · ".join(f"{kind.replace('_', ' ')} × {count}" for kind, count in counts.items())
        return message


def messages(turn):
    items = Items()
    for item in turn.get("items", []):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "userMessage":
            if items.blocks:
                yield items.reply()
                items = Items()
            text = "\n".join(part["text"] for part in item["content"] if part["type"] == "text")
            yield {"role": "user", "text": text}
        else:
            items.project(item)
            if item.get("type") == "agentMessage" and (item.get("text") or items.blocks):
                yield items.reply(item.get("text") or "")
                items = Items()
    if items.blocks:
        yield items.reply()
