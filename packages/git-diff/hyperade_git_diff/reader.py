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
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple

from .policy import is_sensitive_path, relative_path, target_info, workspace_path

_METADATA_LIMIT = 16 * 1024 * 1024
_UNTRACKED_LIMIT = 1024 * 1024
_GRAM = 8
_GRAM_LIMIT = 16384
_GRAM_SCAN_LIMIT = 1024
_CHUNK = 64
# Leave space below 1 MiB for the node's workspace fields, well below the Hub's 4 MiB.
_JSON_LIMIT = (1 << 20) - (64 << 10)
_CONFLICT = frozenset(("DD", "AU", "UD", "UA", "DU", "AA", "UU"))
_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
         "--submodule=short", "--ignore-submodules=all",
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


def _status(git, *, untracked="all", renames=True):
    _, raw, _ = git.run("status", "--porcelain=v1", "-z", "-b", f"--untracked-files={untracked}",
                        "--ignore-submodules=all", "--no-renames", "--")
    records = iter(_fields(raw))
    header = next(records, b"")[3:].decode("utf-8", "replace")
    for begin in ("No commits yet on ", "Initial commit on "):
        if header.startswith(begin):
            header = header[len(begin):]
            break
    branch = None if header in ("", "HEAD (no branch)") else header.split("...", 1)[0]
    rows = []
    added, deleted = set(), set()
    for entry in records:
        index, worktree = entry[:2].decode("ascii")
        path = os.fsdecode(entry[3:])
        rows.append((path, index, worktree))
        if index + worktree not in _CONFLICT:
            if index == "A":
                added.add(path)
            elif index == "D":
                deleted.add(path)
    moves, hidden = {}, {}
    if renames and added and deleted:
        staged, _ = _candidates(git, ("--cached",))
        for (path, old), unsafe in staged.items():
            if path in added and old in deleted:
                moves[path] = old
                hidden[path] = unsafe
            elif old is None and (path in added or path in deleted):
                hidden[path] = unsafe
    sources = set(moves.values())
    entries = []
    for path, x, y in rows:
        if x + y not in _CONFLICT and x == "D" and path in sources:
            continue
        old = moves.get(path) if x == "A" and x + y not in _CONFLICT else None
        entries.append((path, old, "R" if old else x, y, hidden.get(path) if x in "AD" else None))
    return branch, entries


def _safe(git, path, *, allow_directory=False, replaced_by=None):
    if is_sensitive_path(path):
        return False
    try:
        if path != relative_path(path):
            return False
        # A former child is no longer traversable when its destination is
        # the regular file replacing its parent. Validate that file instead.
        if replaced_by and path.startswith(replaced_by + "/"):
            target_info(git.root, replaced_by)
        else:
            target_info(git.root, path, allow_directory=allow_directory)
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
    for _, _, x, y, _ in entries:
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
    untracked_paths = [path for path, _, x, y, unsafe in entries[:max_files]
                       if x + y == "??" and unsafe is None and _safe(git, path)]
    untracked_hits = _untracked_restricted_hits(git, untracked_paths, head) if untracked_paths else set()
    for path, old, x, y, unsafe in entries[:max_files]:
        redacted = (not _safe(git, path) if unsafe is None else unsafe) or (
            x + y == "??" and path in untracked_hits
        )
        row = dict(path=path, orig_path=old, index_status=x, worktree_status=y, redacted=redacted)
        remaining -= _json_size(row) + 1
        if remaining < 0:
            result["truncated"] = True
            break
        result["files"].append(row)
    return result


class _Change(NamedTuple):
    old_mode: bytes
    new_mode: bytes
    old_oid: bytes
    new_oid: bytes
    status: bytes
    old_directory: bool = False


def _raw_changes(git, rev, paths=()):
    # Similarity is opt-in and only runs on a non-empty list of verified leaves.
    detection = "--find-renames" if paths else "--no-renames"
    _, raw, _ = git.run(*_DIFF, detection, "--raw", "--no-abbrev", "-z", *rev, "--", *paths)
    records = iter(_fields(raw))
    for meta in records:
        change = _Change(*meta[1:].split())
        path = os.fsdecode(next(records))
        old = None
        if change.status.startswith((b"R", b"C")):
            old, path = path, os.fsdecode(next(records))
        yield path, old, change


