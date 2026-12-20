"""Versioned, text-only task relay. Never export a transcript or rewrite patch bytes."""

from contextlib import contextmanager, suppress
from hashlib import sha256
import json
import logging
import ntpath
import os
from pathlib import Path
import re
from secrets import token_hex
import shutil
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.parse import unquote, urlsplit, urlunsplit

from hyperade_adapter_base import utc_now
from hyperade_adapter_base.blocks import redact as redact_credentials
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop import is_plain_local
from hyperade_ops_dx.export_thread import _ARTIFACT, _PEM, _SECRET, _redact
from hyperade_protocol import (decode_json, encode_json, validate_adapter_id, validate_agent_event, validate_handoff,
                               validate_node_id)
from hyperade_protocol.validation import validate_handoff_remote, validate_handoff_text

try:
    from hyperade_git_diff.policy import is_sensitive_path
except ModuleNotFoundError:
    is_sensitive_path = None


MAX_HANDOFF_PATCH_BYTES = 16 << 20
MAX_HANDOFF_REQUEST_BYTES = MAX_HANDOFF_PATCH_BYTES + (256 << 10)
MAX_HANDOFF_RESPONSE_BYTES = 17 << 20  # v1 MCP client limit for prepare.
HANDOFF_LIMITS = {"prepare": 256 << 10, "apply": MAX_HANDOFF_REQUEST_BYTES}
HANDOFF_ORIGIN_HEADER = "X-HyperADE-Handoff-Origin"
_SCAN_ROWS = 2048
_SCAN_BYTES = 16 << 20
_PROJECTION_LIMIT = 200
_COMMAND_TOOLS = frozenset((
    "run_command", "exec_command", "shell", "bash", "terminal", "test", "pytest", "unittest", "run_tests",
    "command_execution", "commandexecution", "execute",  # Codex commandExecution and ACP execute
))
_VERIFICATION_NOTE = "tool_call status=ok does not prove test assertions passed"
_HOME_TAIL = re.compile(r"""(?:"~[/\\][^"\r\n]*"|'~[/\\][^'\r\n]*'|~[/\\][^\s"'<>|;,)\]}]*)""")
_OPTION_PATH = re.compile(
    r"""(?<![\w./\\-])(?P<outer>["'`]?)"""
    r"""(?:--?[A-Za-z][\w.-]*?(?<!\.)[:=]?|/[A-Za-z][\w.-]*?(?:[:=]|(?=["'`]?(?:[A-Za-z]:|\\))))"""
    r"""(?P<inner>["'`]?)(?:[A-Za-z]:|~)?[/\\]"""
)
_LISTS = ("done_items", "open_questions", "constraints")
_NODE_ARTIFACT = re.compile(r"""(?i)(?:https?://[^/\s]+)?/node/v1/artifacts/[^/\s]+/[^\s<>"')\]]+""")
_URL_USERINFO = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_MASK_URL = re.compile(
    r"""(?i)(?:https?|ssh|git)://[^\s"'`<>|;,)\]}]+"""
    r"""|(?<![A-Za-z0-9_:/\\.-])git@[^\s:@/\\]+:[^\s"'`<>|;,)\]}]+"""
)
_FILE_URL = re.compile(r"""(?i)\bfile://[^\s"'`<>|;,)\]}]+""")
_UNC_PATH = re.compile(r"""(?<![A-Za-z0-9_\\/])\\\\[^\\/\s"'`<>|;]+\\[^\s"'`<>|;,)\]}]+""")
_DRIVE_PATH = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s"'`<>|;,)\]}]+""")
_POSIX_ROOTS = (
    r"srv|opt|var|mnt|media|etc|root|tmp|private|Volumes|data|home|Users|"
    r"workspace|workspaces|proc|sys|run|usr/local/var"
)
_QUOTED_WIN_DQ = re.compile(r'(?i)"(?:file://[^"\r\n]+|\\\\[^\\/"\r\n]+\\[^"\r\n]+|[A-Za-z]:[\\/][^"\r\n]+)"')
_QUOTED_WIN_SQ = re.compile(r"(?i)'(?:file://[^'\r\n]+|\\\\[^\\/'\r\n]+\\[^'\r\n]+|[A-Za-z]:[\\/][^'\r\n]+)'")
_QUOTED_POSIX_DQ = re.compile(rf'(?i)"/+(?:(?:[^/"\r\n]+/)+[^/"\r\n]+|(?:{_POSIX_ROOTS}))"')
_QUOTED_POSIX_SQ = re.compile(rf"(?i)'/+(?:(?:[^/'\r\n]+/)+[^/'\r\n]+|(?:{_POSIX_ROOTS}))'")
_POSIX_GEN = re.compile(r"""(?<![A-Za-z0-9_~/.-])/+(?:[^\s/"'`<>|;,)\]}]+/)+[^\s/"'`<>|;,)\]}]+""")
_POSIX_PATH = re.compile(
    rf"""(?<![A-Za-z0-9_~/.-])/(?:(?:{_POSIX_ROOTS})/[^\s"'`<>|;,)\]}}]+|(?:{_POSIX_ROOTS})(?![A-Za-z0-9_./-]))"""
)


