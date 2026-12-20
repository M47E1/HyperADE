"""Content evidence for removed restricted blobs, independent of Git's rename slots.

Plan A threat model: this zero-dependency policy covers Git structural identity
(exact OIDs, binary content, displaced (path, oid) pairs and Git renames) and
deterministic edits to the same config (JSON pretty-printing, INI/env spacing,
credential URLs and same-key credentials). It is not a free-text secret scanner.
Arbitrary cross-format re-embedding into YAML/JSON strings with unquoted comment
delimiters (" # " or " ; ") and artificial diff.renameLimit=1 multi-file rename
tie-break parity between checkpoint stats and diffs are outside this contract.

Both Git packages ship standalone. Keep this small policy identical in each
package (checked by the git-ops suite); neither imports its sibling at runtime.
"""

from collections import Counter, defaultdict
from hashlib import sha256
import json
import os
import re


# Evidence is not a patch preview: never classify an incomplete JSON document
# or approve a large wrapper after checking just its first display-sized chunk.
CONTENT_LIMIT = 16 << 20
_FIELD = re.compile(r"""^(?:export\s+)?["']?([\w.-]+)["']?\s*[:=]\s*(.+)$""", re.I)
_SECRET = ("key", "token", "secret", "password", "passwd", "pwd", "passphrase",
           "authorization", "credential", "cookie", "signing", "private", "cert", "certificate")
_SCHEMA_KEYS = ("sortkey", "primarykey", "foreignkey", "cachekey", "partitionkey", "groupkey", "orderkey", "indexkey")
_GENERIC = {"true", "false", "on", "off", "none", "null", "undefined", "enabled", "disabled", "default",
            "name", "type", "value", "example", "placeholder", "changeme", "change_me", "replace_me", "redacted", "password"}
CHECKPOINT_PREFIX = "refs/hyperade/checkpoints/"
CHECKPOINT_KINDS = ("before", "after", "pre_restore")
OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def checkpoint_scope(root):
    return CHECKPOINT_PREFIX + sha256(os.fsencode(os.path.normcase(root))).hexdigest()[:24]


def recent_checkpoint(root, head, run):
    """Before thread assignment, consult only recent captures on this checkout's lineage."""
    raw = run(("for-each-ref", "--sort=-committerdate", "--count=64", "--format=%(tree) %(subject)",
               checkpoint_scope(root) + "*/*"))
    rows = []
    for line in raw.splitlines():
        tree, _, subject = line.partition(b" ")
        try:
            meta = json.loads(subject)
        except (ValueError, RecursionError):
            continue
        if (isinstance(meta, dict) and meta.get("kind") in CHECKPOINT_KINDS
                and isinstance(meta.get("ts"), str) and OID.fullmatch(tree.decode("ascii"))):
            rows.append((tree.decode("ascii"), meta))
    checked = set()
    unborn = None
    for tree, meta in sorted(rows, key=lambda r: r[1]["ts"], reverse=True):
        prior = meta.get("head")
        if prior == head:
            return tree, meta
        # An unborn capture can bridge the first commit, but cannot outrank ancestry.
        if unborn is None and "head" in meta and prior is None and (meta.get("staged") or meta.get("removed")):
            unborn = tree, meta
        if head and isinstance(prior, str) and OID.fullmatch(prior) and prior not in checked:
            if run(("merge-base", head, prior), (0, 1, 128)).strip() == prior.encode():
                return tree, meta
            checked.add(prior)
    return unborn or (None, {})


def index_entries(raw):
    """Stage-zero identities only; never ask Git to resolve a restricted path."""
    for record in raw.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            mode, oid, stage = meta.decode("ascii").split()
            if stage == "0":
                yield os.fsdecode(path), (mode, oid)


def inherited_sources(previous, present, run):
    # Only restoring the same (path, oid) retires either kind of evidence.
    candidates = set(previous.get("staged", {}).items())
    candidates.update((p, oid) for p, oid in previous.get("removed", ()))
    # A metadata OID is not a GC root. Drop pruned hints, never confuse them
    # with a live blob whose content exceeded the evidence limit.
    for path, oid in candidates.difference(present.items()):
        if OID.fullmatch(oid) and run(("cat-file", "-t", oid), (0, 128)).strip() == b"blob":
            yield path, oid


def _assignment(line, key=""):
    """The same KEY=VALUE may be a line, a Compose list item or a JSON string."""
    # Only JSON fragments have structural braces; an env placeholder needs its closing brace.
    field = _FIELD.fullmatch(line.strip("{}, ") if line.startswith(("{", '"')) else line)
    if not field or field[2].startswith("//"):
        return key.casefold(), line.strip("'\"")
    key, value = field.groups()
    if value.startswith(("'", '"')):
        value = value[1:].rsplit(value[0], 1)[0]
    else:
        value = value.partition(" #")[0].partition(" ;")[0].strip().strip("'\"")
    return key.casefold(), value


