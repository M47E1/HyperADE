"""Explicit, bounded workspace references. Never discover files outside the root."""

import codecs
from pathlib import Path

from hyperade_drop.fs import Directory, is_plain_local

from .export_thread import _redact

_LIMIT = 16 << 10


def load_workspace_memory(workspace_root, *, inject_memory=False) -> str:
    if inject_memory is not True or not is_plain_local(workspace_root):
        return ""
    root = Path(workspace_root)
    remaining, blocks = _LIMIT, []
    try:
        with Directory(root) as directory:
            for name in ("SOUL.md", "MEMORY.md"):
                if not remaining or not is_plain_local(root / name, file=True):
                    continue
                try:
                    # The pinned open also verifies the link count and file identity.
                    with directory.open_read(name) as stream:
                        raw = stream.read(remaining)
                    remaining -= len(raw)
                    # Leave only a clipped final codepoint undecoded; reject invalid UTF-8.
                    text = codecs.getincrementaldecoder("utf-8")().decode(raw)
                except (OSError, UnicodeError):
                    continue
                if text:
                    blocks.append(f"[Workspace reference only: {name}]\n" + _redact(text))
    except OSError:
        return ""
    # Redaction and headings can expand the source. Bound the returned prompt too.
    return "\n\n".join(blocks).encode()[:_LIMIT].decode(errors="ignore")