class HandoffError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _strip_root(text, root):
    if root is None or not text:
        return text
    raw = os.fspath(root)
    candidates = []
    for item in (raw, os.path.abspath(raw), os.path.realpath(raw)):
        cleaned = item.rstrip("/\\")
        if cleaned and not re.fullmatch(r"[A-Za-z]:", cleaned) and cleaned not in candidates:
            candidates.append(cleaned)
    candidates.sort(key=len, reverse=True)
    for prefix in candidates:
        parts = [re.escape(part) for part in re.split(r"[/\\]+", prefix) if part]
        if not parts:
            continue
        leading = r"\\\\+" if prefix.startswith("\\\\") else (r"[/\\]+" if prefix.startswith(("/", "\\")) else "")
        joined = leading + r"[/\\]+".join(parts)
        flags = re.I if os.name == "nt" or re.match(r"^[A-Za-z]:", prefix) else 0
        q_dq = rf'(?<!\\)"{joined}(?:[/\\]+(?P<rel>[^"\r\n]*))?"'
        text = re.sub(q_dq, lambda m: '"' + ((m.group("rel") or "").replace("\\", "/").strip("/") or ".") + '"', text, flags=flags)
        q_sq = rf"(?<!\\)'{joined}(?:[/\\]+(?P<rel>[^'\r\n]*))?'"
        text = re.sub(q_sq, lambda m: "'" + ((m.group("rel") or "").replace("\\", "/").strip("/") or ".") + "'", text, flags=flags)
        pattern = rf"""(?<![A-Za-z0-9_/\\]){joined}(?:[/\\]+(?P<rel>[^\s"'`<>|;,)\]}}]*)|(?![A-Za-z0-9_.-]))"""
        text = re.sub(pattern, lambda m: (m.group("rel") or "").replace("\\", "/").strip("/") or ".", text, flags=flags)
    return text


def _redact_options(text):
    """Mask attached absolute arguments before route masking or clipping."""
    parts, start = [], 0
    while match := _OPTION_PATH.search(text, start):
        quote = match["inner"] or match["outer"]
        parts.extend((text[start:match.end("inner")], "<path>"))
        end = match.end()
        while end < len(text) and text[end] not in "\r\n":
            char = text[end]
            if char in "\\^" and end + 1 < len(text) and text[end + 1] not in "\r\n":
                end += 2  # An escaped space or delimiter is still part of the argument.
            elif char == quote or not quote and (char.isspace() or char in "\"'`<>|;"):
                break
            else:
                end += 1
        start = end
    parts.append(text[start:])
    return "".join(parts)


def _scrub_tail(part):
    if not part:
        return part
    part = _redact_options(part)
    part = _FILE_URL.sub("<path>", part)
    part = _UNC_PATH.sub("<path>", part)
    part = _DRIVE_PATH.sub("<path>", part)
    part = _redact(part)
    part = _POSIX_GEN.sub("<path>", part)
    return _POSIX_PATH.sub("<path>", part)


