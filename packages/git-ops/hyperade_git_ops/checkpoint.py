"""Parentless snapshots in private refs. Never check out a branch or use the real index."""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic

from .runner import AGENT_DIRS, Git, GitOpError
from .worktree import _plain, _protected as _identity

_PREFIX = "refs/hyperade/checkpoints/"
_BASES = "refs/hyperade/checkpoint-bases/"
_KEEP = 30
_BLOB_LIMIT = 1024 * 1024
_GRAM = 8
_GRAM_LIMIT = 16384
_GRAM_SCAN_LIMIT = 1024
_CHUNK = 64
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_KINDS = ("before", "after", "pre_restore")
_STATS = ("files_changed", "additions", "deletions")


def _scope(root):
    # One hash component, with a worktree prefix for cleanup across all adapters.
    return _PREFIX + sha256(os.fsencode(os.path.normcase(root))).hexdigest()[:24]


def _prefix(root, thread_id):
    return _scope(root) + sha256(thread_id.encode()).hexdigest()[:40] + "/"


def _git(workspace):
    root = Path(workspace).absolute()
    if any(root.is_relative_to(Path.home() / name) for name in AGENT_DIRS):
        raise GitOpError(403, "unsafe_path", "Protected workspace")
    if not _plain(root / ".git").exists():
        raise GitOpError(400, "not_git_repository", "Expected a Git workspace root")
    git = Git(root)
    git.env["GIT_ATTR_NOSYSTEM"] = "1"
    git.command += ["-c", "core.splitIndex=false", "-c", "core.sparseCheckout=false",
                    "-c", "core.logAllRefUpdates=false", "-c", "gc.auto=0", "-c", "core.quotePath=false"]
    for role in ("AUTHOR", "COMMITTER"):
        git.env[f"GIT_{role}_NAME"] = "HyperADE"
        git.env[f"GIT_{role}_EMAIL"] = "checkpoint@hyperade.invalid"
    return git


@contextmanager
def _index(git):
    # Force byte-for-byte add/checkout, including text, ident and encoding.
    # Probe the option explicitly: old Git silently ignores GIT_ATTR_SOURCE.
    empty = git._exec(("hash-object", "-t", "tree", "--stdin")).decode().strip()
    info = git._exec(("--attr-source=" + empty, "rev-parse", "--path-format=absolute",
                      "--git-path", "info/attributes")).decode().rstrip("\n")
    attributes = _plain(Path(info))
    if attributes.exists() and attributes.stat().st_size:
        raise GitOpError(409, "checkpoint_conflict", "Local Git attributes may alter file contents")
    with TemporaryDirectory() as tmp:
        git.env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
        git.env["GIT_ATTR_SOURCE"] = empty
        try:
            yield
        finally:
            git.env.pop("GIT_INDEX_FILE")
            git.env.pop("GIT_ATTR_SOURCE")


def _names(git, *options):
    data = git._exec(("ls-files", "-z", "--exclude-standard", *options))
    return set(filter(None, data.decode().split("\0")))


def _protected(name):
    # Match git-diff and the bundle policy before Git reads a single blob.
    if _identity(name):
        return True
    for part in name.replace("\\", "/").casefold().split("/"):
        part = part.rstrip(" .")
        if (part in (".gnupg", "node_modules", ".scratch", ".hyperade-private", "receipts",
                     ".env", "nodes.json", "ssh-nodes.json", "notify.json", "setup.json", "secrets.json")
                or part.startswith((".env.", ".token-", "id_rsa", "id_ed25519"))
                or part.endswith((".key", ".pem", ".token", ".pfx", ".p12", ".db", ".db-wal",
                                  ".db-shm", ".lock", ".part"))):
            return True
    return False


def _eligible(root, name):
    if _protected(name):
        return None
    try:
        info = _plain(root / name).lstat()
    except (FileNotFoundError, NotADirectoryError, GitOpError):
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _feed(git, args, data):
    with TemporaryFile() as stream:
        stream.write(data)
        stream.seek(0)
        git._write(args, stdin=stream)


def _tree_entries(git, ref):
    entries = {}
    for record in git._exec(("ls-tree", "-rz", ref)).decode().split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            mode, kind, oid = meta.split(" ", 2)
            if kind == "blob":
                entries[path] = (mode, oid)
    return entries


