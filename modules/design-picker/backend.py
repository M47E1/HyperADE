"""Single-element picker. The page never needs the Hub address or credentials."""

from collections import deque
import json
import re
from threading import Lock
import unicodedata

_LIMIT = 16 << 10
_STYLES = {"color", "backgroundColor", "fontSize", "fontWeight", "lineHeight",
           "padding", "borderRadius", "display"}
_RECT = {"x", "y", "width", "height"}
_SENSITIVE = re.compile(
    r"pass(?:word|wd|phrase)|cookie|(?:local|session)storage|authorization|bearer\b|"
    r"api[_ -]?key|secret|token\b|(?:session(?:id)?|pass|pwd|sid|auth)\s*[:=]|"
    r"[a-f0-9]{64}\b|[a-z0-9_-]+\s*=\s*[^;\s]+;", re.I,
)
_CONTROLS = re.compile(r"\b(?:input|textarea|select|option|script|style|template|contenteditable)\b", re.I)

# A bookmark URL, not a script served to or executed by the Hub UI. No page
# identifiers, attributes, form values, hidden text or access to browser storage.
_PICKER = r"""
(() => {
  const blocked = 'input,textarea,select,option,script,style,template,[contenteditable]';
  function stop() {
    document.removeEventListener('click', pick, true);
    document.removeEventListener('keydown', cancel, true);
    clearTimeout(timer);
  }
  function cancel(e) { if (e.key === 'Escape') stop(); }
  function pick(e) {
    if (!e.isTrusted) return;
    stop();
    e.preventDefault();
    e.stopImmediatePropagation();
    const el = e.target;
    if (!el.matches(':hover') || el.closest(blocked) || el.querySelector(blocked) || el.isContentEditable) {
      alert('Select a visible element without form fields or editors.');
      return;
    }
    const path = [];
    for (let n = el; n && path.length < 12; n = n.parentElement) {
      const parent = n.parentElement;
      const index = parent ? Array.prototype.indexOf.call(parent.children, n) + 1 : 1;
      path.unshift(n.localName + ':nth-child(' + index + ')');
    }
    const css = getComputedStyle(el), styles = {};
    for (const k of STYLE_KEYS) styles[k] = css[k];
    const {x, y, width, height} = el.getBoundingClientRect();
    const text = (el.innerText || '').trim().replace(/\s+/g, ' ');
    const textPreview = Array.from(text.slice(0, 402)).slice(0, 200).join('');
    const data = JSON.stringify({selector: path.join(' > '), tagName: el.tagName,
      styles, boundingRect: {x, y, width, height}, textPreview});
    if (/SENSITIVE_PATTERN/i.test(data.normalize('NFKC'))) {
      alert('Sensitive content excluded.');
      return;
    }
    prompt('Review and copy this JSON to Design Picker. Do not share private content.', data);
  }
  const timer = setTimeout(stop, 45000);
  document.addEventListener('click', pick, true);
  document.addEventListener('keydown', cancel, true);
})()
"""


def _bookmarklet(_req):
    source = "".join(line.strip() for line in _PICKER.splitlines())
    source = source.replace("STYLE_KEYS", json.dumps(sorted(_STYLES)))
    return {"bookmarklet": "javascript:" + source.replace("SENSITIVE_PATTERN", _SENSITIVE.pattern)}


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _text(value, limit):
    return (isinstance(value, str) and len(value) <= limit and value.isprintable()
            and not _SENSITIVE.search(unicodedata.normalize("NFKC", value)))


def _capture(raw):
    item = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    if not isinstance(item, dict) or item.keys() != {"selector", "tagName", "styles", "boundingRect", "textPreview"}:
        raise ValueError
    tag, selector = item["tagName"], item["selector"]
    if (not _text(tag, 64) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]*", tag)
            or not _text(selector, 1024) or not re.fullmatch(r"[a-zA-Z0-9_.*#:\-()>+~, ]+", selector)
            or not selector.strip() or _CONTROLS.search(tag) or _CONTROLS.search(selector)
            or not _text(item["textPreview"], 200)):
        raise ValueError
    styles, rect = item["styles"], item["boundingRect"]
    if not isinstance(styles, dict) or not styles or styles.keys() - _STYLES:
        raise ValueError
    for value in styles.values():
        if (not _text(value, 160) or not re.fullmatch(r"[a-zA-Z0-9#.,%()/ +\-]*", value)
                or re.search(r"(?:url|var|expression)\s*\(", value, re.I)):
            raise ValueError
    if (not isinstance(rect, dict) or not _RECT <= rect.keys()
            or rect.keys() - _RECT - {"top", "right", "bottom", "left"}):
        raise ValueError
    for name, value in rect.items():
        minimum = 0 if name in ("width", "height") else -10**8
        if type(value) not in (int, float) or not minimum <= value <= 10**8:
            raise ValueError
    return item


def register_hub(ctx):
    captures = deque(maxlen=50)
    lock = Lock()

    def capture(req):
        if len(req.body) > _LIMIT:
            return 413, {"error": "capture_too_large"}
        try:
            item = _capture(req.body)
        except (ValueError, RecursionError):
            return 400, {"error": "invalid_capture"}
        with lock:
            captures.appendleft(item)
            return {"count": len(captures)}

    def listing(_req):
        with lock:
            return {"captures": list(captures)}

    def clear(_req):
        with lock:
            captures.clear()
            return {"count": 0}

    ctx.route("GET", "bookmarklet", _bookmarklet)
    ctx.route("POST", "capture", capture)
    ctx.route("GET", "captures", listing)
    ctx.route("POST", "captures/clear", clear)
    ctx.on_close(captures.clear)
