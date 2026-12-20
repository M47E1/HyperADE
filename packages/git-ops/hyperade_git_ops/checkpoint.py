"""Parentless snapshots in private refs. Never check out a branch or use the real index."""

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory, TemporaryFile
from unicodedata import normalize

from .provenance import (CHECKPOINT_KINDS as _KINDS, CHECKPOINT_PREFIX as _PREFIX, CONTENT_LIMIT,
                         OID as _OID, Origins, checkpoint_scope as _raw_scope, index_entries,
                         inherited_sources, recent_checkpoint)
from .runner import AGENT_DIRS, Git, GitOpError
from .worktree import _plain, _protected as _identity

_BASES = "refs/hyperade/checkpoint-bases/"
_KEEP = 30
_STATS = ("files_changed", "additions", "deletions")


def _case_name(parent, name, info):
    # Case-sensitive volumes can still equate NFC and NFD. Only enumerate the
    # parent after a different spelling identifies the same physical directory.
    if not info.st_ino:
        return name
    nfc = normalize("NFC", name)
    for alternate in (name.swapcase(), nfc, normalize("NFD", name)):
        if alternate == name:
            continue
        try:
            alias = os.stat(alternate, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                continue
            raise
        if os.path.samestat(info, alias):
            folded = nfc.casefold()
            with os.scandir(parent) as entries:
                for entry in entries:
                    if (normalize("NFC", entry.name).casefold() == folded
                            and os.path.samestat(info, entry.stat(follow_symlinks=False))):
                        return entry.name
            break
    return name


def _case_root(root, *, allow_missing=False):
    """Recover on-disk spelling, not an inode-based ref (cleanup runs after removal)."""
    if os.name == "nt":
        return root
    root = Path(root)
    parts = list(root.parts)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root.anchor, flags)
    try:
        for index, name in enumerate(parts[1:], 1):
            try:
                child = os.open(name, flags, dir_fd=parent)
            except FileNotFoundError:
                if not allow_missing:
                    raise
                break  # Preserve a removed worktree suffix verbatim.
            old, parent = parent, child
            try:
                parts[index] = _case_name(old, name, os.fstat(parent))
            finally:
                os.close(old)
    finally:
        os.close(parent)
    return Path(*parts)


def _scope(root):
    return _raw_scope(_case_root(root))


def _scopes(root, canonical):
    # Older releases hashed the caller's spelling. Only write to the first scope.
    return tuple(dict.fromkeys((_raw_scope(canonical), _raw_scope(root))))


def _thread(thread_id):
    return sha256(thread_id.encode()).hexdigest()[:40] + "/"


def _prefix(root, thread_id):
    return _scope(root) + _thread(thread_id)


def _git(workspace):
    root = Path(workspace).absolute()
    if any(root.is_relative_to(Path.home() / name) for name in AGENT_DIRS):
        raise GitOpError(403, "unsafe_path", "Protected workspace")
    if not _plain(root / ".git").exists():
        raise GitOpError(400, "not_git_repository", "Expected a Git workspace root")
    root = _case_root(root)
    if any(root.is_relative_to(Path.home() / name) for name in AGENT_DIRS):
        raise GitOpError(403, "unsafe_path", "Protected workspace")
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
    if (os.name != "nt" and "\\" in name) or _identity(name):
        return True
    for part in name.replace("\\", "/").casefold().split("/"):
        part = part.rstrip(" .")
        if (part in (".gnupg", "node_modules", ".scratch", ".hyperade-private", "receipts",
                     ".env", "nodes.json", "ssh-nodes.json", "notify.json", "setup.json", "secrets.json")
                or part.startswith((".env.", ".token-", "id_rsa", "id_ed25519", "state.db"))
                or any(part.startswith(agent + "-") for agent in AGENT_DIRS)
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


def _tree_entries(git, ref, codes=(0,)):
    entries = {}
    for record in git._exec(("ls-tree", "-rz", ref), codes).decode().split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            mode, kind, oid = meta.split(" ", 2)
            if kind == "blob":
                entries[path] = (mode, oid)
    return entries


def _blob(git, oid):
    # Content comparison uses object handles only. Never open a protected
    # worktree path, pass bytes on the command line or create a candidate blob.
    try:
        return git._exec(("cat-file", "blob", oid), limit=CONTENT_LIMIT)
    except GitOpError as exc:
        if exc.code != "git_output_limit":
            raise
        return None


def _read_live_prefix(root, name, expected):
    try:
        path = _plain(root / name)
        with path.open("rb") as stream:
            actual = os.fstat(stream.fileno())
            # Windows fstat and lstat can report distinct ctimes for the
            # very same handle. Compare that field only between like probes.
            if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                    or (actual.st_dev, actual.st_ino) != expected[:2]
                    or _eligible(root, name) != expected):
                return None
            return stream.read(CONTENT_LIMIT + 1)
    except (OSError, GitOpError):
        return None