def _units(argv):
    return len(subprocess.list2cmdline(argv).encode("utf-16-le", "surrogatepass")) // 2


def _path_batches(names, limit):
    """Leave room for quoting, separators and non-BMP characters on Windows."""
    batch, used = [], 0
    for name in names:
        cost = 1 + _units([name])
        if cost > limit:
            raise GitReadError("Git pathspec exceeds the command line limit")
        if used + cost > limit:
            yield batch
            batch, used = [], 0
        batch.append(name)
        used += cost
    if batch:
        yield batch


def _exact_moves(git, rev, added, deleted, unsafe):
    """Identify unique blob pairs before filtering either side, even private ones."""
    sources, targets = defaultdict(list), defaultdict(list)
    for name, change in deleted.items():
        if change.old_oid.strip(b"0"):
            sources[change.old_oid].append(name)
    # A working edit hides the staged destination OID in diff against HEAD.
    # Carry forward private provenance, but leave public edits for similarity.
    for name, change in added.items():
        if change.new_oid in sources:
            targets[change.new_oid].append(name)
    if unsafe and len(rev) == 1 and "--cached" not in rev:
        working = {name for name, c in added.items() if not c.new_oid.strip(b"0")}
        if working:
            for name, _, change in _raw_changes(git, ("--cached",)):
                if name in working and change.new_oid in sources and (
                        name in unsafe or unsafe.intersection(sources[change.new_oid])):
                    targets[change.new_oid].append(name)
    moves = {}
    for oid, names in targets.items():
        originals = sources[oid]
        if len(originals) == len(names) == 1:
            moves[names[0]] = originals[0]
        elif unsafe.intersection(originals) or unsafe.intersection(names):
            # Ambiguous identical blobs cannot safely be attributed to a public source.
            unsafe.update(originals)
            unsafe.update(names)
    return moves


def _similar_moves(git, rev, added, deleted):
    """Batch both sides under Windows' quoted UTF-16 command line limit."""
    args = (*_DIFF, "--find-renames", "--raw", "--no-abbrev", "-z", *rev, "--")
    limit = (32_000 - _units((*git.command, *args))) // 2

    moves = {}
    for destinations in _path_batches(sorted(added), limit):
        for sources in _path_batches(sorted(deleted), limit):
            destinations = [p for p in destinations if p not in moves]
            if not destinations:
                break
            for path, old, change in _raw_changes(git, rev, destinations + sources):
                if change.status.startswith(b"R") and path in destinations and old in sources:
                    moves[path] = old
                    deleted.remove(old)
    return moves


def _similarity(first, second):
    """Score how much of restricted source `first` appears in `second`."""
    if not first or not second:
        return 0.0
    src_len, dst_len = len(first), len(second)
    max_len = max(src_len, dst_len)
    # Very short sources (< _GRAM bytes) use symmetric ratio to avoid matching
    # tiny boilerplate lines inside unrelated large files.
    denom = src_len if src_len >= _GRAM else max_len
    left_lines = Counter(first.splitlines(keepends=True))
    right_lines = Counter(second.splitlines(keepends=True))
    ratio = sum(len(part) * n for part, n in (left_lines & right_lines).items()) / denom
    if ratio >= 0.5 or min(src_len, dst_len) < _GRAM:
        return ratio
    if max_len <= _GRAM_LIMIT:
        left = Counter(first[i:i + _GRAM] for i in range(src_len - _GRAM + 1))
        right = Counter(second[i:i + _GRAM] for i in range(dst_len - _GRAM + 1))
        return max(ratio, sum((left & right).values()) / (src_len - _GRAM + 1))
    if src_len <= _GRAM_SCAN_LIMIT:
        left = Counter(first[i:i + _GRAM] for i in range(src_len - _GRAM + 1))
        gram_ratio = sum(n for gram, n in left.items() if gram in second) / (src_len - _GRAM + 1)
        if gram_ratio >= 0.5:
            return gram_ratio
        ratio = max(ratio, gram_ratio)
    left = Counter(first[i:i + _CHUNK] for i in range(0, src_len, _CHUNK))
    right = Counter(second[i:i + _CHUNK] for i in range(0, dst_len, _CHUNK))
    return max(ratio, sum(len(part) * n for part, n in (left & right).items()) / denom)


