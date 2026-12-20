"""Hub backend for the Info Feed demo module (RSS, Atom, and JSON Feed)."""

from collections import OrderedDict, deque
from contextlib import contextmanager
import hashlib
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import threading
import time
from urllib import parse as urlparse
import xml.etree.ElementTree as ET

_MAX_FEEDS = 16
_MAX_REDIRECTS = 3
_MAX_RESP_BYTES = 1 << 20
_MAX_REQ_BYTES = 16 << 10
_MAX_STATE_BYTES = 64 << 10
_MAX_READ_IDS = 500
_MAX_ITEMS_PER_FEED = 200
_DEFAULT_MAX_ITEMS = 30
_TIMEOUT_SEC = 8.0
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_DTD_RE = re.compile(r"<\s*!\s*(?:doctype|entity|element|attlist)\b", re.IGNORECASE)
_XML_DECL_PREFIX_RE = re.compile(r"\A<\?xml(?:[\s?]|\Z)", re.IGNORECASE)
_XML_DECL_RE = re.compile(r"\A<\?xml(?:\s+[^?>]*)?\?>", re.IGNORECASE)
_XML_ENC_ANY_RE = re.compile(r"\bencoding\s*=", re.IGNORECASE)
_XML_ENC_RE = re.compile(r"""\bencoding\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style"):
            self._skip += 1
        elif tag.lower() in ("br", "p", "div", "li"):
            self._parts.append(" ")

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self._parts.append(data)

    def text(self):
        return " ".join("".join(self._parts).split())


def _reject_constant(token):
    raise ValueError(f"Unsupported JSON constant: {token}")


def _validate_url(raw):
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or len(url) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in url):
        return None
    try:
        parts = urlparse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or not re.fullmatch(r"(?:[a-zA-Z0-9_.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]{1,5})?", parts.netloc)
            or parts.fragment or port == 0):
        return None
    return url, parts


def _safe_link(raw):
    valid = _validate_url(raw)
    return valid[0] if valid else ""


def _plain_text(raw, limit):
    if not isinstance(raw, str) or not raw:
        return ""
    cleaned = raw.replace("\x00", "")
    parser = _TextExtractor()
    try:
        parser.feed(cleaned)
        parser.close()
        text = parser.text()
    except Exception:
        text = " ".join(cleaned.split())
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    return text[:limit]


def _local_name(tag):
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(elem, names):
    for child in elem:
        if _local_name(child.tag) in names:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _clamp_max_items(value):
    if type(value) in (int, float) and math.isfinite(value):
        return max(1, min(100, int(value)))
    return _DEFAULT_MAX_ITEMS


def _parse_feed_urls(raw):
    if not isinstance(raw, str) or not raw.strip():
        return [], []
    urls, errors, seen = [], [], set()
    for token in re.split(r"[\r\n,]+", raw):
        candidate = token.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if len(urls) >= _MAX_FEEDS:
            errors.append(f"Ignored extra feed URLs past limit ({_MAX_FEEDS}).")
            break
        valid = _validate_url(candidate)
        if valid is None:
            errors.append("Invalid feed URL skipped.")
        else:
            urls.append(valid)
    return urls, errors


def _port(parts):
    return parts.port or (443 if parts.scheme == "https" else 80)


def _redirect_target(parts, location):
    if not location or not location.isprintable() or "\\" in location:
        return None
    try:
        valid = _validate_url(urlparse.urljoin(parts.geturl(), location))
    except ValueError:
        return None
    if not valid or valid[1].hostname != parts.hostname:
        return None
    target = valid[1]
    before, after = (parts.scheme, _port(parts)), (target.scheme, _port(target))
    if before == after or (before == ("http", 80) and after == ("https", 443)):
        return target
    return None


@contextmanager
def _feed_response(parts, peer, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    # Only the configured URL chooses an address. Pin it across redirects,
    # preserving the original DNS name for Host, SNI and certificate checks.
    conn = HTTPConnection(peer or parts.hostname, _port(parts), timeout=remaining)
    try:
        conn.connect()
        peer = peer or conn.sock.getpeername()[0]
        if parts.scheme == "https":
            conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=parts.hostname)
        path = urlparse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
        conn.request("GET", path, headers={
            "Host": parts.netloc,
            "Accept": "application/feed+json, application/json, application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9",
            "User-Agent": "HyperADE-Info-Feed/0.1",
        })
        with conn.getresponse() as resp:
            yield peer, resp
    finally:
        conn.close()


def _read_limited(stream, limit, deadline):
    buf = bytearray()
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("feed_timeout")
        chunk = stream.read(min(65536, limit + 1 - len(buf)))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > limit:
            raise ValueError("response_too_large")


def _merge_items(feeds, cap):
    # A duplicate doesn't spend a feed's turn. Exhausted feeds drop out.
    pending = deque(map(iter, feeds))
    merged = {}
    while pending and len(merged) < cap:
        source = pending.popleft()
        for item in source:
            if item["id"] not in merged:
                merged[item["id"]] = item
                pending.append(source)
                break
    return list(merged.values())


def _make_item(entry_id, title, link, summary, published, source):
    clean_title = _plain_text(title, 240)
    clean_link = _safe_link(link)
    clean_id = entry_id.strip() if isinstance(entry_id, str) else ""
    key = clean_link or clean_id or clean_title
    if not key:
        return None
    digest = hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()
    return {
        "id": digest,
        "title": clean_title or clean_link or "Untitled",
        "link": clean_link,
        "summary": _plain_text(summary, 400),
        "published": _plain_text(published, 64),
        "source": _plain_text(source, 100),
    }


def _decode_utf8_strict(raw):
    if isinstance(raw, str):
        if "\x00" in raw:
            raise ValueError("unsupported_encoding")
        return raw[1:] if raw.startswith("\ufeff") else raw
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("unsupported_encoding")
    data = bytes(raw)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data:
        raise ValueError("unsupported_encoding")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("unsupported_encoding") from exc


def _first_str(entry, *keys):
    for key in keys:
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _parse_json_feed(raw, fallback_source):
    text = _decode_utf8_strict(raw)
    doc = json.loads(text, parse_constant=_reject_constant)
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise ValueError("invalid_json_feed")
    raw_title = doc.get("title")
    source = raw_title if isinstance(raw_title, str) and raw_title.strip() else fallback_source
    out = []
    for entry in doc["items"][:_MAX_ITEMS_PER_FEED]:
        if not isinstance(entry, dict):
            continue
        link = _first_str(entry, "url", "external_url")
        summary = _first_str(entry, "summary", "content_text", "content_html")
        title = _first_str(entry, "title") or summary[:120]
        published = _first_str(entry, "date_published", "date_modified")
        raw_id = entry.get("id")
        if isinstance(raw_id, str):
            entry_id = raw_id
        elif isinstance(raw_id, int) and not isinstance(raw_id, bool):
            entry_id = str(raw_id)
        elif isinstance(raw_id, float) and math.isfinite(raw_id):
            entry_id = str(raw_id)
        else:
            entry_id = ""
        item = _make_item(entry_id, title, link, summary, published, source)
        if item is not None:
            out.append(item)
    return out


def _parse_xml_feed(raw, fallback_source):
    text = _decode_utf8_strict(raw)
    stripped = text.lstrip()
    if not stripped.startswith("<"):
        raise ValueError("invalid_xml")
    if _XML_DECL_PREFIX_RE.match(stripped):
        decl_match = _XML_DECL_RE.match(stripped)
        if decl_match is None:
            raise ValueError("invalid_xml")
        decl = decl_match.group(0)
        enc_attrs = _XML_ENC_ANY_RE.findall(decl)
        if enc_attrs:
            enc_matches = _XML_ENC_RE.findall(decl)
            if len(enc_matches) != len(enc_attrs):
                raise ValueError("unsupported_xml_encoding")
            if any((a or b).lower() != "utf-8" for a, b in enc_matches):
                raise ValueError("unsupported_xml_encoding")
    if _DTD_RE.search(stripped):
        raise ValueError("xml_dtd_rejected")
    root = ET.fromstring(stripped.encode("utf-8"))
    kind = _local_name(root.tag)
    out = []
    if kind == "feed":
        source = _child_text(root, {"title"}) or fallback_source
        entries = [child for child in root if _local_name(child.tag) == "entry"]
        for entry in entries[:_MAX_ITEMS_PER_FEED]:
            link = ""
            for child in entry:
                if _local_name(child.tag) == "link":
                    href = child.attrib.get("href", "")
                    rel = child.attrib.get("rel", "alternate").lower()
                    if href and (not link or rel == "alternate"):
                        link = href
                        if rel == "alternate":
                            break
            item = _make_item(
                _child_text(entry, {"id"}),
                _child_text(entry, {"title"}),
                link,
                _child_text(entry, {"summary", "content"}),
                _child_text(entry, {"published", "updated"}),
                source,
            )
            if item is not None:
                out.append(item)
        return out
    channel = next((child for child in root if _local_name(child.tag) == "channel"), root)
    source = _child_text(channel, {"title"}) or fallback_source
    nodes = [child for child in channel if _local_name(child.tag) == "item"]
    if not nodes and channel is not root:
        nodes = [child for child in root if _local_name(child.tag) == "item"]
    for node in nodes[:_MAX_ITEMS_PER_FEED]:
        item = _make_item(
            _child_text(node, {"guid", "id"}),
            _child_text(node, {"title"}),
            _child_text(node, {"link"}),
            _child_text(node, {"description", "encoded", "summary"}),
            _child_text(node, {"pubdate", "date", "updated"}),
            source,
        )
        if item is not None:
            out.append(item)
    return out


def _is_link_or_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE)


def _state_path(data_dir):
    if not data_dir:
        return None
    try:
        base = Path(data_dir)
        info = base.lstat()
    except OSError:
        return None
    if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        return None
    return base / "read.json"


def _load_read_ids(data_dir):
    path = _state_path(data_dir)
    ids = OrderedDict()
    if path is None:
        return ids
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        linfo = path.lstat()
        if _is_link_or_reparse(linfo) or not stat.S_ISREG(linfo.st_mode) or linfo.st_nlink != 1:
            return ids
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if (_is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1 or info.st_size > _MAX_STATE_BYTES
                    or not os.path.samestat(linfo, info)):
                return ids
            buf = bytearray()
            while True:
                chunk = os.read(fd, min(65536, _MAX_STATE_BYTES + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > _MAX_STATE_BYTES:
                    return ids
            raw = bytes(buf)
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return ids
    if isinstance(data, list):
        for item in data[-_MAX_READ_IDS:]:
            if isinstance(item, str) and _HEX64_RE.fullmatch(item):
                ids[item] = None
    return ids


def _save_read_ids(data_dir, read_ids):
    path = _state_path(data_dir)
    if path is None:
        raise OSError("invalid read state directory")
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (_is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise OSError("invalid read state file")
    payload = json.dumps(list(read_ids.keys()), separators=(",", ":")).encode("utf-8")
    tmp = path.parent / f"read.json.{secrets.token_hex(8)}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def register_hub(ctx):
    lock = threading.Lock()
    data_dir = getattr(ctx, "data_dir", None)
    read_ids = _load_read_ids(data_dir)
    items = []
    errors = []
    first_feed = 0
    closed = False

    def _unread_count_locked():
        return sum(1 for item in items if item["id"] not in read_ids)

    def _snapshot_locked(configured):
        view = [dict(item, read=(item["id"] in read_ids)) for item in items]
        return {
            "items": view,
            "unread": sum(1 for item in view if not item["read"]),
            "configured": configured,
            "errors": list(errors),
        }

    def _configured():
        cfg = ctx.get_config() or {}
        urls, _ = _parse_feed_urls(cfg.get("feed_urls"))
        return bool(urls)

    def _fetch_one(parts):
        host = parts.hostname
        deadline = time.monotonic() + _TIMEOUT_SEC
        peer = None
        seen = set()
        try:
            while True:
                seen.add(parts)
                with _feed_response(parts, peer, deadline) as (peer, resp):
                    code = resp.status
                    if 300 <= code < 400:
                        target = _redirect_target(parts, resp.headers.get("Location"))
                        if code not in (301, 302) or not target or target in seen or len(seen) > _MAX_REDIRECTS:
                            return [], f"{host}: redirect blocked (HTTP {code})"
                        parts = target
                        continue
                    if not 200 <= code < 300:
                        return [], f"{host}: HTTP {code}"
                    ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    raw = _read_limited(resp, _MAX_RESP_BYTES, deadline)
                    break
        except TimeoutError:
            return [], f"{host}: request timed out"
        except ValueError:
            return [], f"{host}: feed exceeded 1 MiB limit"
        except (HTTPException, OSError):
            return [], f"{host}: network error"
        try:
            text = _decode_utf8_strict(raw)
            if "json" in ctype or text.lstrip().startswith("{"):
                return _parse_json_feed(text, host), None
            return _parse_xml_feed(text, host), None
        except ValueError as exc:
            code = str(exc)
            if code == "xml_dtd_rejected":
                return [], f"{host}: rejected XML with DOCTYPE/ENTITY"
            if code in ("unsupported_encoding", "unsupported_xml_encoding"):
                return [], f"{host}: unsupported feed encoding"
            return [], f"{host}: invalid feed format"
        except (ET.ParseError, UnicodeDecodeError, TypeError, KeyError, LookupError, AttributeError, RecursionError, OverflowError):
            return [], f"{host}: malformed feed"

    def on_close():
        nonlocal closed
        with lock:
            closed = True
            items.clear()
            errors.clear()

    def badge(_req):
        with lock:
            count = _unread_count_locked()
        return {"unread": count, "count": count}

    def get_items(_req):
        configured = _configured()
        with lock:
            return _snapshot_locked(configured)

    def refresh(_req):
        nonlocal first_feed
        cfg = ctx.get_config() or {}
        urls, next_errors = _parse_feed_urls(cfg.get("feed_urls"))
        cap = _clamp_max_items(cfg.get("max_items"))
        feeds = []
        for _, parts in urls:
            with lock:
                if closed:
                    return 503, {"error": "extension_closed"}
            try:
                fetched, err = _fetch_one(parts)
            except (
                ET.ParseError, UnicodeDecodeError, ValueError, TypeError,
                KeyError, LookupError, AttributeError, OSError, HTTPException,
                RecursionError, OverflowError,
            ):
                fetched, err = [], f"{parts.hostname or 'feed'}: failed to parse feed"
            if err:
                next_errors.append(err)
            if fetched:
                feeds.append(fetched)
        with lock:
            if closed:
                return 503, {"error": "extension_closed"}
            # When even one per source won't fit, rotate on manual refresh.
            start = first_feed % len(feeds) if len(feeds) > cap else 0
            first_feed = start + cap if len(feeds) > cap else 0
            items[:] = _merge_items(feeds[start:] + feeds[:start], cap)
            errors[:] = next_errors[:32]
            return _snapshot_locked(bool(urls))

    def mark_read(req):
        nonlocal read_ids
        raw = req.body or b""
        if len(raw) > _MAX_REQ_BYTES:
            return 413, {"error": "payload_too_large"}
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return 400, {"error": "invalid_request"}
        if not isinstance(data, dict) or data.keys() - {"id", "all"}:
            return 400, {"error": "invalid_request"}
        mark_all = data.get("all") is True
        target_id = data.get("id")
        if not mark_all and (not isinstance(target_id, str) or not _HEX64_RE.fullmatch(target_id)):
            return 400, {"error": "invalid_request"}
        with lock:
            updated = read_ids.copy()
            targets = [item["id"] for item in items] if mark_all else [target_id]
            for item_id in targets:
                updated[item_id] = None
                updated.move_to_end(item_id)
            while len(updated) > _MAX_READ_IDS:
                updated.popitem(last=False)
            try:
                _save_read_ids(data_dir, updated)
            except OSError:
                return 500, {"error": "read_state_save_failed"}
            read_ids = updated
            count = _unread_count_locked()
        return {"unread": count, "count": count}

    ctx.on_close(on_close)
    ctx.route("GET", "badge", badge)
    ctx.route("GET", "items", get_items)
    ctx.route("POST", "refresh", refresh)
    ctx.route("POST", "read", mark_read)