def _restricted(entries):
    return {path: oid for path, (mode, oid) in entries.items()
            if mode in ("100644", "100755", "120000") and (mode == "120000" or _protected(path))}


def _metadata(git, row):
    return json.loads(git._exec(("show", "-s", "--format=%s", row["commit"])))


def _previous(git, history, base, head):
    for entry in history:
        if entry["tree"] == base:
            return base, _metadata(git, entry)
    return recent_checkpoint(git.root, head, git._exec)


class _Lineage:
    """Resolve the real index and displaced sources before switching indexes."""

    def __init__(self, git, base=None, history=()):
        self.head = _current_head(git)
        self.entries = _tree_entries(git, self.head) if self.head else {}
        prior_tree, previous = _previous(git, history, base, self.head)
        self.before = _tree_entries(git, base or prior_tree) if base or prior_tree else self.entries
        self.hidden = previous.get("private", {})
        # A filtered base cannot tell which protected paths already existed.
        # With no checkpoint metadata, the real HEAD is the index baseline.
        prior = previous.get("head", self.head)
        self.index = dict(index_entries(git._exec(("ls-files", "--stage", "-z"))))
        raw = git._exec(("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--"))
        self.dirty = {r[3:]: r[:2] for r in raw.decode().split("\0") if r}
        indexed = _restricted(self.index)
        # Remember an index-only source even when the public tree deduplicates.
        self.staged = {p: oid for p, oid in indexed.items() if self.entries.get(p) != self.index[p]}
        committed = _restricted(self.entries)
        prior_index = committed if prior == self.head else {}
        if prior and prior != self.head and _OID.fullmatch(prior):
            prior_index = _restricted(_tree_entries(git, prior, codes=(0, 128)))
        candidates = indexed.items() | committed.items() | prior_index.items() | _restricted(self.before).items()
        self.present = {p: oid for p, oid in indexed.items() if self.dirty.get(p, "  ")[1] not in ("D", "M")}
        self.removed = candidates.difference(self.present.items())
        self.removed.update(inherited_sources(previous, self.present, git._exec))

        def read(oid):
            return _blob(git, oid)

        # A working-only displacement can explain new edits, not an unchanged
        # HEAD peer already present alongside that source in the index. Saving
        # a working edit (including pre-restore) does not change this boundary.
        self.origins = Origins(self.removed, read)
        earlier = self.removed.difference(indexed.items())
        self.head_origins = self.origins if earlier == self.removed else Origins(earlier, read)
        # Filtered trees omit both new and unchanged protected paths. Only a
        # newly present identity can explain the disappearance of a public file.
        self.known = prior_index.items() | previous.get("staged", {}).items()
        self.known.difference_update(map(tuple, previous.get("removed", ())))

    def filter(self, git, paths):
        kept = {}
        for name, info in paths.items():
            indexed = self.index.get(name)
            if indexed and indexed[0] == "120000":
                continue
            # An unchanged HEAD file may itself be a committed destination
            # omitted from the last public snapshot.
            entry = self.entries.get(name)
            before = self.before.get(name)
            if not self.removed or (entry and name not in self.dirty and name not in self.hidden and before == entry):
                kept[name] = info
                continue
            index_origins = self.origins if indexed != entry else self.head_origins
            if (indexed and indexed[0] in ("100644", "100755")
                    and (indexed != entry or before != indexed or name in self.hidden)
                    and index_origins.match(indexed[1])[0]):
                continue
            live_origins = self.head_origins if entry and name not in self.dirty else self.origins
            if not live_origins.match(load=lambda: _read_live_prefix(git.root, name, info))[0]:
                kept[name] = info
        return kept