def _restricted_moves(git, rev, added, deleted, allowed):
    """Match unmatched restricted deletions to public additions without passing private paths to Git diff."""
    if not added or not deleted:
        return {}, set()
    blobs = {}

    def read(oid, path=None):
        key = (oid, path) if path is not None and not oid.strip(b"0") else oid
        if key not in blobs:
            blobs[key] = _blob(git, rev, oid, path)
        return blobs[key]

    sources = []
    for old, change in deleted.items():
        if change.old_mode not in (b"100644", b"100755", b"120000") or not change.old_oid.strip(b"0"):
            continue
        data = read(change.old_oid)
        if data:
            sources.append((old, data))
    if not sources:
        return {}, set()
    dest_hits, src_hits = defaultdict(list), defaultdict(list)
    blocked = set()
    for path, change in added.items():
        if not allowed(path):
            continue
        data = read(change.new_oid, path)
        if data is None:
            blocked.add(path)
            continue
        if not data:
            continue
        for old, src_data in sources:
            if _similarity(src_data, data) >= 0.5:
                dest_hits[path].append(old)
                src_hits[old].append(path)
    blocked.update(dest_hits)
    moves = {path: olds[0] for path, olds in dest_hits.items()
             if len(olds) == 1 and len(src_hits[olds[0]]) == 1}
    return moves, blocked


def _find_moves(git, rev, changes, unsafe, directories, allowed):
    added = {p: c for p, c in changes.items() if c.status == b"A"}
    deleted = {p: c for p, c in changes.items() if c.status == b"D"}
    if not added or not deleted:
        return {}
    exact_moves = _exact_moves(git, rev, added, deleted, unsafe)
    moves = dict(exact_moves)
    if unsafe and len(rev) == 1 and "--cached" not in rev:
        working = {p for p in added.keys() - moves.keys() - unsafe if not added[p].new_oid.strip(b"0")}
        if working:
            staged_moves, staged_blocked = _staged_restricted_moves(git, working)
            unsafe.update(staged_blocked)
            used = set(moves.values())
            for path, old in staged_moves.items():
                if old in deleted and old not in used and path in added and path not in moves:
                    moves[path] = old
                    used.add(old)
    restricted_d = {p: deleted[p] for p in deleted.keys() - set(moves.values()) if p in unsafe}
    candidate_a = {p: added[p] for p in added.keys() - moves.keys() - unsafe}
    if restricted_d and candidate_a:
        restricted_moves, restricted_blocked = _restricted_moves(git, rev, candidate_a, restricted_d, allowed)
        unsafe.update(restricted_blocked)
        moves.update(restricted_moves)
    public_a = {p: added[p] for p in added.keys() - moves.keys() - unsafe}
    public_d = {p: deleted[p] for p in deleted.keys() - set(moves.values()) - unsafe}
    exact_restricted_d = {old: deleted[old] for old in set(exact_moves.values()) if old in unsafe}
    if not public_a:
        return moves
    if public_d:
        # Apply Git's inexact search limit to the entire unmatched matrix, not
        # to the filtered subset or a single command-line batch.
        _, raw, _ = git.run("config", "--type=int", "--get", "diff.renameLimit", codes=(0, 1))
        limit = int(raw or 1000)
        exact = sum(bool(added[p].new_oid.strip(b"0")) for p in exact_moves)
        if not (limit and (len(added) - exact) * (len(deleted) - exact) > limit * limit):
            if directories:
                moves.update(_collision_moves(git, rev, public_a, public_d, directories, allowed))
            leaves_a = {p for p in public_a.keys() - directories if allowed(p)}
            leaves_d = {p for p in public_d.keys() - directories if allowed(p)}
            if leaves_a and leaves_d:
                moves.update(_similar_moves(git, rev, leaves_a, leaves_d))
    # Also check still-unmatched public additions against exact-matched restricted
    # sources so a verbatim copy cannot shield an edited copy from redaction.
    unmatched_a = {p: added[p] for p in public_a.keys() - moves.keys() - unsafe}
    if exact_restricted_d and unmatched_a:
        _, extra_blocked = _restricted_moves(git, rev, unmatched_a, exact_restricted_d, allowed)
        unsafe.update(extra_blocked)
    return moves