def _records(text):
    """Canonical leaf assignments; comments, sections and delimiters carry no evidence."""
    if text.startswith(("{", "[")):
        try:
            stack = [("", json.loads(text))]
        except (ValueError, RecursionError):
            pass
        else:
            while stack:
                key, value = stack.pop()
                if isinstance(value, dict):
                    stack.extend(value.items())
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, str):
                            yield _assignment(item.strip(), key)
                        else:
                            stack.append((key, item))
                elif value is not None and value != "":
                    yield key.casefold(), str(value)
            return
    for line in text.splitlines():
        line = line.strip().removeprefix("- ").lstrip()
        if not line or line.startswith(("#", ";", "//", "[")) or not line.strip("[]{}(),"):
            continue
        yield _assignment(line)


def _facts(data):
    if b"\0" in data:
        return Counter()
    text = data.decode("utf-8-sig", "surrogateescape").strip()
    return Counter((key, value) for key, raw in _records(text) if (value := raw.strip()))


def _template(value):
    return value.casefold() in _GENERIC or (value.startswith("${") and value.endswith("}"))


def _secret_field(key):
    return (key.endswith(_SECRET) or key.startswith("secret_")
            or key == "pass" or key.endswith(("_pass", "-pass", ".pass")))


def _credential(value):
    # Compare the authenticated authority, not a public host or mutable URL options.
    if "://" in value:
        authority = re.split(r"[/?#]", value.partition("://")[2], maxsplit=1)[0]
        userinfo, _, host = authority.rpartition("@")
        if host and userinfo.partition(":")[2]:
            return authority
    if value.startswith("-----BEGIN ") and "PRIVATE KEY-----" in value:
        return value


def _evidence(facts):
    """Filter the numerator only. Short and numeric credentials need the same key."""
    body, secrets = Counter(), set()
    for pair, count in facts.items():
        key, value = pair
        if _template(value):
            continue
        option = (key.replace("_", "").replace("-", "").replace(".", "").endswith(_SCHEMA_KEYS)
                  or key.startswith(("enable_", "require_", "use_")))
        explicit = not option and _secret_field(key)
        portable = len(value) >= 4 and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", value)
        if portable:
            token = _credential(value)
            if token or explicit:
                secrets.add(token or value)
        if explicit or (portable and not option):
            body[pair] = count
    return body, secrets


class Origins:
    """One source can protect any number of destinations, even after an exact match."""

    def __init__(self, sources, read):
        self.names = defaultdict(set)
        for path, oid in sources:
            self.names[oid].add(path)
        self.read = read
        self.profiles = {}

    def _profile(self, oid):
        if oid not in self.profiles:
            raw = self.read(oid)
            if raw is None or len(raw) > CONTENT_LIMIT:
                self.profiles[oid] = None
            else:
                facts = _facts(raw)
                body, secrets = _evidence(facts)
                self.profiles[oid] = raw, facts, body, secrets, facts.total()
        return self.profiles[oid]

    def match(self, oid=None, *, load=None):
        """Return (hidden, plausible origin). A retained value alone need not be a rename."""
        if not self.names:
            return False, None
        if oid in self.names:
            names = self.names[oid]
            return True, next(iter(names)) if len(names) == 1 else None
        data = load() if load else self.read(oid)
        if data is None or len(data) > CONTENT_LIMIT:
            return True, None
        target = _facts(data)
        values = {_credential(v) or v for _, v in target if not _template(v)}
        hits = set()
        for source, names in self.names.items():
            profile = self._profile(source)
            if profile is None:
                return True, None
            raw, facts, body, secrets, total = profile
            if raw and (raw == data or b"\0" in raw and raw in data):
                hits.update(names)
                continue
            # Complete canonical equality can identify a single-field config,
            # but never infer a move from a template or schema alone.
            if body and facts == target:
                hits.update(names)
                continue
            shared = body & target
            common = shared.total()
            credential = not secrets.isdisjoint(values) or any(_secret_field(key) for key, _ in shared)
            opaque = any(not key for key, _ in shared) and (common > 1 or total == 1 and raw.strip() in data)
            # Partial overlap needs a majority of ALL source records. A credential
            # alone protects the content without necessarily claiming a rename.
            if 2 * common > total and (len(shared) >= 2 or credential or opaque):
                hits.update(names)
            elif credential:
                return True, None
        return bool(hits), next(iter(hits)) if len(hits) == 1 else None