def _clean_safe(value, *, depth=0):
    value = _URL_USERINFO.sub(r"\1", value)
    head, hash_sep, frag = value.partition("#")
    base, q_sep, query = head.partition("?")
    base = redact_credentials(_SECRET.sub("[REDACTED]", _PEM.sub("[REDACTED]", base)))
    base = _FILE_URL.sub("<path>", _DRIVE_PATH.sub("<path>", _UNC_PATH.sub("<path>", base)))
    if q_sep:
        query = _SECRET.sub("[REDACTED]", "?" + query).lstrip("?")
        parts = []
        for item in query.split("&"):
            if item == "[REDACTED]":
                parts.append(item)
                continue
            key, eq, val = item.partition("=")
            if eq and depth < 3 and _MASK_URL.fullmatch(val):
                parts.append(f"{key}={_clean_safe(val, depth=depth + 1)}")
                continue
            if eq and "%" in val:
                decoded = unquote(val)
                if (_FILE_URL.search(decoded) or _UNC_PATH.search(decoded) or _DRIVE_PATH.search(decoded)
                        or (decoded.startswith("/") and (_POSIX_GEN.fullmatch(decoded) or _POSIX_PATH.fullmatch(decoded)))):
                    parts.append(f"{key}=<path>")
                    continue
            parts.append(_scrub_tail(item))
        query = "&".join(parts)
    if hash_sep:
        frag = _scrub_tail(frag)
    return f"{base}{q_sep}{query}{hash_sep}{frag}"


def _clean(text, root=None):
    if not text:
        return text
    text = _NODE_ARTIFACT.sub("[attachment]", _ARTIFACT.sub("[attachment]", text))
    sentinel = "HYPMASK"
    while sentinel in text:
        sentinel += "Z"
    saved = {}

    def mask(match):
        token = f"{sentinel}{len(saved)}E"
        saved[token] = _clean_safe(match.group(0))
        return token

    # Mask URLs first, then scrub repo root and Windows/file/UNC paths BEFORE masking /api/ paths
    # so inputs like D:/api/private/report.txt can never masquerade as virtual API routes.
    # Stop API path masking before '?', '#', and any already-emitted sentinel so placeholders never nest.
    api_re = re.compile(
        rf"""(?i)(?<![A-Za-z0-9_~:/\\.-])(?:/(?:api|node/v1|ext)/(?:(?!{sentinel})[^\s"'`<>|;,)\]}}?#])*|/dev/null(?![A-Za-z0-9_./-]))"""
    )
    text = _MASK_URL.sub(mask, text)
    text = _redact_options(text)
    text = _strip_root(text, root)
    text = _QUOTED_WIN_DQ.sub('"<path>"', text)
    text = _QUOTED_WIN_SQ.sub("'<path>'", text)
    text = _FILE_URL.sub("<path>", text)
    text = _UNC_PATH.sub("<path>", text)
    text = _DRIVE_PATH.sub("<path>", text)
    text = api_re.sub(mask, text)
    text = _redact(text)
    text = _QUOTED_POSIX_DQ.sub('"<path>"', text)
    text = _QUOTED_POSIX_SQ.sub("'<path>'", text)
    text = _POSIX_GEN.sub("<path>", text)
    text = _POSIX_PATH.sub("<path>", text)
    if saved:
        restore = re.compile(rf"{sentinel}(?:0|[1-9][0-9]*)E")
        text = restore.sub(lambda m: saved.get(m.group(0), m.group(0)), text)
    return text


def sanitize_repo_remote(remote: str, root=None) -> str:
    """Keep a comparable, credential-free origin; never send a local filesystem path."""
    value = remote.strip()
    try:
        if "://" in value:
            url = urlsplit(value)
            if url.hostname:
                value = urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
        else:
            # Git also accepts the scp-like user@host:path spelling (never helper::remote).
            value = re.sub(r"^[^/@:\\\s]+@(?=[^/\\\s:]+:(?!:))", "", value)
        if _clean(value) == value:
            return validate_handoff_remote(value)
    except ValueError:
        pass
    # Resolve relative origins against their checkout, never the node's cwd.
    if root is not None and "://" not in value:
        value = os.path.abspath(os.path.join(root, value))
    return "redacted:" + sha256(value.encode()).hexdigest()


def _unsafe():
    return HandoffError(400, "sensitive_patch_file", "Patch contains a sensitive or unsafe path")


def _binary_patch():
    return HandoffError(400, "invalid_request", "Only UTF-8 text patches are supported")


def _check_name(name):
    from hyperade_git_ops.worktree import _protected

    if _protected(name) or is_sensitive_path and is_sensitive_path(name):
        raise _unsafe()
    for part in name.split("/"):
        if (not plain_segment(part) or sensitive_segment(part) or part.casefold().startswith(".env")
                or part.casefold() in ("secrets.json", "notify.json") or "~" in part):
            raise _unsafe()
    return name