def _restricted(path, change):
    return (is_sensitive_path(path)
            or any(mode in (b"120000", b"160000") for mode in (change.old_mode, change.new_mode)))


def _untracked_restricted_hits(git, untracked_paths, head=None):
    """Identify untracked files matching or derived from deleted tracked restricted entries."""
    if not untracked_paths:
        return set()
    revs = [("--cached",), ()]
    if head is not None:
        revs.insert(0, (head,))
    restricted_d, seen = {}, set()
    for rev in revs:
        for path, _, change in _raw_changes(git, rev):
            if (change.status == b"D" and _restricted(path, change)
                    and change.old_mode in (b"100644", b"100755", b"120000")
                    and change.old_oid.strip(b"0")):
                key = (change.old_oid, path)
                if key not in seen:
                    seen.add(key)
                    restricted_d[f"{len(seen)}:{path}"] = change
    if not restricted_d:
        return set()
    added = {path: _Change(b"000000", b"100644", b"0" * 40, b"0" * 40, b"A") for path in untracked_paths}
    _, blocked = _restricted_moves(git, (head,) if head is not None else (), added, restricted_d,
                                   lambda p: _safe(git, p))
    return blocked


def _staged_restricted_moves(git, paths):
    """Match staged restricted deletions to added paths without similarity reads in Git."""
    sources, added, restricted_d = defaultdict(list), {}, {}
    for path, _, change in _raw_changes(git, ("--cached",)):
        if change.status == b"D" and _restricted(path, change) and change.old_oid.strip(b"0"):
            sources[change.old_oid].append(path)
            restricted_d[path] = change
        elif change.status == b"A" and path in paths:
            added[path] = change
    # If several destinations share a restricted source blob, protect them all.
    blocked = {path for path, change in added.items() if change.new_oid in sources}
    exact_targets = defaultdict(list)
    for path in blocked:
        exact_targets[added[path].new_oid].append(path)
    moves = {}
    for oid, names in exact_targets.items():
        originals = sources[oid]
        if len(originals) == len(names) == 1:
            moves[names[0]] = originals[0]
    unmatched_a = {p: c for p, c in added.items() if p not in blocked and not _restricted(p, c)}
    if unmatched_a and restricted_d:
        # Keep exact-matched restricted sources so a verbatim copy cannot shield an edited copy.
        similar, extra = _restricted_moves(git, ("--cached",), unmatched_a, restricted_d, lambda _: True)
        blocked.update(extra)
        used = set(moves.values())
        for path, old in similar.items():
            if old not in used:
                moves[path] = old
                used.add(old)
    return moves, blocked


def _candidates(git, rev, *, safe=None):
    """Classify both endpoints before similarity, selection, stats or patch reads."""
    changes, unsafe = {}, set()
    for path, _, change in _raw_changes(git, rev):
        changes[path] = change
        if _restricted(path, change) or safe is not None and not safe(path):
            unsafe.add(path)
    if rev == () and changes:
        unsafe.update(_staged_restricted_moves(git, changes)[1])

    # Even a literal pathspec includes descendants. Include private names here.
    names = sorted(changes)
    directories = set()
    for name in names:
        i = bisect_left(names, name + "/")
        if i < len(names) and names[i].startswith(name + "/"):
            directories.add(name)

    def allowed(name, replaced_by=None):
        if name in unsafe:
            return False
        if safe is not None:  # Historical names were checked above, independently of the live checkout.
            return True
        removed = name in directories and changes[name].status == b"D"
        return _safe(git, name, allow_directory=removed, replaced_by=replaced_by)

    moves = _find_moves(git, rev, changes, unsafe, directories, allowed)
    candidates, collisions = {}, {}
    sources = set(moves.values())
    for path, change in changes.items():
        if path in sources:
            continue
        old = moves.get(path)
        pair = path, old
        candidates[pair] = not allowed(path) or old is not None and not allowed(old, path)
        if path in directories or old in directories:
            if old is not None:
                source = changes[old]
                change = _Change(source.old_mode, change.new_mode, source.old_oid, change.new_oid,
                                 b"R", old in directories)
            elif change.status not in (b"A", b"D"):
                candidates[pair] = True
                continue
            collisions[pair] = change
    return candidates, collisions


