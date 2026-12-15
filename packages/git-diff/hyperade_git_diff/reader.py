"""Read Git metadata first; request patches only for validated files."""

import codecs
import difflib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

from .policy import is_sensitive_path, relative_path, target_info, workspace_path

_METADATA_LIMIT = 16 * 1024 * 1024
_UNTRACKED_LIMIT = 1024 * 1024
# Leave space below 1 MiB for the node's workspace fields, well below the Hub's 4 MiB.
_JSON_LIMIT = (1 << 20) - (64 << 10)
_CONFLICT = frozenset(("DD", "AU", "UD", "UA", "DU", "AA", "UU"))
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
         "--submodule=short", "--ignore-submodules=all", "--find-renames",
         "--src-prefix=a/", "--dst-prefix=b/")
_FILTER = r"^filter\..*\.(clean|smudge|process|required)$"
_PATCH_HEADER = re.compile(rb"(?m)^(?:diff --|\* Unmerged path )[^\n]*")


class GitReadError(RuntimeError):
    """Git could not safely complete the read."""


class _Git:
    def __init__(self, root, timeout):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid Git timeout")
        self.root = root
        self.deadline = time.monotonic() + timeout
        executable = shutil.which("git.exe" if os.name == "nt" else "git")
        self.available = bool(executable)
        resolved = root.resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C", GIT_OPTIONAL_LOCKS="0",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_NO_LAZY_FETCH="1", GIT_CEILING_DIRECTORIES=str(resolved.parent))
        self.command = []
        if executable:
            exe = Path(executable).resolve()
            if exe.is_relative_to(resolved):
                raise GitReadError("Git executable cannot come from the workspace")
            self.command = [str(exe), "--no-pager", "--literal-pathspecs", "--no-replace-objects",
                            "-c", "core.quotepath=false", "-c", "diff.mnemonicPrefix=false",
                            "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]

    def run(self, *args, cap=_METADATA_LIMIT, prefix=False, codes=(0,)):
        """Drain stdout in bounded chunks under the shared wall-clock deadline."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitReadError("Git read timed out")
        out = bytearray()
        overflow = False
        read_error = False
        try:
            with subprocess.Popen(self.command + list(args), cwd=self.root, env=self.env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as proc:
                def drain():
                    nonlocal overflow, read_error
                    try:
                        while chunk := proc.stdout.read1(65536):
                            space = cap - len(out)
                            out.extend(chunk[:space])
                            if len(chunk) > space:
                                overflow = True
                                if not prefix:
                                    proc.kill()
                                    return
                    except OSError:
                        read_error = True

                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                reader.join(max(0, self.deadline - time.monotonic()))
                if reader.is_alive():
                    proc.kill()
                    reader.join()
                    raise GitReadError("Git read timed out")
                try:
                    code = proc.wait(timeout=max(0, self.deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise GitReadError("Git read timed out") from None
        except OSError:
            raise GitReadError("Git read failed") from None
        if overflow and not prefix:
            raise GitReadError("Git metadata exceeded its safety limit")
        if read_error or code not in codes:
            raise GitReadError("Git read failed")
        return code, bytes(out), overflow

    def prepare(self):
        if not self.available or not (self.root / ".git").exists():
            return False
        code, inside, _ = self.run("rev-parse", "--is-inside-work-tree", codes=(0, 128))
        if code or inside.strip() != b"true":
            return False
        _, raw, _ = self.run("rev-parse", "--show-toplevel")
        try:
            if not os.path.samefile(Path(os.fsdecode(raw.rstrip(b"\r\n"))), self.root):
                return False
        except OSError:
            return False
        # Clean/process filters can run from status as well as diff. Disable every
        # configured driver before issuing either command.
        _, raw, _ = self.run("config", "--null", "--name-only", "--get-regexp", _FILTER, codes=(0, 1))
        for item in set(raw.split(b"\0")) - {b""}:
            key = os.fsdecode(item)
            if not re.fullmatch(_FILTER, key) or any(c in key for c in "=\r\n"):
                raise GitReadError("Unsafe Git filter configuration")
            self.command += ["-c", key + ("=false" if key.endswith(".required") else "=")]
        return True

    def head(self):
        _, raw, _ = self.run("rev-parse", "--verify", "--quiet", "HEAD", codes=(0, 1))
        return raw.strip().decode("ascii") or None


def _fields(raw):
    return raw.removesuffix(b"\0").split(b"\0") if raw else []


def _status(git, *, untracked="all"):
    _, raw, _ = git.run("status", "--porcelain=v1", "-z", "-b", f"--untracked-files={untracked}",
                        "--ignore-submodules=all", "--renames", "--")
    records = iter(_fields(raw))
    header = next(records, b"")[3:].decode("utf-8", "replace")
    for begin in ("No commits yet on ", "Initial commit on "):
        if header.startswith(begin):
            header = header[len(begin):]
            break
    branch = None if header in ("", "HEAD (no branch)") else header.split("...", 1)[0]
    entries = []
    for entry in records:
        index, worktree = entry[:2].decode("ascii")
        path = os.fsdecode(entry[3:])
        old = os.fsdecode(next(records)) if index in "RC" or worktree in "RC" else None
        entries.append((path, old, index, worktree))
    return branch, entries


def _safe(git, path):
    if is_sensitive_path(path):
        return False
    try:
        if path != relative_path(path):
            return False
        target_info(git.root, path)
        return True
    except (ValueError, OSError):
        return False


def _limit(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("Invalid Git output limit")
    return value


def _json_size(value):
    # Match the compact UTF-8 wire encoding, including escapes, without a protocol dependency.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def workspace_summary(workspace, *, max_files=200, timeout=3.0) -> dict:
    _limit(max_files)
    git = _Git(workspace_path(workspace), timeout)
    repo = git.prepare()
    counts = dict(staged=0, unstaged=0, untracked=0, conflicted=0)
    result = dict(git_available=git.available, is_git_repo=repo, branch=None, head=None,
                  unborn=False, dirty=False, counts=counts, files=[], truncated=False)
    if not repo:
        return result
    head = git.head()
    branch, entries = _status(git)
    result.update(branch=branch, head=head, unborn=head is None, dirty=bool(entries),
                  truncated=len(entries) > max_files)
    for _, _, x, y in entries:
        if x + y == "??":
            counts["untracked"] += 1
        elif x + y in _CONFLICT:
            counts["conflicted"] += 1
        else:
            counts["staged"] += x != " "
            counts["unstaged"] += y != " "
    remaining = _JSON_LIMIT - _json_size(result)
    if remaining < 0:
        result.update(branch=None, head=None, truncated=True)
        return result
    for path, old, x, y in entries[:max_files]:
        row = dict(path=path, orig_path=old, index_status=x, worktree_status=y,
                   redacted=not (_safe(git, path) and (old is None or _safe(git, old))))
        remaining -= _json_size(row) + 1
        if remaining < 0:
            result["truncated"] = True
            break
        result["files"].append(row)
    return result


def _candidates(git, rev):
    _, raw, _ = git.run(*_DIFF, "--raw", "-z", *rev, "--")
    records = iter(_fields(raw))
    for meta in records:
        old_mode, new_mode, _, _, status = meta[1:].split()
        path = os.fsdecode(next(records))
        old = None
        if status.startswith((b"R", b"C")):
            old, path = path, os.fsdecode(next(records))
        indirect = old_mode in (b"120000", b"160000") or new_mode in (b"120000", b"160000")
        yield path, old, indirect


def _clip(raw, budget, overflow=False):
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    result = decoder.decode(raw[:budget], final=not (overflow or len(raw) > budget))
    output = result.encode("utf-8")
    return (output[:budget].decode("utf-8", "ignore"),
            overflow or len(raw) > budget or len(output) > budget)


def _tracked_stats(git, rev, entries):
    if not entries:
        return
    _, stats, _ = git.run(*_DIFF, "--numstat", "-z", *rev, "--")
    records = iter(_fields(stats))
    for record in records:
        a, d, path = record.split(b"\t", 2)
        old = None
        if not path:  # -z rename/copy stores both names as following fields.
            old, path = os.fsdecode(next(records)), next(records)
        entry = entries.get((os.fsdecode(path), old))
        if entry is None:
            continue
        if a == b"-" or d == b"-":
            entry["binary"] = True
        else:
            entry["additions"] += int(a)
            entry["deletions"] += int(d)


def _tracked_patch(git, rev, entry, context, budget):
    if not budget:
        entry["truncated"] = True
        return
    path, old = entry["path"], entry["orig_path"]
    paths = (path,) if old is None else (old, path)
    # A literal pathspec still matches its descendants. Use an unambiguous
    # header separator (" b//" cannot occur in a validated path), then keep
    # only the section with both exact Git paths before exposing any content.
    header = b"diff --git a/" + os.fsencode(old or path) + b" b//" + os.fsencode(path)
    _, raw, over = git.run(*_DIFF, "--dst-prefix=b//", "--line-prefix=", "--patch",
                           f"--unified={context}", *rev, "--", *paths,
                           cap=budget + len(header) + 1, prefix=True)
    sections = list(_PATCH_HEADER.finditer(raw))
    matched = []
    for i, marker in enumerate(sections):
        if marker[0] != header or raw[marker.end():marker.end() + 1] != b"\n":
            continue
        end = sections[i + 1].start() if i + 1 < len(sections) else len(raw)
        metadata, hunk, content = raw[marker.end():end].partition(b"\n@@")
        # Restore ordinary Git prefixes without touching changed file lines.
        metadata = re.sub(rb"(?m)^\+\+\+ b//", b"+++ b/", metadata)
        metadata = re.sub(rb"(?m)^(Binary files .* and )b//", rb"\g<1>b/", metadata)
        matched.append(header.replace(b" b//", b" b/", 1) + metadata + hunk + content)
    entry["diff"], entry["truncated"] = _clip(b"".join(matched), budget, over)


def _untracked_patch(git, entry, context, budget):
    path = entry["path"]
    try:
        workspace_path(git.root)
        expected = target_info(git.root, path)
        if expected is None:
            raise ValueError
        fd = os.open(git.root / path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            current = target_info(git.root, path)
            actual = os.fstat(stream.fileno())
            if (current is None or not stat.S_ISREG(actual.st_mode)
                    or not os.path.samestat(expected, actual) or not os.path.samestat(current, actual)):
                raise ValueError
            data = stream.read(_UNTRACKED_LIMIT + 1)
    except (OSError, ValueError):
        entry["redacted"] = True
        return
    if b"\0" in data:
        entry["binary"] = True
        return
    if len(data) > _UNTRACKED_LIMIT:
        entry["truncated"] = True
        return
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        entry["binary"] = True
        return
    lines = [line + "\n" for line in text.split("\n")[:-1]]
    if text and not text.endswith("\n"):
        lines.append(text.rsplit("\n", 1)[-1])
    patch = difflib.unified_diff([], lines, "/dev/null", f"b/{path}", n=context)
    output = bytearray()
    over = False
    for line in patch:
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        encoded = line.encode("utf-8")
        space = budget - len(output)
        output.extend(encoded[:space])
        if len(encoded) > space:
            over = True
            break
    diff, truncated = _clip(output, budget, over)
    entry.update(diff=diff, additions=len(lines), truncated=truncated)


def workspace_diff(workspace, rel_path=None, *, scope="all", context_lines=3, max_bytes=262144,
                   include_untracked=False, timeout=3.0) -> dict:
    if scope not in ("unstaged", "staged", "all"):
        raise ValueError("Invalid Git diff scope")
    _limit(context_lines)
    _limit(max_bytes)
    root = workspace_path(workspace)
    selected = None if rel_path is None else relative_path(rel_path)
    if selected is not None:
        target_info(root, selected)
    git = _Git(root, timeout)
    repo = git.prepare()
    result = dict(git_available=git.available, is_git_repo=repo, scope=scope, files=[], diff="",
                  redacted=False, additions=0, deletions=0, binary=False, truncated=False)
    if not repo:
        return result

    # Reserve 20 digits per counter before Git fills in stats. Boolean flags
    # can only shrink (false -> true). Charge patch text twice: row and aggregate.
    remaining = _JSON_LIMIT - _json_size(result) - 40
    budget = max_bytes

    def add(path, old=None, *, redacted=False, untracked=False):
        nonlocal remaining
        entry = dict(path=path, orig_path=old, diff="", additions=0, deletions=0, binary=False,
                     redacted=redacted, truncated=False, untracked=untracked)
        size = _json_size(entry) + 1 + 40
        if size > remaining:
            result["truncated"] = True
            return None
        remaining -= size
        result["files"].append(entry)
        return entry

    def read_patch(entry, reader, *args):
        nonlocal budget, remaining
        reader(*args, entry, context_lines, min(budget, remaining // 2))
        text = entry["diff"]
        if not text:
            return
        size = 2 * (_json_size(text) - 2)
        if size > remaining:
            # Control characters can expand sixfold. Slice Unicode, never encoded JSON.
            low, high = 0, len(text)
            while low < high:
                mid = (low + high + 1) // 2
                if 2 * (_json_size(text[:mid]) - 2) <= remaining:
                    low = mid
                else:
                    high = mid - 1
            text = text[:low]
            entry.update(diff=text, truncated=True)
            size = 2 * (_json_size(text) - 2)
        remaining -= size
        budget -= len(text.encode("utf-8"))

    if selected is not None and is_sensitive_path(selected):
        add(selected, redacted=True)
    else:
        rev = () if scope == "unstaged" else ("--cached",) if scope == "staged" else (
            git.head() or git.run("hash-object", "-t", "tree", "--stdin")[1].strip().decode("ascii"),
        )
        candidates = {}
        for path, old, indirect in _candidates(git, rev):
            pair = (path, old)
            candidates[pair] = candidates.get(pair, False) or indirect
        validated = {}
        for (path, old), indirect in candidates.items():
            if selected is not None and selected not in (path, old):
                continue
            redacted = indirect or not _safe(git, path) or (old is not None and not _safe(git, old))
            entry = add(path, old, redacted=redacted)
            if entry is None:
                break
            if not redacted:
                validated[path, old] = entry
        _tracked_stats(git, rev, validated)
        for entry in validated.values():
            read_patch(entry, _tracked_patch, git, rev)
        if not result["truncated"] and (include_untracked or selected is not None):
            _, entries = _status(git)
            for path, _, x, y in entries:
                if x + y != "??" or selected is not None and path != selected:
                    continue
                entry = add(path, redacted=not _safe(git, path), untracked=True)
                if entry is None:
                    break
                if not entry["redacted"]:
                    read_patch(entry, _untracked_patch, git)
    files = result["files"]
    result.update(diff="".join(f["diff"] for f in files),
                  **{k: sum(f[k] for f in files) for k in ("additions", "deletions")},
                  **{k: result[k] or any(f[k] for f in files) for k in ("redacted", "binary", "truncated")})
    return result