def _remove_paths(git, names):
    if names:
        _feed(git, ("update-index", "--force-remove", "-z", "--stdin"),
              b"".join(p.encode() + b"\0" for p in names))


def _snapshot(git, lineage=None):
    lineage = lineage or _Lineage(git)
    head = lineage.head
    with _index(git):
        # Enumerate before reading HEAD: ignorecase would hide case-only renames.
        paths = {p: info for p in _names(git, "--others") if (info := _eligible(git.root, p))}
        paths = lineage.filter(git, paths)
        if head:
            git._write(("read-tree", "HEAD"))
            _remove_paths(git, _names(git, "--cached") - paths.keys())
        if paths:
            _feed(git, ("add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"),
                  b"".join(p.encode() + b"\0" for p in paths))
        tree = git._write(("write-tree",)).decode().strip()
        return tree, paths


def snapshot_tree(workspace):
    """Capture before dispatch, even when the adapter has not assigned a thread ID."""
    return _snapshot(_git(workspace))[0]


def _history(workspace, thread_id):
    root = Path(workspace).absolute()
    git = _git(root)
    scopes = _scopes(root, git.root)
    suffix = _thread(thread_id)
    prefixes = [scope + suffix for scope in scopes]
    raw = git._exec(("for-each-ref", "--format=%(refname) %(objectname) %(tree) %(subject)", *prefixes))
    rows = {}
    for line in raw.decode().splitlines():
        try:
            ref, commit, tree, subject = line.split(" ", 3)
            head, _, number = ref.rpartition("/")
            seq = int(number)
            meta = json.loads(subject)
            if (head + "/" not in prefixes or seq < 1 or seq in rows or number != str(seq)
                    or not _OID.fullmatch(commit) or not _OID.fullmatch(tree)
                    or not _OID.fullmatch(meta["base_tree"]) or meta["kind"] not in _KINDS
                    or not isinstance(meta["ts"], str) or len(meta["ts"]) > 40
                    or any(type(meta[k]) is not int or meta[k] < 0 for k in _STATS)):
                raise ValueError
            rows[seq] = dict(seq=seq, tree=tree, commit=commit,
                             **{k: meta[k] for k in ("base_tree", "kind", "ts", *_STATS)})
        except (ValueError, TypeError, KeyError):
            raise GitOpError(409, "invalid_checkpoint", "Invalid checkpoint metadata") from None
    return git, scopes, [rows[seq] for seq in sorted(rows, reverse=True)]


def list_checkpoints(workspace, thread_id):
    _, _, history = _history(workspace, thread_id)
    return history


def _scope_refs(git, scopes):
    heads = [head for scope in scopes for head in (scope, scope.replace(_PREFIX, _BASES))]
    refs = git._exec(("for-each-ref", "--format=%(refname) %(objectname)", *(head + "*/*" for head in heads)))
    valid = re.compile(f"({'|'.join(heads)})" + r"[0-9a-f]{40}/[1-9][0-9]*")
    for line in refs.decode(errors="replace").splitlines():
        ref, commit = line.split()
        if _OID.fullmatch(commit) and valid.fullmatch(ref):
            yield ref, commit


def _migrate_scope(git, canonical, legacy):
    # Move only this verified alias's refs and pins, across all threads. Never
    # overwrite a destination or remove a source changed since enumeration.
    source, destination = legacy.removeprefix(_PREFIX), canonical.removeprefix(_PREFIX)
    changes = []
    for ref, oid in _scope_refs(git, (legacy,)):
        target = ref.replace(source, destination, 1)
        changes.extend((f"create {target} {oid}\n", f"delete {ref} {oid}\n"))
    if changes:
        _feed(git, ("update-ref", "--no-deref", "--stdin"), "".join(changes).encode())