def _project_file(path, root_sha256):
    """Only relativize an absolute path under the Node-confirmed checkout, never the Hub's cwd."""
    path = path.replace("\\", "/")
    if len(path) > 4096 or path.startswith("//") or is_sensitive_path is None:
        return None
    windows = re.match(r"^[A-Za-z]:/", path)
    if windows or path.startswith("/"):
        parts = path.split("/")
        if not root_sha256 or ".." in parts or is_sensitive_path(path) or any(map(sensitive_segment, parts)):
            return None
        # Match prepare_handoff's root digest in one pass, without resolving remote paths on the Hub.
        digest = sha256()
        for i, part in enumerate(parts[:-1]):
            if i:
                digest.update(b"\\" if windows else b"/")
            digest.update((ntpath.normcase(part) if windows else part).encode())
            if i and digest.hexdigest() == root_sha256:
                path = "/".join(parts[i + 1:])
                break
        else:
            return None
    name = path.removeprefix("./")
    with suppress(HandoffError):
        if _clean(name) == name:
            return _check_name(name)
    return None


def _project_text(value):
    if _OPTION_PATH.search(value) and re.search(r"""["'`]|[\\^][\s"'`<>|;&(),)\]}]""", value):
        return ""  # Do not infer shell quoting for command provenance.
    # _clean applies _redact, which can leave a home-relative suffix. Don't export that suffix either.
    return _HOME_TAIL.sub("<path>", _clean(value))[:512]


def _handoff_window(store, node_id, adapter_id, thread_id, generation):
    """Snapshot the newest matching Hub rows. Non-block events count only towards the range."""
    rows = []
    remaining = _SCAN_BYTES
    with store.transaction() as db:
        for seq, raw in db.execute(
            """SELECT seq, CASE WHEN type='turn.block' THEN CAST(payload_json AS BLOB) END
               FROM events WHERE node_id=? AND adapter_id=? AND thread_id=? AND node_generation=?
               AND local_only=0 ORDER BY seq DESC LIMIT ?""",
            (node_id, adapter_id, thread_id, generation, _SCAN_ROWS),
        ):
            remaining -= len(raw or b"")
            if remaining < 0:
                break
            rows.append((seq, raw))
    return rows


def project_handoff_provenance(store, node_id, adapter_id, thread_id, node_generation, *, root_sha256=None,
                               response=None):
    """Hub-only evidence, never part of the v1 handoff or the receiving agent's prompt."""
    result = dict(from_seq=None, to_seq=None, files=[], verifications=[])
    if store is None or node_generation is None:
        return result
    rows = _handoff_window(store, node_id, adapter_id, thread_id, node_generation)
    if not rows:
        return result
    result.update(from_seq=rows[-1][0], to_seq=rows[0][0])
    files, calls = {}, set()
    checks = result["verifications"]
    newest_first = []
    # Newest first: later upserts (including errors) supersede earlier statuses within a turn.
    for seq, raw in rows:
        if raw is None:
            continue
        try:
            event = decode_json(raw)
            if not isinstance(event, dict) or event.get("type") != "turn.block":
                continue
            payload = validate_agent_event(dict(event, seq=seq))["payload"]
        except ValueError:
            continue
        block = payload["block"]
        if block["kind"] == "file_change" and len(files) < _PROJECTION_LIMIT:
            path = _project_file(block["path"], root_sha256)
            if path and path not in files:
                files[path] = block["status"]
                newest_first.append("files")
        elif block["kind"] == "tool_call" and len(checks) < _PROJECTION_LIMIT:
            key = payload["turn_id"], block["call_id"]
            if key in calls:
                continue
            calls.add(key)
            if block["status"] != "ok" or block["name"].lower() not in _COMMAND_TOOLS:
                continue
            checks.append(dict(call_id=_project_text(block["call_id"]), name=_project_text(block["name"]),
                               status=block["status"], summary=_project_text(block.get("summary", "")),
                               note=_VERIFICATION_NOTE))
            newest_first.append("verifications")
    result["files"] = [dict(path=path, status=status) for path, status in files.items()]
    if response is not None and newest_first:
        # Measure with the Hub's wire codec once, then remove the oldest entry across both lists.
        size = len(encode_json(dict(response, provenance=result)))
        for kind in reversed(newest_first):
            if size <= MAX_HANDOFF_RESPONSE_BYTES - 1024:
                break
            entries = result[kind]
            size -= len(encode_json(entries.pop()))
            if entries:
                size -= 1  # Array separator.
    result["files"].reverse()
    checks.reverse()
    return result