def _restricted_source_match(first, second):
    """Return True when a substantial portion of restricted source `first` appears in `second`."""
    if not first or not second:
        return False
    src_len, dst_len = len(first), len(second)
    max_len = max(src_len, dst_len)
    denom = src_len if src_len >= _GRAM else max_len
    left_lines = Counter(first.splitlines(keepends=True))
    right_lines = Counter(second.splitlines(keepends=True))
    if sum(len(part) * n for part, n in (left_lines & right_lines).items()) / denom >= 0.5:
        return True
    if min(src_len, dst_len) < _GRAM:
        return False
    if max_len <= _GRAM_LIMIT:
        left = Counter(first[i:i + _GRAM] for i in range(src_len - _GRAM + 1))
        right = Counter(second[i:i + _GRAM] for i in range(dst_len - _GRAM + 1))
        return sum((left & right).values()) / (src_len - _GRAM + 1) >= 0.5
    if src_len <= _GRAM_SCAN_LIMIT:
        left = Counter(first[i:i + _GRAM] for i in range(src_len - _GRAM + 1))
        if sum(n for gram, n in left.items() if gram in second) / (src_len - _GRAM + 1) >= 0.5:
            return True
    left = Counter(first[i:i + _CHUNK] for i in range(0, src_len, _CHUNK))
    right = Counter(second[i:i + _CHUNK] for i in range(0, dst_len, _CHUNK))
    return sum(len(part) * n for part, n in (left & right).items()) / denom >= 0.5


