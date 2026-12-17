"""Node-scoped, expiring read capabilities for existing local artifacts."""

import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from ._fs import checked_read as _checked_read, normalize_path, valid_path
from .markdown import rewrite_links
from .policy import MAX_BYTES, TYPES, attachment, response_headers

_NODE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_PREFIX = re.compile(r"/(?:[a-zA-Z0-9_-]+/)+")
_BLOCKS_BYTES = 256 << 10


class ArtifactMissing(Exception):
    def __init__(self):
        super().__init__("Artifact unavailable")


@dataclass(frozen=True)
class _Capability:
    path: Path
    kind: str
    mime: str
    stamp: tuple
    expires: float
    extra_roots: tuple[Path, ...]


def _roots(values):
    if isinstance(values, (str, os.PathLike)):
        values = (values,)
    return tuple(Path(value) for value in values)


def _default_temp_roots():
    values = [os.environ[var] for var in ("TEMP", "TMP", "TMPDIR") if os.environ.get(var)]
    if os.name != "nt":
        values += ["/tmp", "/var/tmp", "/usr/tmp"]
    elif os.environ.get("SystemRoot"):
        values.append(str(Path(os.environ["SystemRoot"]) / "Temp"))
    return _roots(values)


def _is_under(path, root):
    # Use exact configured Windows component spelling (except the drive). This
    # keeps case-sensitive directories on local volumes from widening a grant.
    if os.name == "nt":
        return path.drive.lower() == root.drive.lower() and (
            path.parts[1:len(root.parts)] == root.parts[1:]
        )
    return path.is_relative_to(root)


def _normalized_roots(roots):
    for root in roots:
        if valid_path(root):
            try:
                yield normalize_path(root, directory=True)
            except OSError:
                continue