def _headers(patch):
    # A removed "-- option" or an added "++ counter" is not a file header.
    # Walk lines lazily rather than expanding a many-line 16 MiB patch into a list.
    old = new = 0
    for line in re.finditer(r"(?m)^([^\n]).*", patch):
        if (old or new) and line[1] in " +-":
            old -= line[1] != "+"
            new -= line[1] != "-"
            if min(old, new) < 0:
                raise HandoffError(400, "invalid_request", "Invalid patch hunk")
            continue
        text = line[0].removesuffix("\r")
        if hunk := re.match(r"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@", text):
            old, new = (int(n or 1) for n in hunk.groups())
        else:
            yield text


def inspect_patch_paths(patch: str) -> list[str]:
    """Read both sides, including mode-only changes. Never interpret shell escapes."""
    paths = {}

    def add(name):
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1]
        # C-escaped names (including octal-encoded traversal) fail closed. Our
        # own Git invocation emits UTF-8 and always uses the a/ and b/ prefixes.
        if name.startswith(("a/", "b/")):
            name = name[2:]
        paths[_check_name(name)] = None

    if "\0" in patch:
        raise _binary_patch()
    for line in _headers(patch):
        # Export uses --no-renames. Git's numstat would omit the source path.
        if re.match(r"(?:rename|copy|(?:dis)?similarity\s+index)\b", line):
            raise _unsafe()
        mode = re.match(r"(?:(?:new file|deleted file|old|new) mode\b|index\s+\S+(?=\s))\s*(.*)", line)
        if mode and mode[1] not in ("100644", "100755"):
            raise _unsafe()
        if line == "GIT binary patch" or line.startswith(("Binary files ", "Files ")) and line.endswith(" differ"):
            raise _binary_patch()
        match = re.fullmatch(r"(diff --git|---|\+\+\+)[ \t]+(.*)", line)
        if not match:
            continue
        header, value = match.groups()
        if header == "diff --git":
            # Git does not quote a space in an otherwise plain filename.
            mid = len(value) // 2
            if value.startswith("a/") and value[mid:mid + 3] == " b/" and value[2:mid] == value[mid + 3:]:
                add(value[:mid])
                continue
            pair = re.split(r' (?="?b/)', value, maxsplit=1)
            if len(pair) != 2:
                pair = value.split(" ", 1)
            if len(pair) != 2:
                raise _unsafe()
            for name in pair:
                add(name)
        else:
            name = value.partition("\t")[0]
            if name != "/dev/null":
                add(name)
    return list(paths)


def _patch_bytes(patch):
    if not isinstance(patch, str):
        raise HandoffError(400, "invalid_request", "Expected a text patch")
    raw = patch.encode("utf-8")
    if len(raw) > MAX_HANDOFF_PATCH_BYTES:
        raise HandoffError(413, "patch_too_large", "Patch exceeds 16 MiB")
    return raw


def _inspect(handoff, patch, root=None):
    warnings = []
    scrub = (lambda value: _clean(value, root)) if root is not None else _clean

    def field(key, text, clean=scrub):
        result = clean(text)
        if result != text:
            warnings.append(f"Redacted {key}")
        return result

    repo = handoff["repo_ref"]
    remote = field("repo_ref.remote", repo["remote"], lambda value: sanitize_repo_remote(value, root))
    clean = dict(handoff, repo_ref=dict(repo, remote=remote))
    validate_handoff(clean)
    clean["repo_ref"]["branch"] = field("repo_ref.branch", repo["branch"])
    clean["next_step"] = field("next_step", handoff["next_step"])
    for key in _LISTS:
        clean[key] = [field(f"{key}[{i}]", text) for i, text in enumerate(handoff[key])]
    paths = []
    if patch is not None:
        paths = inspect_patch_paths(patch)
        if scrub(patch) != patch:
            warnings.append("Possible secrets or private data in patch; review before sharing. Patch is unchanged.")
    return validate_handoff(clean), paths, warnings


def redact_handoff(handoff: dict, patch: str | None = None, *, root=None) -> tuple[dict, str | None, list[str]]:
    if patch is not None:
        _patch_bytes(patch)
    clean, _, warnings = _inspect(handoff, patch, root)
    return clean, patch, warnings


def verify_patch(handoff: dict, patch: str | None) -> bytes | None:
    raw = None if patch is None else _patch_bytes(patch)
    digest = None if raw is None else sha256(raw).hexdigest()
    if digest != handoff["patch_sha256"] or len(raw or b"") != handoff["patch_bytes"]:
        raise HandoffError(409, "patch_sha256_mismatch", "Patch does not match its digest and byte count")
    return raw