def _read_blob_prefix(git, oid):
    remaining = git.deadline - monotonic()
    if remaining <= 0:
        raise GitOpError(504, "git_timeout", "Git operation timed out")
    try:
        with subprocess.Popen([*git.command, "cat-file", "blob", oid], cwd=git.root, env=git.env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            data = proc.stdout.read(_BLOB_LIMIT + 1)
            if len(data) > _BLOB_LIMIT:
                proc.kill()
            try:
                code = proc.wait(timeout=max(0, git.deadline - monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
    except subprocess.TimeoutExpired:
        raise GitOpError(504, "git_timeout", "Git operation timed out") from None
    except OSError:
        return None
    if len(data) <= _BLOB_LIMIT and code != 0:
        return None
    return data


def _read_live_prefix(root, name, expected):
    try:
        path = _plain(root / name)
        with path.open("rb") as stream:
            actual = os.fstat(stream.fileno())
            if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                    or (actual.st_dev, actual.st_ino, actual.st_mode, actual.st_size,
                        actual.st_mtime_ns, actual.st_ctime_ns) != expected):
                return None
            return stream.read(_BLOB_LIMIT + 1)
    except (OSError, GitOpError):
        return None


def _dirty_paths(git):
    dirty = set()
    raw = git._exec(("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--"))
    for record in raw.decode().split("\0"):
        if record:
            dirty.add(record[3:])
    return dirty


def _filter_restricted_destinations(git, paths, *, head=None, dirty=(), base_tree=None, base_heads=()):
    """Exclude eligible paths matching or derived from tracked restricted sources before git add."""
    if not paths:
        return paths
    commits = []
    for commit in (head, *base_heads):
        if commit and _OID.fullmatch(commit) and commit not in commits:
            commits.append(commit)
    if not commits:
        return paths
    head_entries = _tree_entries(git, head) if head else {}
    base_entries = _tree_entries(git, base_tree) if base_tree else None
    restricted_oids = {}
    for commit in commits:
        tree = git.run("rev-parse", "--verify", "--quiet", commit + "^{tree}", codes=(0, 1)).decode().strip()
        if not tree:
            continue
        entries = head_entries if commit == head else _tree_entries(git, tree)
        for path, (mode, oid) in entries.items():
            if mode in ("100644", "100755", "120000") and (_protected(path) or mode == "120000"):
                restricted_oids.setdefault(oid, mode)
    if not restricted_oids:
        return paths
    candidates = [
        name for name in paths
        if name not in head_entries
        or name in dirty
        or (base_entries is not None and base_entries.get(name) != head_entries.get(name))
    ]
    if not candidates:
        return paths
    restricted_blobs = [data for oid in restricted_oids if (data := _read_blob_prefix(git, oid))]
    kept = dict(paths)
    for name in candidates:
        data = _read_live_prefix(git.root, name, paths[name])
        if data is None:
            kept.pop(name, None)
            continue
        if len(data) <= _BLOB_LIMIT:
            blob_oid = sha1(b"blob %d\0" % len(data) + data).hexdigest()
            if blob_oid in restricted_oids:
                kept.pop(name, None)
                continue
        if data and any(_restricted_source_match(src, data) for src in restricted_blobs):
            kept.pop(name, None)
    return kept


def _snapshot(git, *, base_tree=None, base_heads=()):
    # Collect status against the real index before switching to the temporary snapshot index.
    head = _current_head(git)
    dirty = _dirty_paths(git) if (head or base_heads) else set()
    with _index(git):
        # Enumerate before reading HEAD: ignorecase would hide case-only renames.
        paths = {p: info for p in _names(git, "--others") if (info := _eligible(git.root, p))}
        paths = _filter_restricted_destinations(git, paths, head=head, dirty=dirty,
                                                base_tree=base_tree, base_heads=base_heads)
        if head:
            git._write(("read-tree", "HEAD"))
            removed = _names(git, "--cached") - paths.keys()
            if removed:
                _feed(git, ("update-index", "--force-remove", "-z", "--stdin"),
                      b"".join(p.encode() + b"\0" for p in removed))
        if paths:
            _feed(git, ("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"),
                  b"".join(p.encode() + b"\0" for p in paths))
        tree = git._write(("write-tree",)).decode().strip()
        return tree, paths


def snapshot_tree(workspace):
    """Capture before dispatch, even when the adapter has not assigned a thread ID."""
    return _snapshot(_git(workspace))[0]


def _history(git, prefix):
    raw = git._exec(("for-each-ref", "--format=%(refname) %(objectname) %(tree) %(subject)", prefix))
    rows = []
    for line in raw.decode().splitlines():
        try:
            ref, commit, tree, subject = line.split(" ", 3)
            seq = int(ref.removeprefix(prefix))
            meta = json.loads(subject)
            if (seq < 1 or ref != prefix + str(seq) or not _OID.fullmatch(tree)
                    or not _OID.fullmatch(meta["base_tree"]) or meta["kind"] not in _KINDS
                    or not isinstance(meta["ts"], str) or len(meta["ts"]) > 40
                    or any(type(meta[k]) is not int or meta[k] < 0 for k in _STATS)):
                raise ValueError
            rows.append(dict(seq=seq, tree=tree, commit=commit,
                             **{k: meta[k] for k in ("base_tree", "kind", "ts", *_STATS)}))
        except (ValueError, TypeError, KeyError):
            raise GitOpError(409, "invalid_checkpoint", "Invalid checkpoint metadata") from None
    return sorted(rows, key=lambda row: row["seq"], reverse=True)


def list_checkpoints(workspace, thread_id):
    git = _git(workspace)
    return _history(git, _prefix(git.root, thread_id))


def _clear_checkpoints(git, root):
    scope = _scope(root)
    bases = scope.replace(_PREFIX, _BASES)
    refs = git._exec(("for-each-ref", "--format=%(refname) %(objectname)", scope + "*/*", bases + "*/*"))
    deletes = []
    for line in refs.decode(errors="replace").splitlines():
        ref, commit = line.split()
        if re.fullmatch(f"({scope}|{bases})" + r"[0-9a-f]{40}/[1-9][0-9]*", ref):
            deletes.append(f"delete {ref} {commit}\n")
    if deletes:
        _feed(git, ("update-ref", "--no-deref", "--stdin"), "".join(deletes).encode())


def _stats(git, base, tree):
    if base == tree:
        return dict.fromkeys(_STATS, 0)
    git.env["GIT_ATTR_SOURCE"] = tree
    raw = git._exec(("diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv", "--find-renames",
                     base, tree, "--"))
    files = additions = deletions = 0
    records = iter(raw.rstrip(b"\0").split(b"\0") if raw else ())
    for record in records:
        added, removed, name = record.split(b"\t", 2)
        # Consume both -z rename fields before testing either path.
        names = (name,) if name else (next(records), next(records))
        if any(_protected(path.decode(errors="replace")) for path in names):
            continue
        files += 1
        if added != b"-":
            additions += int(added)
            deletions += int(removed)
    return dict(files_changed=files, additions=additions, deletions=deletions)


def _recorded_head(git, entry):
    subject = git._exec(("show", "-s", "--format=%s", entry["commit"])).decode().strip()
    try:
        recorded = json.loads(subject).get("head")
    except (ValueError, AttributeError):
        return None
    return recorded if isinstance(recorded, str) and _OID.fullmatch(recorded) else None


def _current_head(git):
    value = git.run("rev-parse", "--verify", "--quiet", "HEAD", codes=(0, 1)).decode().strip()
    return value if _OID.fullmatch(value) else None


def _store(git, prefix, history, kind, tree, base):
    last = history[0] if history else None
    head = _current_head(git)
    if last and tree == last["tree"] and kind != "pre_restore":
        # Preserve a fresh checkpoint when HEAD moved so a new committed restricted file is not lost.
        if head is None or _recorded_head(git, last) == head:
            return None
    seq = last["seq"] + 1 if last else 1
    base = base or (last["tree"] if last else tree)
    meta = dict(kind=kind, base_tree=base, ts=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                **_stats(git, base, tree))
    commit_meta = dict(meta)
    if head is not None:
        commit_meta["head"] = head
    commit = git._write(("commit-tree", tree, "-m", json.dumps(commit_meta, separators=(",", ":")))).decode().strip()
    # A hash in JSON is not a GC root. Pin only the base tree, not its whole history.
    bases = prefix.replace(_PREFIX, _BASES)
    changes = [f"create {prefix}{seq} {commit}\n", f"create {bases}{seq} {base}\n"]
    for old in history[_KEEP - 1:]:
        changes.extend((f"delete {prefix}{old['seq']} {old['commit']}\n", f"delete {bases}{old['seq']}\n"))
    _feed(git, ("update-ref", "--no-deref", "--stdin"), "".join(changes).encode())
    return dict(seq=seq, tree=tree, commit=commit, **meta)


def create_checkpoint(workspace, thread_id, kind="before", *, tree=None, base_tree=None):
    if kind not in _KINDS or any(not _OID.fullmatch(t) for t in (tree, base_tree) if t is not None):
        raise GitOpError(400, "invalid_request", "Invalid checkpoint options")
    git = _git(workspace)
    prefix = _prefix(git.root, thread_id)
    history = _history(git, prefix)
    effective_base = base_tree or (history[0]["tree"] if history else None)
    base_heads = _base_heads(git, history, effective_base) if effective_base else ()
    captured = tree or _snapshot(git, base_tree=effective_base, base_heads=base_heads)[0]
    return _store(git, prefix, history, kind, captured, base_tree)


def _target(history, seq):
    for row in history:
        if row["seq"] == seq:
            return row
    raise GitOpError(404, "checkpoint_not_found", "Checkpoint not found")


def _entries(git, tree):
    entries = {}
    for record in git._exec(("ls-tree", "-rz", tree)).decode().split("\0"):
        if record:
            meta, name = record.split("\t", 1)
            if (not meta.startswith(("100644 blob ", "100755 blob ")) or _protected(name)
                    or Path(name).anchor or ".." in Path(name).parts):
                raise GitOpError(403, "unsafe_path", "Unsafe checkpoint entry")
            entries[name] = meta
    return entries


def _preflight(root, paths, target):
    """A directory may be replaced only if every child was saved."""
    extra = {root / name for name in paths.keys() - target.keys()}
    aliases = {str(p).casefold(): p for p in extra}
    directories = set()
    conflict = GitOpError(409, "checkpoint_conflict", "Path is outside the protection snapshot")
    for name in target.keys() - paths.keys():
        path = root / name
        if extra.intersection(path.parents):  # Restoring a directory over a saved file.
            continue
        if not _plain(path).exists():
            continue
        alias = aliases.get(str(path).casefold())
        if alias and path.samefile(alias):
            continue
        if not path.is_dir():
            raise conflict
        directories.update(p for f in extra for p in f.parents if p.is_relative_to(path))
        if path not in directories:
            raise conflict
    for directory in directories:
        if any(p not in extra and p not in directories for p in directory.iterdir()):
            raise conflict
    return sorted(directories, key=lambda p: len(p.parts), reverse=True)


def _restore(git, tree, current, paths, target, directories):
    # Git may fail halfway. Materialize out of tree and never force-overwrite
    # a live file that appeared after the last check.
    with TemporaryDirectory() as tmp:
        with _index(git):
            git._write(("read-tree", tree))
            git._write(("checkout-index", "-a", "-f", "--prefix=" + Path(tmp).as_posix() + "/"))
        changed = GitOpError(409, "checkpoint_conflict", "Workspace changed during restore")
        if _snapshot(git)[0] != current:
            raise changed
        _preflight(git.root, paths, target)
        saved = _entries(git, current)
        for name, meta in saved.items():
            if target.get(name) != meta:
                if _eligible(git.root, name) != paths[name]:
                    raise changed
                (git.root / name).unlink()
        for directory in directories:
            _plain(directory).rmdir()
        for name, meta in target.items():
            if saved.get(name) != meta:
                path = _plain(git.root / name)
                path.parent.mkdir(parents=True, exist_ok=True)
                staged = Path(tmp) / name
                with staged.open("rb") as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                shutil.copymode(staged, path, follow_symlinks=False)


def restore_checkpoint(workspace, thread_id, seq):
    git = _git(workspace)
    prefix = _prefix(git.root, thread_id)
    history = _history(git, prefix)
    tree = _target(history, seq)["tree"]
    current, paths = _snapshot(git)
    target = _entries(git, tree)
    directories = _preflight(git.root, paths, target)
    protection = _store(git, prefix, history, "pre_restore", current, None)
    try:
        _restore(git, tree, current, paths, target, directories)
    except GitOpError as exc:
        exc.details["pre_restore_seq"] = protection["seq"]
        raise
    except OSError as exc:
        raise GitOpError(409, "checkpoint_conflict", "Could not restore workspace",
                         pre_restore_seq=protection["seq"]) from exc
    return dict(ok=True, seq=seq, pre_restore=protection)


def _base_heads(git, history, base_tree, *, max_seq=None):
    heads = []
    current = _current_head(git)
    if current:
        heads.append(current)
    for entry in history:
        if max_seq is not None and entry["seq"] > max_seq:
            continue
        if entry["tree"] != base_tree and entry["seq"] != max_seq:
            continue
        recorded = _recorded_head(git, entry)
        if recorded and recorded not in heads:
            heads.append(recorded)
    return heads


def _redact_from_heads(git, source, history, row, visible, reader, safe, remaining):
    """Redact checkpoint additions derived from tracked restricted files stripped out of base_tree."""
    heads = _base_heads(git, history, row["base_tree"], max_seq=row["seq"])
    if not heads:
        return remaining
    present = set(_tree_entries(git, row["base_tree"]))
    sources, by_oid = {}, {}
    origins = {}
    for commit in heads:
        tree = git.run("rev-parse", "--verify", "--quiet", commit + "^{tree}", codes=(0, 1)).decode().strip()
        if not tree:
            continue
        for path, (mode, oid) in _tree_entries(git, tree).items():
            if mode not in ("100644", "100755", "120000") or path in present:
                continue
            if not safe(path) or mode == "120000":
                key = f"{oid}:{path}"
                if key in origins:
                    continue
                oid_b, mode_b = oid.encode("ascii"), mode.encode("ascii")
                sources[key] = reader._Change(mode_b, b"000000", oid_b, b"0" * 40, b"D")
                origins[key] = path
                by_oid.setdefault(oid_b, []).append(path)
    if not sources:
        return remaining
    after_entries = {
        path: (mode.encode("ascii"), oid.encode("ascii"))
        for path, (mode, oid) in _tree_entries(git, row["tree"]).items()
        if mode in ("100644", "100755")
    }
    added, pair_by_path = {}, {}
    for pair in visible:
        path, _ = pair
        info = after_entries.get(path)
        if info is None:
            continue
        mode_b, oid_b = info
        added[path] = reader._Change(b"000000", mode_b, b"0" * 40, oid_b, b"A")
        pair_by_path[path] = pair
    if not added:
        return remaining
    blocked = set()
    matched_origin = {}
    for path, change in added.items():
        if change.new_oid in by_oid:
            blocked.add(path)
            names = set(by_oid[change.new_oid])
            if len(names) == 1:
                matched_origin[path] = next(iter(names))
    unmatched = {path: change for path, change in added.items() if path not in blocked}
    if unmatched:
        # Keep exact-matched restricted sources so a verbatim copy cannot shield an edited copy.
        moves, extra = reader._restricted_moves(source, (row["base_tree"], row["tree"]),
                                                unmatched, sources, lambda _: True)
        blocked.update(extra)
        for path, key in moves.items():
            matched_origin[path] = origins[key]
    for path in blocked:
        pair = pair_by_path[path]
        entry = visible.pop(pair)
        entry.update(redacted=True, diff="", additions=0, deletions=0, binary=False, truncated=False)
        origin = matched_origin.get(path)
        if origin is not None:
            delta = reader._json_size(origin) - reader._json_size(entry["orig_path"])
            if delta <= remaining:
                entry["orig_path"] = origin
                remaining -= delta
            elif entry["orig_path"] is not None:
                remaining += reader._json_size(entry["orig_path"]) - reader._json_size(None)
                entry["orig_path"] = None
        elif entry["orig_path"] is not None:
            remaining += reader._json_size(entry["orig_path"]) - reader._json_size(None)
            entry["orig_path"] = None
    return remaining


def checkpoint_diff(workspace, thread_id, seq, *, reader, max_bytes=262144):
    """The node supplies git-diff's reader; git-ops stays standalone."""
    git = _git(workspace)
    history = _history(git, _prefix(git.root, thread_id))
    row = _target(history, seq)
    rev = (row["base_tree"], row["tree"])
    git.env["GIT_ATTR_SOURCE"] = row["tree"]
    source = reader._Git(git.root, 20)
    source.command, source.env, source.deadline = git.command, git.env, git.deadline
    result = dict(seq=seq, files=[], diff="", redacted=False, binary=False, truncated=False,
                  additions=0, deletions=0)
    remaining = reader._JSON_LIMIT - reader._json_size(result) - 40
    budget = min(reader._limit(max_bytes), 262144)
    visible = {}

    def safe(path):
        try:
            return not _protected(path) and not reader.is_sensitive_path(path) and reader.relative_path(path) == path
        except ValueError:
            return False

    try:
        # Check historical paths against both policies before similarity reads.
        # File/directory swaps in these trees need not match the live checkout.
        candidates, collisions = reader._candidates(source, rev, safe=safe)
        for (path, old), indirect in candidates.items():
            redacted = indirect or any(not safe(p) for p in (path, old) if p)
            entry = dict(path=path, orig_path=old, additions=0, deletions=0, diff="", binary=False,
                         redacted=redacted, truncated=False, untracked=False)
            size = reader._json_size(entry) + 41
            if size > remaining:
                result["truncated"] = True
                break
            remaining -= size
            result["files"].append(entry)
            if not redacted:
                visible[path, old] = entry
        if visible:
            remaining = _redact_from_heads(git, source, history, row, visible, reader, safe, remaining)
        reader._tracked_stats(source, rev, visible, collisions)
        for entry in visible.values():
            reader._tracked_patch(source, rev, collisions, entry, 3, min(budget, remaining // 2))
            text = entry["diff"]
            # Charge the escaped UTF-8 patch twice (file and aggregate).
            if 2 * (reader._json_size(text) - 2) > remaining:
                text = text[:remaining // 12]
                entry.update(diff=text, truncated=True)
            remaining -= 2 * (reader._json_size(text) - 2)
            budget -= len(text.encode())
    except reader.GitReadError:
        raise GitOpError(500, "git_read_failed", "Git read failed") from None
    files = result["files"]
    result.update(diff="".join(f["diff"] for f in files),
                  **{k: sum(f[k] for f in files) for k in ("additions", "deletions")},
                  **{k: result[k] or any(f[k] for f in files) for k in ("redacted", "binary", "truncated")})
    return result