def _clip(raw, budget, overflow=False):
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    result = decoder.decode(raw[:budget], final=not (overflow or len(raw) > budget))
    output = result.encode("utf-8")
    return (output[:budget].decode("utf-8", "ignore"),
            overflow or len(raw) > budget or len(output) > budget)


def _tracked_paths(path, old):
    paths = (path,) if old is None else (old, path)
    return () if any(map(is_sensitive_path, paths)) else paths


def _tracked_stats(git, rev, entries, collisions=()):
    if not entries:
        return

    # Never let a smaller batch discover a rename the full candidate set did not.
    args = (*_DIFF, "--no-renames", "--numstat", "-z", *rev, "--")
    rename_args = (*_DIFF, "--find-renames", "--numstat", "-z", *rev, "--")
    limit = 32_000 - _units((*git.command, *rename_args))
    singles = []
    for pair, entry in entries.items():
        path, old = pair
        if pair in collisions:
            continue
        names = _tracked_paths(*pair)
        if not names:
            continue
        if old is None:
            singles.append(path)
            continue
        # Isolate this pair. If Git splits it, count both exact paths instead.
        if 1 + _units(names) > limit:
            raise GitReadError("Git pathspec exceeds the command line limit")
        _batch_stats(git, rename_args, names, {pair: entry, (old, None): entry, (path, None): entry})
    for paths in _path_batches(singles, limit):
        _batch_stats(git, args, paths, {(p, None): entries[p, None] for p in paths})


def _batch_stats(git, args, paths, entries):
    _, stats, _ = git.run(*args, *paths)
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


def _tracked_patch(git, rev, collisions, entry, context, budget):
    path, old = entry["path"], entry["orig_path"]
    paths = _tracked_paths(path, old)
    if not paths:
        entry.update(redacted=True, diff="")
        return
    if (path, old) in collisions:
        _collision_patch(git, rev, collisions[path, old], entry, context, budget)
        return
    if not budget:
        entry["truncated"] = True
        return
    # A literal pathspec still matches its descendants. Use an unambiguous
    # header separator (" b//" cannot occur in a validated path), then keep
    # only the section with both exact Git paths before exposing any content.
    def header(a, b):
        return b"diff --git a/" + os.fsencode(a) + b" b//" + os.fsencode(b)

    headers = {header(old or path, path)}
    if old is not None:
        headers.update((header(old, old), header(path, path)))
    renames = "--find-renames" if old is not None else "--no-renames"
    _, raw, over = git.run(*_DIFF, renames, "--dst-prefix=b//", "--line-prefix=", "--patch",
                           f"--unified={context}", *rev, "--", *paths,
                           cap=budget + max(map(len, headers)) + 1, prefix=True)
    sections = list(_PATCH_HEADER.finditer(raw))
    matched = []
    for i, marker in enumerate(sections):
        if marker[0] not in headers or raw[marker.end():marker.end() + 1] != b"\n":
            continue
        end = sections[i + 1].start() if i + 1 < len(sections) else len(raw)
        metadata, hunk, content = raw[marker.end():end].partition(b"\n@@")
        # Restore ordinary Git prefixes without touching changed file lines.
        metadata = re.sub(rb"(?m)^\+\+\+ b//", b"+++ b/", metadata)
        metadata = re.sub(rb"(?m)^(Binary files .* and )b//", rb"\g<1>b/", metadata)
        matched.append(marker[0].replace(b" b//", b" b/", 1) + metadata + hunk + content)
    entry["diff"], entry["truncated"] = _clip(b"".join(matched), budget, over)


def _blob(git, rev, oid, path=None):
    worktree = path is not None and len(rev) < 2 and "--cached" not in rev
    if oid.strip(b"0"):
        code, data, _ = git.run("cat-file", "blob", oid.decode("ascii"), cap=_UNTRACKED_LIMIT + 1,
                                prefix=True, codes=(0, 128) if worktree else (0,))
        if not code:
            return data
    if not worktree:
        raise GitReadError("Missing Git blob")
    # Rename detection can hash worktree bytes without storing the object.
    return _regular_file(git, path)


