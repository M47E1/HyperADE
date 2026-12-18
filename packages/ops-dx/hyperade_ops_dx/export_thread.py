"""Portable, text-only thread exports. No capabilities, tool output or live links."""

from html import escape
import json
import os
import re
from string import Template

from hyperade_adapter_base.blocks import redact as redact_credentials

_ARTIFACT = re.compile(r"""(?i)(?:https?://[^/\s]+)?/api/nodes/[^/\s]+/artifacts/[^/\s]+/[^\s<>"')\]]+""")
_NAME = r"""(?:[^\s/\\'"<>:|]|'(?=\w))+"""
_HOME = re.compile(
    rf"""(?i)(?<![/\\])(?:[a-z]:)?[/\\]+(?:users|home)[/\\]+{_NAME}"""
    rf"""(?:(?:[ \t]+(?!&&\s){_NAME})+(?=[/\\'"]|[ \t]*(?:[\r\n]|\Z)))?"""
)
_PEM = re.compile(r"-----BEGIN [ A-Z0-9-]{0,64}PRIVATE KEY-----.*?(?:-----END [ A-Z0-9-]{0,64}PRIVATE KEY-----|\Z)", re.I | re.S)
_ASSIGN = r"(?<![\w-])(?:[\w-]+_(?:key|token|secret|password)|hyperade_session)[ \t]*=[ \t]*"
# A second assignment's opening quote must not close a clipped first value.
_CHAR = rf"""(?:\\[\s\S]|[\r\n](?![ \t]*{_ASSIGN}["']))"""
_SECRET = re.compile(
    rf"""(?aix)
    \bauthorization[ \t]*:[^\r\n]+
    | {_ASSIGN}(?:"(?:{_CHAR}|[^"\\\r\n])*"|'(?:{_CHAR}|[^'\\\r\n])*'|["'][^\r\n]*|(?:bearer[ \t]+)?[^\s;]+)
    | [?&]ticket=[^\s&#"']+
    | \bbearer[ \t]+[^\s,'";]+
    | \b(?:sk-|gh[po]_|github_pat_|AIza|xoxb-)[\w.+/=-]+
    """
)
_JSON_ESCAPES = str.maketrans({"<": r"\u003c", ">": r"\u003e", "&": r"\u0026"})


def _redact(text):
    text = redact_credentials(_SECRET.sub("[REDACTED]", _PEM.sub("[REDACTED]", text)))
    for key in ("HOME", "USERPROFILE"):
        prefix = os.environ.get(key, "").rstrip("/\\")
        # Match custom roots first, but don't shorten a longer remote username.
        if prefix and not _HOME.fullmatch(prefix):
            pattern = r"(?<![/\\])" + r"[/\\]+".join(map(re.escape, re.split(r"[/\\]+", prefix)))
            flags = re.I if os.name == "nt" or re.match(r"^[A-Za-z]:", prefix) else 0
            text = re.sub(pattern + r"(?![\w.-])", "~", text, flags=flags)
    return _HOME.sub("~", text)


def _body(message):
    blocks = message.get("blocks") or []
    text = message.get("text") or "".join(b["text"] for b in blocks if b.get("kind") == "text")
    tools = (b.get("summary") for b in blocks if b.get("kind") == "tool_call")
    return "\n\n".join(filter(None, (text, *tools)))


_EOL = r"\r\n|\r|\n|\Z"
_LINES = re.compile(rf"[^\r\n]*(?:{_EOL})")
_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)(" + _EOL + r")$")
_BACKTICKS = re.compile(r"`+")


def _escape_md(text):
    # Break inline links, references and their definitions, not the label text.
    text = escape(text, quote=False).replace("![", "&#33;&#91;").replace("://", "&#58;//")
    return re.sub(r"\](?=[(:\[])", "&#93;", text)


def _inline_spans(line):
    runs = [(m.start(), m.end()) for m in _BACKTICKS.finditer(line)]
    if len(runs) < 2:
        return
    by_len = {}
    for start, end in runs:
        by_len.setdefault(end - start, []).append(start)
    pos, cursors = 0, {}
    for start, end in runs:
        if start < pos:
            continue
        # Backslashes escape an opener, but are literal inside a code span.
        before = start
        while before and line[before - 1] == "\\":
            before -= 1
        if (start - before) % 2:
            continue
        length = end - start
        positions = by_len[length]
        idx = cursors.get(length, 0)
        while idx < len(positions) and positions[idx] <= start:
            idx += 1
        if idx < len(positions):
            close = positions[idx] + length
            cursors[length] = idx + 1
            yield start, close, length
            pos = close


