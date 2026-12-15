"""A line-oriented scanner for inline Markdown link/image destinations."""

import os
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

_FENCE = re.compile(r"^[ \t>]*(\x60{3,}|~{3,})(.*)$")
_DRIVE = re.compile(r"^[a-zA-Z]:")
_ANCHOR = re.compile(r"#L[0-9]+(?:-L?[0-9]+)?$", re.I)
_TITLE = re.compile(r'''[ \t]+(?:"[^"]*"|'[^']*')\s*$''')
_ESCAPED = re.compile(r"\\([()[\]<> ])")
_REFERENCE = re.compile(r"^[ \t]{0,3}\[[^\]\r\n]+\]:[ \t]+(.+)$")


def _local(value):
    return value.lower().startswith("file:") or value.startswith(("/", "\\", "~/")) or _DRIVE.match(value)


def _path(target):
    value = _ANCHOR.sub("", target)
    if not _DRIVE.match(value) and not value.startswith("\\"):
        value = _ESCAPED.sub(r"\1", value)
    if value.lower().startswith("file:"):
        try:
            uri = urlsplit(value)
            if uri.netloc.lower() not in ("", "localhost") or uri.query or uri.fragment:
                return None
            value = unquote(uri.path, errors="strict")
            if os.name == "nt" and _DRIVE.match(value[1:]) and value.startswith("/"):
                value = value[1:]
        except (UnicodeError, ValueError):
            return None
    else:
        # Decode URL-style escaping in Markdown destinations, not arbitrary shell syntax.
        try:
            value = unquote(value, errors="strict")
        except UnicodeError:
            return None
    if not Path(value).is_absolute():
        return None
    return Path(value)


def _destination(line, start):
    """Return (target start, target end, closing paren) or None."""
    while start < len(line) and line[start] in " \t":
        start += 1
    if start == len(line):
        return None
    if line[start] == "<":
        end = line.find(">", start + 1)
        if end == -1:
            return None
        tail = re.match(r'''[ \t]*(?:(?:"[^"]*"|'[^']*')[ \t]*)?\)''', line[end + 1:])
        return (start + 1, end, end + tail.end()) if tail else None
    depth, index = 0, start
    windows = _DRIVE.match(line[start:]) or line[start] == "\\"
    while index < len(line):
        char = line[index]
        if not windows and char == "\\" and index + 1 < len(line) and line[index + 1] in "()":
            index += 2
            continue
        if depth == 0 and char in " \t":
            title = re.match(r'''[ \t]+(?:"[^"]*"|'[^']*')[ \t]*\)''', line[index:])
            if title:
                return start, index, index + title.end() - 1
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return start, start + len(line[start:index].rstrip()), index
            depth -= 1
        index += 1
    return None


def _line(line, replace):
    edits = []
    brackets = []
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and index + 1 < len(line) and line[index + 1] in "[]\\":
            index += 2
            continue
        if char == "[":
            brackets.append(index)
        elif char == "]" and brackets:
            brackets.pop()
            if line[index + 1:index + 2] == "(":
                dest = _destination(line, index + 2)
                if dest:
                    start, end, closing = dest
                    edits.append((start, end))
                    index = closing
        index += 1
    reference = _REFERENCE.match(line)
    if reference and not edits:
        start, end = reference.span(1)
        value = _TITLE.sub("", line[start:end]).rstrip()
        end = start + len(value)
        if value.startswith("<") and value.endswith(">"):
            start, end = start + 1, end - 1
        edits.append((start, end))
    output, previous = [], 0
    for start, end in edits:
        value = line[start:end]
        try:
            decoded = unquote(value, errors="strict")
        except UnicodeError:
            decoded = value
        if _local(value) or _local(decoded):
            output.extend((line[previous:start], replace(_path(value))))
            previous = end
    output.append(line[previous:])
    return "".join(output)


def rewrite_links(text, replace):
    fence = None
    output = []
    for line in text.splitlines(keepends=True):
        match = _FENCE.match(line)
        if fence is not None:
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                fence = None
            output.append(line)
        elif match:
            fence = match[1]
            output.append(line)
        else:
            output.append(_line(line, replace))
    return "".join(output)


def redact_markdown(text: str) -> str:
    """Redact local Markdown destinations, leaving fenced source code unchanged."""
    return rewrite_links(text, lambda _path: "[local-path]")