def _regular_file(git, path):
    if is_sensitive_path(path):
        return None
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
            return stream.read(_UNTRACKED_LIMIT + 1)
    except (OSError, ValueError):
        return None


def _collision_moves(git, rev, added, deleted, directories, allowed):
    """A prefix cannot be given to Git, even for inexact rename detection.

    For a move into/out of that directory, compare only validated single
    blobs. Count common line bytes, not a quadratic matrix of line pairs.
    """
    moves = {}
    for parent in sorted(directories & (added.keys() | deleted.keys())):
        into = parent in deleted
        children = added if into else deleted
        names = [p for p in children if p.startswith(parent + "/") and allowed(p, None if into else parent)]
        if not names or not allowed(parent):
            continue
        change = deleted[parent] if into else added[parent]
        data = _blob(git, rev, change.old_oid) if into else _blob(git, rev, change.new_oid, parent)
        if not data or len(data) > _UNTRACKED_LIMIT:
            continue
        lines = Counter(data.splitlines(keepends=True))
        best, score = None, 0
        for name in sorted(names):
            child = children[name]
            other = _blob(git, rev, child.new_oid, name) if into else _blob(git, rev, child.old_oid)
            if not other or len(other) > _UNTRACKED_LIMIT:
                continue
            common = lines & Counter(other.splitlines(keepends=True))
            ratio = sum(len(line) * n for line, n in common.items()) / max(len(data), len(other))
            if ratio >= 0.5 and ratio > score:
                best, score = name, ratio
        if best:
            path, old = (best, parent) if into else (parent, best)
            moves[path] = old
            del added[path], deleted[old]
    return moves


def _collision_patch(git, rev, change, entry, context, budget):
    """Never give Git a recursive pathspec, including either side of a rename."""
    if change.status == b"D":
        data = _blob(git, rev, change.old_oid)
        _whole_file_patch(data, entry, context, budget, mode=change.old_mode, deleted=True)
        return
    data = _blob(git, rev, change.new_oid, entry["path"])
    if data is None:
        entry["redacted"] = True
        return
    old_data = _blob(git, rev, change.old_oid) if entry["orig_path"] is not None else None
    _whole_file_patch(data, entry, context, budget, mode=change.new_mode, old_data=old_data, old_mode=change.old_mode)


def _untracked_patch(git, entry, context, budget):
    data = _regular_file(git, entry["path"])
    if data is None:
        entry.update(redacted=True, diff="")
        return
    _whole_file_patch(data, entry, context, budget, mode=None)


def _lines(data):
    text = data.decode("utf-8")
    lines = [line + "\n" for line in text.split("\n")[:-1]]
    if text and not text.endswith("\n"):
        lines.append(text.rsplit("\n", 1)[-1])
    return lines