def build_relay_prompt(handoff: dict) -> str:
    validate_handoff(handoff)
    fields = ("repo_ref", "done_items", "next_step", "open_questions", "constraints")
    context = {key: handoff[key] for key in fields}
    return "Continue this task from its handoff:\n" + json.dumps(
        context, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def decode_handoff_request(action, body, *, hub=False):
    limit = HANDOFF_LIMITS[action]
    if len(body) > limit:
        raise HandoffError(413, "payload_too_large", "Handoff request exceeds size limit")
    args = decode_json(body, max_bytes=limit)
    if not isinstance(args, dict):
        raise ValueError("Expected handoff parameters")
    prepare = action == "prepare"
    selector = "node_id" if prepare else "target_node_id"
    required = {"adapter_id", "thread_id", "done_items", "next_step"} if prepare else {
        "adapter_id", "workspace_id", "handoff"}
    flags = {"include_patch"} if prepare else {"use_worktree", "allow_base_mismatch"}
    optional = {"workspace_id", "open_questions", "constraints"} if prepare else {"patch"}
    if hub:
        validate_node_id(args.get(selector))
        required.add(selector)
    if (not required <= args.keys() or args.keys() - required - optional - flags
            or any(type(args[key]) is not bool for key in flags & args.keys())):
        raise ValueError("Invalid handoff parameters")
    validate_adapter_id(args["adapter_id"])
    for key in ("thread_id", "workspace_id"):
        if key in args and (not isinstance(args[key], str) or not args[key].strip()):
            raise ValueError("Invalid handoff identifier")
    if prepare:
        validate_handoff_text(args)
    else:
        args.setdefault("use_worktree", True)
        if args.get("patch") is not None:
            _patch_bytes(args["patch"])
        if hub:
            validate_handoff(args["handoff"])
    return args


def decode_prepared_handoff(body):
    """Keep Node-only origin metadata separate; a Node cannot supply Hub evidence."""
    data = decode_json(body, max_bytes=MAX_HANDOFF_REQUEST_BYTES)
    if not isinstance(data, dict):
        raise ValueError("Expected handoff response")
    result = dict(handoff=validate_handoff(data.get("handoff")), patch=data.get("patch"),
                  warnings=data.get("warnings", []))
    return result, data.get("source_workspace_id"), data.get("source_root_sha256")


def _repository(root):
    from hyperade_git_ops.runner import Git

    if not is_plain_local(root) or not (is_plain_local(root / ".git") or is_plain_local(root / ".git", file=True)):
        raise HandoffError(400, "not_git_repository", "Expected a local Git workspace root")
    git = Git(root)
    # Use the runner's write-side repository and gitdir checks even for export.
    head = git._write(("rev-parse", "HEAD")).decode().strip()
    branch = git._exec(("rev-parse", "--abbrev-ref", "HEAD")).decode().strip()
    remote = git._exec(("remote", "get-url", "origin"), codes=(0, 2)).decode().rstrip("\r\n")
    return git, dict(remote=remote, branch=branch, base_commit=head)


def _local_file(root, name):
    path = root / _check_name(name)
    if os.path.lexists(path):
        if not is_plain_local(path, file=True) or path.lstat().st_nlink != 1:
            raise _unsafe()
        return path
    parent = next(p for p in path.parents if os.path.lexists(p))
    if not is_plain_local(parent):
        raise _unsafe()
    return None


def _diff(git, *paths):
    # Check tracked names before asking Git to print any file contents. No
    # external diff, text conversion, submodule recursion or implicit prefixes.
    args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--no-renames",
            "--submodule=short", "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/")
    if paths:
        args = ("--literal-pathspecs", *args)
    names = git._exec((*args, "--name-only", "-z", "HEAD", "--", *paths))
    for name in filter(None, names.decode().split("\0")):
        _local_file(git.root, name)
    return git._exec(("-c", "core.quotePath=false", *args, "HEAD", "--", *paths), limit=MAX_HANDOFF_PATCH_BYTES)