def _clear_checkpoints(git, root):
    scopes = _scopes(root, _case_root(root, allow_missing=True))
    deletes = [f"delete {ref} {oid}\n" for ref, oid in _scope_refs(git, scopes)]
    if deletes:
        _feed(git, ("update-ref", "--no-deref", "--stdin"), "".join(deletes).encode())


def _tree_private(git, base, tree, lineage):
    """Resolve provenance once, before Git can assign a public rename or template."""
    if base == tree:
        return {}, []
    before, after = _tree_entries(git, base), _tree_entries(git, tree)
    old, new = _restricted(before), _restricted(after)
    # Absence from a policy-filtered tree is not a deletion. Only lineage
    # observed against the real index and checkout can supply displaced blobs.
    sources = {(p, oid) for p, oid in lineage.removed if new.get(p) != oid}
    private = {p: None for p in old.keys() | new.keys() if before.get(p) != after.get(p)}
    # Apply the same normalization in reverse, but only to public deletions.
    incoming = (lineage.present.items() | new.items()) - (lineage.known | old.items())
    # A filtered base paired with a raw tree can manufacture an A row. Exclude
    # it from historical rename pairing as well as the public stats projection.
    projected_adds = [p for p, oid in new.items() if p not in before and (p, oid) not in incoming]
    reverse = Origins(incoming, lambda oid: _blob(git, oid))
    for path in before.keys() - after.keys():
        if path not in private and reverse.match(before[path][1])[0]:
            private[path] = None
    if sources:
        origins = Origins(sources, lambda oid: _blob(git, oid))
        for path in before.keys() | after.keys():
            if path in private or before.get(path) == after.get(path):
                continue
            if path in before and origins.match(before[path][1])[0]:
                private[path] = None
            elif path in after:
                hidden, origin = origins.match(after[path][1])
                if hidden:
                    private[path] = origin
    return private, projected_adds


def _stats(git, base, tree, private):
    if base == tree:
        return dict.fromkeys(_STATS, 0)
    # Filtering already paired numstat rows cannot recover a public rename
    # displaced by a private match. Run Git's matcher on the public pair.
    if private:
        with _index(git):
            def public(ref):
                git._write(("read-tree", ref))
                _remove_paths(git, private)
                return git._write(("write-tree",)).decode().strip()

            base, tree = public(base), public(tree)
    git.env["GIT_ATTR_SOURCE"] = tree
    raw = git._exec(("diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv",
                     "--find-renames", base, tree, "--"))
    files = additions = deletions = 0
    records = iter(raw.removesuffix(b"\0").split(b"\0") if raw else ())
    for record in records:
        added, removed, name = record.split(b"\t", 2)
        if not name:
            next(records), next(records)  # -z rename: two separately terminated paths
        files += 1
        if added != b"-":
            additions += int(added)
            deletions += int(removed)
    return dict(files_changed=files, additions=additions, deletions=deletions)


def _current_head(git):
    value = git.run("rev-parse", "--verify", "--quiet", "HEAD", codes=(0, 1)).decode().strip()
    return value if _OID.fullmatch(value) else None