def _whole_file_patch(data, entry, context, budget, *, mode, deleted=False, old_data=None, old_mode=None):
    path = entry["path"]
    header = b""
    if old_data is not None:
        old = entry["orig_path"]
        header = f"diff --git a/{old} b/{path}\n".encode()
        if old_mode is not None and old_mode != mode:
            header += b"old mode %s\nnew mode %s\n" % (old_mode, mode)
        header += f"rename from {old}\nrename to {path}\n".encode()
    if b"\0" in data or old_data is not None and b"\0" in old_data:
        entry["binary"] = True
        if header:
            diff, truncated = _clip(header, budget, len(header) > budget)
            entry.update(diff=diff, truncated=truncated)
        return
    if len(data) > _UNTRACKED_LIMIT or old_data is not None and len(old_data) > _UNTRACKED_LIMIT:
        entry["truncated"] = True
        if header:
            diff, _ = _clip(header, budget, True)
            entry.update(diff=diff, truncated=True)
        return
    try:
        lines = _lines(data)
        original = _lines(old_data) if old_data is not None else []
    except UnicodeDecodeError:
        entry["binary"] = True
        if header:
            diff, truncated = _clip(header, budget, len(header) > budget)
            entry.update(diff=diff, truncated=truncated)
        return
    if old_data is not None:
        old = entry["orig_path"]
        patch = difflib.unified_diff(original, lines, f"a/{old}", f"b/{path}", n=context)
    else:
        if deleted:
            patch = difflib.unified_diff(lines, [], f"a/{path}", "/dev/null", n=context)
        else:
            patch = difflib.unified_diff([], lines, "/dev/null", f"b/{path}", n=context)
        entry["deletions" if deleted else "additions"] = len(lines)
        if mode:
            kind = "deleted" if deleted else "new"
            header = f"diff --git a/{path} b/{path}\n{kind} file mode {mode.decode('ascii')}\n".encode()
    output = bytearray(header[:budget])
    over = len(header) > budget
    for i, line in enumerate(patch):
        # Only the first two unified lines are file headers. Changed text
        # itself may start with +++ or ---. Count even beyond the byte cap.
        if old_data is not None and i >= 2:
            entry["additions"] += line.startswith("+")
            entry["deletions"] += line.startswith("-")
        if over:
            if old_data is None:
                break
            continue
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        encoded = line.encode("utf-8")
        space = budget - len(output)
        output.extend(encoded[:space])
        if len(encoded) > space:
            over = True
    diff, truncated = _clip(output, budget, over)
    entry.update(diff=diff, truncated=truncated)


def workspace_diff(workspace, rel_path=None, *, scope="all", context_lines=3, max_bytes=262144,
                   include_untracked=False, timeout=3.0) -> dict:
    if scope not in ("unstaged", "staged", "all"):
        raise ValueError("Invalid Git diff scope")
    _limit(context_lines)
    _limit(max_bytes)
    root = workspace_path(workspace)
    selected = None if rel_path is None else relative_path(rel_path)
    git = _Git(root, timeout)
    repo = git.prepare()
    result = dict(git_available=git.available, is_git_repo=repo, scope=scope, files=[], diff="",
                  redacted=False, additions=0, deletions=0, binary=False, truncated=False)
    if not repo:
        if selected is not None:
            target_info(root, selected)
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
        target_info(root, selected)
        add(selected, redacted=True)
    else:
        rev = () if scope == "unstaged" else ("--cached",) if scope == "staged" else (
            git.head() or git.run("hash-object", "-t", "tree", "--stdin")[1].strip().decode("ascii"),
        )
        candidates, collisions = _candidates(git, rev)
        if selected is not None:
            # Only a proven swap permits selecting a directory or a former
            # child now shadowed by its regular-file destination.
            target, allow_directory = selected, False
            for (path, old), change in collisions.items():
                if selected == old:
                    allow_directory = change.old_directory
                    if old.startswith(path + "/"):
                        target = path
                elif selected == path and change.status == b"D":
                    allow_directory = True
            target_info(root, target, allow_directory=allow_directory)
        validated = {}
        for (path, old), redacted in candidates.items():
            if selected is not None and selected not in (path, old):
                continue
            entry = add(path, old, redacted=redacted)
            if entry is None:
                break
            if not redacted:
                validated[path, old] = entry
        _tracked_stats(git, rev, validated, collisions)
        for entry in validated.values():
            read_patch(entry, _tracked_patch, git, rev, collisions)
        if not result["truncated"] and (include_untracked or selected is not None):
            _, entries = _status(git, renames=False)
            untracked_paths = [path for path, _, x, y, _ in entries
                               if x + y == "??" and (selected is None or path == selected) and _safe(git, path)]
            untracked_hits = _untracked_restricted_hits(git, untracked_paths, git.head()) if untracked_paths else set()
            for path, _, x, y, _ in entries:
                if x + y != "??" or selected is not None and path != selected:
                    continue
                entry = add(path, redacted=not _safe(git, path) or path in untracked_hits, untracked=True)
                if entry is None:
                    break
                if not entry["redacted"]:
                    read_patch(entry, _untracked_patch, git)
    files = result["files"]
    result.update(diff="".join(f["diff"] for f in files),
                  **{k: sum(f[k] for f in files) for k in ("additions", "deletions")},
                  **{k: result[k] or any(f[k] for f in files) for k in ("redacted", "binary", "truncated")})
    return result