def prepare_handoff(app, args, *, include_workspace=False, caller_id="local"):
    aid, tid = args["adapter_id"], args["thread_id"]
    adapter = app._adapter(aid)
    thread = adapter.get_thread(tid)
    bound = app._thread_workspace(adapter, tid, thread)
    if bound is not None:
        ws, root = bound
        if "workspace_id" in args:
            _, requested = app._git_workspace(aid, args["workspace_id"])
            if os.path.normcase(os.path.realpath(requested)) != os.path.normcase(os.path.realpath(root)):
                raise HandoffError(409, "repo_ref_mismatch", "Requested workspace differs from thread workspace")
    elif "workspace_id" in args:
        ws, root = app._git_workspace(aid, args["workspace_id"])
    else:
        raise HandoffError(400, "invalid_request", "Thread has no workspace; specify workspace_id")
    turns = thread.get("turn_count")
    if turns is None:
        turns = sum(m.get("role") == "user" for m in thread.get("messages", ()))
    git, repo = _repository(root)
    raw = _diff(git) if args.get("include_patch") else b""
    if args.get("include_patch") and git.run("rev-parse", "HEAD").decode().strip() != repo["base_commit"]:
        raise HandoffError(409, "repo_ref_mismatch", "Workspace changed during handoff")
    handoff = dict(schema_version=1, handoff_id=token_hex(16), created_at=utc_now(), repo_ref=repo,
                   patch_sha256=sha256(raw).hexdigest() if raw else None, patch_bytes=len(raw),
                   done_items=args["done_items"], next_step=args["next_step"],
                   open_questions=args.get("open_questions", []), constraints=args.get("constraints", []),
                   source_summary=dict(adapter_id=aid, turn_count=turns))
    clean, patch, warnings = redact_handoff(handoff, raw.decode() if raw else None, root=root)
    # Only record/expose a verified same-workspace origin when the thread is authoritatively bound on Node.
    if bound is not None and hasattr(app, "record_handoff_origin"):
        app.record_handoff_origin(clean["handoff_id"], root, caller_id, clean["repo_ref"], clean["patch_sha256"])
    result = dict(handoff=clean, patch=patch, warnings=warnings)
    if bound is not None and include_workspace and isinstance(ws, dict) and isinstance(ws.get("id"), str) and ws["id"]:
        result["source_workspace_id"] = ws["id"]
        result["source_root_sha256"] = sha256(os.path.normcase(os.path.realpath(root)).encode()).hexdigest()
    return result


def _file_sha256(path):
    if path is None:
        return None
    digest = sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.digest()