def _md_inline(line):
    out, pos = [], 0
    for start, close, _ in _inline_spans(line):
        out.append(_escape_md(line[pos:start]))
        out.append(line[start:close])
        pos = close
    out.append(_escape_md(line[pos:]))
    return "".join(out)


def _restore_delimiters(value, masked, scrub):
    # Greedy redactors can consume a closing backtick. Mask span contents first,
    # then reapply whole-message redaction (including multiline secrets).
    out = []
    for line in _LINES.findall(value):
        pos = 0
        for start, end, width in _inline_spans(line):
            out.append(line[pos:start + width])
            out.append(scrub(line[start + width:end - width]))
            pos = end - width
        out.append(line[pos:])
    candidate = scrub("".join(out))
    # Never restore anything other than delimiters.
    return candidate if candidate.replace("`", "") == masked.replace("`", "") else masked


def _opening_fence(line):
    match = _FENCE.match(line)
    if match and not (match[1][0] == "`" and "`" in match[2]):
        return match


def _md_unfenced(line):
    # A literal opener here would turn subsequent message headings into code.
    match = _opening_fence(line)
    if match:
        char = match[1][0]
        return _escape_md(line).replace(char, "\\" + char, len(match[1]))
    return _md_inline(line)


def _md_safe(value):
    out, fence, buf = [], None, []
    for line in _LINES.findall(value):
        if fence is None:
            match = _opening_fence(line)
            if match:
                char, size = match[1][0], len(match[1])
                closing = re.compile(rf"^[ ]{{0,3}}{char}{{{size},}}[ \t]*({_EOL})$")
                fence, buf = (match, closing), [line]
                continue
            out.append(_md_inline(line))
        else:
            buf.append(line)
            match, closing = fence
            if closing.match(line):
                buf[0] = buf[0][:match.start(2)] + _escape_md(match[2]) + match[3]
                out.extend(buf)
                fence, buf = None, []
    if buf:
        out.extend(_md_unfenced(line) for line in buf)
    return "".join(out)


def export_thread(thread, format, redact=True):
    def scrub(value):
        value = _ARTIFACT.sub("[attachment]", value)
        return _redact(value) if redact else value

    def show(value, *, heading=False):
        masked = scrub(value)
        if format != "markdown":
            return masked
        if masked.count("`") < value.count("`"):
            masked = _restore_delimiters(value, masked, scrub)
        if heading:
            return "".join(_md_unfenced(line) for line in _LINES.findall(masked))
        return _md_safe(masked)

    title = show(thread.get("title") or thread.get("id") or "Thread", heading=True)
    if thread.get("truncated"):
        title += " (partial history)"
    steps = [(show(m["role"]), show(_body(m))) for m in thread["messages"]]
    if format == "markdown":
        return f"# {title}\n" + "".join(f"\n## {role}\n\n{text}\n" for role, text in steps)
    if format != "html":
        raise ValueError("Unknown export format")
    # ASCII JSON also escapes U+2028/U+2029. A literal '<' must never reach the script parser.
    data = json.dumps(steps, ensure_ascii=True).translate(_JSON_ESCAPES)
    return _REPLAY.substitute(title=escape(title), steps=data)


_REPLAY = Template("""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>$title</title>
<style>
:root{color-scheme:light dark;font:16px/1.55 system-ui}
body{max-width:48rem;margin:auto;padding:1rem;overflow-wrap:anywhere}
h1{font-size:1.4rem}nav{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap}
input{flex:1;min-width:6rem}button{padding:.5rem 1rem}
article{background:color-mix(in srgb,currentColor 6%,transparent);padding:1rem;margin-top:1rem;border-radius:.6rem}
pre{white-space:pre-wrap;font:inherit}
</style>
<h1>$title</h1>
<nav><button id="prev">Previous</button><input id="step" aria-label="Step" type="range" min="1" value="1">
<button id="next">Next</button><output id="count"></output></nav>
<article aria-live="polite"><strong id="role"></strong><pre id="text"></pre></article>
<script type="application/json" id="steps">$steps</script>
<script>
const byId = id => document.getElementById(id);
const steps = JSON.parse(byId('steps').textContent);
const slider = byId('step'), prev = byId('prev'), next = byId('next');
slider.max = Math.max(1, steps.length);
slider.disabled = steps.length < 2;
function show(n) {
  slider.value = n;
  prev.disabled = n <= 1;
  next.disabled = n >= steps.length;
  byId('count').textContent = Math.min(n, steps.length) + ' / ' + steps.length;
  const [role, text] = steps[n - 1] || ['', ''];
  byId('role').textContent = role;
  byId('text').textContent = text;
}
prev.onclick = () => show(slider.valueAsNumber - 1);
next.onclick = () => show(slider.valueAsNumber + 1);
slider.oninput = () => show(slider.valueAsNumber);
show(1);
</script></html>""")