def _store(git, scopes, thread_id, history, kind, tree, base, restore_seq=None, *, lineage=None):
    # Persist the upgrade on a write (even a deduplicated one), never on GET.
    if len(scopes) > 1:
        _migrate_scope(git, *scopes)
    prefix = scopes[0] + _thread(thread_id)
    last = history[0] if history else None
    base = base or (last["tree"] if last else tree)
    lineage = lineage or _Lineage(git, base, history)
    # Removing only a protected file can leave both HEAD and the public
    # tree unchanged. Do not deduplicate away the sole record of that move.
    removed = [list(pair) for pair in sorted(lineage.removed)]
    if last and tree == last["tree"] and kind != "pre_restore":
        previous = _metadata(git, last)
        if (previous.get("head") == lineage.head and previous.get("staged", {}) == lineage.staged
                and previous.get("removed", []) == removed):
            return None
    seq = last["seq"] + 1 if last else 1
    private, projected_adds = _tree_private(git, base, tree, lineage)
    meta = dict(kind=kind, base_tree=base, ts=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                **_stats(git, base, tree, private))
    # The public API never includes provenance. Persist decisions alongside
    # the exact tree pair so later reads need neither private blobs nor live paths.
    commit_meta = dict(meta, head=lineage.head, staged=lineage.staged, removed=removed, private=private)
    if projected_adds:
        commit_meta["projected_adds"] = projected_adds
    with TemporaryFile() as stream:
        stream.write(json.dumps(commit_meta, separators=(",", ":")).encode())
        stream.seek(0)
        commit = git._write(("commit-tree", tree, "-F", "-"), stdin=stream).decode().strip()
    # A hash in JSON is not a GC root. Pin only the base tree, not its whole history.
    bases = prefix.replace(_PREFIX, _BASES)
    changes = [f"create {prefix}{seq} {commit}\n", f"create {bases}{seq} {base}\n"]
    # The undo snapshot must survive a partial checkout, as must its restore
    # target. Retire the oldest *other* pair in the same ref transaction.
    excess = len(history) + 1 - _KEEP
    for old in reversed(history):
        if excess <= 0:
            break
        if old["seq"] == restore_seq:
            continue
        changes.extend((f"delete {prefix}{old['seq']} {old['commit']}\n",
                        f"delete {bases}{old['seq']} {old['base_tree']}\n"))
        excess -= 1
    _feed(git, ("update-ref", "--no-deref", "--stdin"), "".join(changes).encode())
    return dict(seq=seq, tree=tree, commit=commit, **meta)


def create_checkpoint(workspace, thread_id, kind="before", *, tree=None, base_tree=None):
    if kind not in _KINDS or any(not _OID.fullmatch(t) for t in (tree, base_tree) if t is not None):
        raise GitOpError(400, "invalid_request", "Invalid checkpoint options")
    git, scopes, history = _history(workspace, thread_id)
    effective_base = base_tree or (history[0]["tree"] if history else None)
    lineage = _Lineage(git, effective_base, history)
    captured = tree or _snapshot(git, lineage)[0]
    return _store(git, scopes, thread_id, history, kind, captured, base_tree, lineage=lineage)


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
    git, scopes, history = _history(workspace, thread_id)
    tree = _target(history, seq)["tree"]
    current, paths = _snapshot(git)
    target = _entries(git, tree)
    directories = _preflight(git.root, paths, target)
    protection = _store(git, scopes, thread_id, history, "pre_restore", current, None, seq)
    try:
        _restore(git, tree, current, paths, target, directories)
    except GitOpError as exc:
        exc.details["pre_restore_seq"] = protection["seq"]
        raise
    except OSError as exc:
        raise GitOpError(409, "checkpoint_conflict", "Could not restore workspace",
                         pre_restore_seq=protection["seq"]) from exc
    return dict(ok=True, seq=seq, pre_restore=protection)


def checkpoint_diff(workspace, thread_id, seq, *, reader, max_bytes=262144):
    """The node supplies git-diff's reader; git-ops stays standalone."""
    git, _, history = _history(workspace, thread_id)
    row = _target(history, seq)
    rev = (row["base_tree"], row["tree"])
    git.env["GIT_ATTR_SOURCE"] = row["tree"]
    source = reader._Git(git.root, 20)
    source.command, source.env, source.deadline = git.command, git.env, git.deadline
    # Unlike a live diff, this unfiltered response cannot prove how a file chip was parsed.
    result = dict(seq=seq, path_separator=os.sep, files=[], diff="", redacted=False, binary=False, truncated=False,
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
        meta = _metadata(git, row)
        private = meta.get("private")
        projected_adds = meta.get("projected_adds", ())
        removed = meta.get("removed")
        if private is None:  # Legacy checkpoints predate stored per-tree decisions.
            lineage = _Lineage(git, rev[0], [r for r in history if r["seq"] < seq])
            removed = lineage.removed
            private, projected_adds = _tree_private(git, *rev, lineage)
        sources = {(p, oid.encode("ascii")) for p, oid in removed} if removed is not None else None
        candidates, collisions = reader._candidates(source, rev, safe=safe, private=private,
                                                    removed_sources=sources, projected_adds=set(projected_adds))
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