@contextmanager
def _patch_checkout(git, raw, paths, *, reuse_warnings=None):
    """Hold a rollback copy of just the touched files until the turn is accepted."""
    if not raw:
        yield
        return
    with TemporaryFile() as stream, TemporaryDirectory() as folder:
        stream.write(raw)
        stream.seek(0)
        args = ("apply", "-p1", "--whitespace=nowarn")
        # Git's own parser must agree with our headers. Do not let Git read
        # or overwrite a link, or let a fake header select a rollback file.
        stats = git._write((*args, "--numstat", "-z", "--"), stdin=stream)
        actual = set()
        for row in filter(None, stats.decode().split("\0")):
            added, deleted, name = row.split("\t", 2)
            if "-" in (added, deleted):
                raise _binary_patch()
            actual.add(name)
        if not actual or actual != set(paths):
            raise _unsafe()
        stage = Path(folder) / "stage"
        stage.mkdir()
        copies, missing = {}, set()
        for i, name in enumerate(paths):
            target = git.root / name
            if _local_file(git.root, name):
                backup = shutil.copy2(target, Path(folder) / str(i))
                staged = stage / name
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup, staged)
            else:
                backup = None
                for parent in target.parents:
                    if parent.exists():
                        break
                    missing.add(parent)
            copies[name] = backup, _file_sha256(backup)
        if reuse_warnings is not None:
            # --check emits numstat only on success. Check the whole patch
            # before even a forward-applicable insertion can be duplicated.
            stream.seek(0)
            present = git._exec((*args, "--reverse", "--check", "--numstat", "-z", "--"),
                                stdin=stream, codes=(0, 1))
            # Git only warns on a mode mismatch. Require the exact scoped
            # export instead of treating a reversible mode swap as proof.
            if present and (b"\nold mode " not in raw or _diff(git, *paths) == raw):
                reuse_warnings.append("Patch already applied in this workspace; skipped reapplication.")
                yield  # No live write: a rejected turn owns nothing to roll back.
                return
        # Compute expected post-apply digests in a private staging tree so an
        # edit racing immediately after live `git apply` cannot mask itself.
        stream.seek(0)
        git.at(stage)._exec((*args, "--"), stdin=stream)
        after = {name: _file_sha256(stage / name if (stage / name).exists() else None) for name in paths}
        applied = False
        try:
            stream.seek(0)
            git._write((*args, "--check", "--"), stdin=stream)
            stream.seek(0)
            git._write((*args, "--"), stdin=stream)
            applied = True
            for name in paths:
                if _file_sha256(_local_file(git.root, name)) != after[name]:
                    raise HandoffError(409, "conflict", "Could not verify all patched files")
            yield
        except BaseException:
            conflict = False
            for name, (backup, before) in copies.items():
                target = git.root / name
                try:
                    current = _file_sha256(_local_file(git.root, name))
                    if not applied:
                        # A failed Git invocation owns no changes we can safely undo.
                        conflict |= current != before
                    elif name not in after or current != after[name]:
                        conflict = True
                    elif backup is None:
                        target.unlink(missing_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(backup, target)
                except (HandoffError, OSError):
                    conflict = True
            if applied:
                for parent in sorted(missing, key=lambda p: len(p.parts), reverse=True):
                    with suppress(OSError):
                        if is_plain_local(parent):
                            parent.rmdir()  # Only empty directories.
            if conflict:
                raise HandoffError(409, "conflict", "Workspace changed during handoff; rollback incomplete") from None
            raise


def apply_handoff(app, args, *, caller_id="local"):
    # No workspace lookup, Git command or worktree allocation before integrity.
    use_worktree = args.get("use_worktree", True)
    if type(use_worktree) is not bool:
        raise ValueError("Invalid handoff parameters")
    handoff = validate_handoff(args["handoff"])
    patch = args.get("patch")
    raw = verify_patch(handoff, patch)
    aid, wid = args["adapter_id"], args["workspace_id"]
    app._require_configured(aid)
    _, root = app._git_workspace(aid, wid)
    if not use_worktree and not (
        hasattr(app, "verify_handoff_origin")
        and app.verify_handoff_origin(handoff["handoff_id"], root, caller_id,
                                      handoff["repo_ref"], handoff["patch_sha256"])
    ):
        raise HandoffError(409, "worktree_isolation_required",
                           "Isolated worktree is required unless same-workspace reuse is verified")
    _, repo = _repository(root)
    expected = handoff["repo_ref"]
    origin = sanitize_repo_remote(repo["remote"], root)
    mismatch = repo["base_commit"] != expected["base_commit"] or origin != expected["remote"]
    if mismatch and not args.get("allow_base_mismatch"):
        raise HandoffError(409, "repo_ref_mismatch", "Workspace origin or HEAD differs from the handoff")
    clean, paths, warnings = _inspect(handoff, patch, root)
    if mismatch:
        warnings.append("Applying to a different origin or base commit by explicit request")
    created = None

    def checkout(actual):
        # NodeApp runs this inside the same exclusive lease as start_turn.
        if actual != (Path(created["path"]) if created else root):
            raise HandoffError(409, "repo_ref_mismatch", "Workspace changed during handoff")
        git, current = _repository(actual)
        if (current["base_commit"] != repo["base_commit"]
                or sanitize_repo_remote(current["remote"], root) != origin):
            raise HandoffError(409, "repo_ref_mismatch", "Workspace changed during handoff")
        return _patch_checkout(git, raw, paths, reuse_warnings=None if use_worktree else warnings)

    try:
        if use_worktree:
            task = "ho-" + clean["handoff_id"][:12].lower()
            created = app.worktrees(aid, wid, "create", task_id=task, base_ref=repo["base_commit"])
        target = created["workspace_id"] if created else wid
        turn = app.start_turn(aid, dict(workspace_id=target, prompt=build_relay_prompt(clean)),
                              prepare_workspace=checkout)
    except BaseException:
        if created:
            # Never force deletion: a concurrent local change must survive.
            try:
                app.worktrees(aid, wid, "delete", task_id=task, delete_branch=True)
            except Exception:
                logging.getLogger(__name__).warning("Could not remove the failed handoff worktree")
        raise
    result = dict(handoff_id=clean["handoff_id"], workspace_id=target, thread_id=turn["thread_id"], warnings=warnings)
    if created:
        result["worktree_branch"] = created["branch"]
    if turn.get("turn_id"):
        result["turn_id"] = turn["turn_id"]
    return result