class ArtifactStore:
    def __init__(self, allowed_roots, *, node_id="local", url_prefix=None,
                 dynamic_roots=lambda: (), temp_roots=None, capacity=1024, ttl=86400,
                 clock=time.monotonic):
        if not isinstance(node_id, str) or not _NODE.fullmatch(node_id):
            raise ValueError("Invalid node ID")
        prefix = f"/api/nodes/{node_id}/artifacts/" if url_prefix is None else url_prefix
        if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix):
            raise ValueError("Invalid artifact URL prefix")
        if type(capacity) is not int or capacity < 1 or not 0 < ttl < float("inf"):
            raise ValueError("Invalid artifact cache limits")
        self.node_id = node_id
        self.url_prefix = prefix
        self.allowed_roots = _roots(allowed_roots)
        self.dynamic_roots = dynamic_roots
        temps = _default_temp_roots() + (() if temp_roots is None else _roots(temp_roots))
        # These paths only deny access. Keep resolved aliases for temp even
        # when an alias itself could not qualify as an allowed root.
        self.temp_roots = (*temps, *(Path(os.path.realpath(p)) for p in temps if p.is_absolute()),
                           *_normalized_roots(temps))
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self._cache: OrderedDict[str, _Capability] = OrderedDict()
        self._by_context: dict[tuple[str, tuple[str, ...]], str] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _context(path, extra_roots):
        # Path equality on Windows folds case; authorization does not.
        return str(path), tuple(map(str, extra_roots))

    def _remove(self, cap_id):
        cap = self._cache.pop(cap_id)
        self._by_context.pop(self._context(cap.path, cap.extra_roots))

    def _authorize(self, path, kind, extra_roots):
        roots = self.allowed_roots + _roots(self.dynamic_roots()) + extra_roots
        if not valid_path(path) or not any(_is_under(path, root) for root in _normalized_roots(roots)):
            raise ArtifactMissing()
        if kind == "file" and any(root.is_absolute() and path.is_relative_to(root) for root in self.temp_roots):
            raise ArtifactMissing()

    def _mint(self, path, extra_roots):
        try:
            path = normalize_path(Path(path))
            suffix = path.suffix.lower()
            kind, mime = next((kind, mimes[suffix]) for kind, mimes in TYPES.items() if suffix in mimes)
            self._authorize(path, kind, extra_roots)
            stamp = _checked_read(path, MAX_BYTES[kind])
            # Only mint a capability if its response can satisfy the header policy.
            disposition = attachment(path.name) if kind == "file" else "inline"
            response_headers(kind, mime, disposition)
        except Exception:
            raise ArtifactMissing() from None
        with self._lock:
            key, now = self._context(path, extra_roots), self.clock()
            cap_id = self._by_context.get(key)
            if cap_id is not None:
                cap = self._cache[cap_id]
                if cap.expires > now and cap.stamp == stamp:
                    self._cache.move_to_end(cap_id)
                    return kind, f"{self.url_prefix}{kind}/{cap_id}", cap_id
                self._remove(cap_id)
            cap_id = self.node_id + "_" + secrets.token_hex(16)
            while cap_id in self._cache:
                cap_id = self.node_id + "_" + secrets.token_hex(16)
            self._cache[cap_id] = _Capability(path, kind, mime, stamp, now + self.ttl, extra_roots)
            self._by_context[key] = cap_id
            while len(self._cache) > self.capacity:
                self._remove(next(iter(self._cache)))
        return kind, f"{self.url_prefix}{kind}/{cap_id}", cap_id

    def mint(self, path) -> tuple[str, str, str]:
        return self._mint(path, ())

    def read(self, kind, cap_id) -> tuple[bytes, dict[str, str]]:
        try:
            if not isinstance(cap_id, str) or not re.fullmatch(
                re.escape(self.node_id) + r"_[0-9a-f]{32}", cap_id
            ):
                raise ArtifactMissing()
            with self._lock:
                cap = self._cache.get(cap_id)
                if cap is None or cap.kind != kind:
                    raise ArtifactMissing()
                if self.clock() >= cap.expires:
                    self._remove(cap_id)
                    raise ArtifactMissing()
            self._authorize(cap.path, cap.kind, cap.extra_roots)
            data = _checked_read(cap.path, MAX_BYTES[cap.kind], cap.stamp)
            disposition = attachment(cap.path.name) if cap.kind == "file" else "inline"
            headers = response_headers(cap.kind, cap.mime, disposition)
            with self._lock:
                if self._cache.get(cap_id) is not cap or self.clock() >= cap.expires:
                    raise ArtifactMissing()
                self._cache.move_to_end(cap_id)
            return data, headers
        except Exception:
            raise ArtifactMissing() from None

    def rewrite_markdown(self, text, *, extra_roots=None, url_prefix=None) -> str:
        roots = () if extra_roots is None else _roots(extra_roots)

        def replace(path):
            if path is not None:
                try:
                    kind, url, cap = self._mint(path, roots)
                    return url if url_prefix is None else f"{url_prefix}{kind}/{cap}"
                except ArtifactMissing:
                    pass
            return "[local-path]"

        return rewrite_links(text, replace)

    def project_thread(self, thread_dict, *, url_prefix=None) -> dict:
        """Project flat messages or turns with messages/items, without mutating input."""
        def message(item):
            if not isinstance(item, dict):
                return item
            role = item.get("role")
            if role != "assistant" and not (role is None and item.get("type") == "agentMessage"):
                return item
            projected = dict(item)
            for key in ("text", "content", "blocks"):
                value = item.get(key)
                if isinstance(value, str):
                    projected[key] = self.rewrite_markdown(value, url_prefix=url_prefix)
                elif isinstance(value, list):
                    parts = []
                    remaining = _BLOCKS_BYTES - 2
                    for block in value:
                        if isinstance(block, dict) and isinstance(block.get("text"), str):
                            block = dict(block, text=self.rewrite_markdown(block["text"], url_prefix=url_prefix))
                        if key == "blocks":
                            # A capability URL can grow. Keep whole blocks, never half a link.
                            data = json.dumps(block, ensure_ascii=False, separators=(",", ":")).encode()
                            remaining -= len(data) + (1 if parts else 0)
                            if remaining < 0:
                                break
                        parts.append(block)
                    projected[key] = parts
            return projected

        def container(value):
            if not isinstance(value, dict):
                return value
            result = dict(value)
            for key in ("messages", "items"):
                if isinstance(value.get(key), list):
                    result[key] = [message(item) for item in value[key]]
            return result

        result = container(thread_dict)
        if isinstance(thread_dict.get("turns"), list):
            result["turns"] = [container(turn) for turn in thread_dict["turns"]]
        return result
