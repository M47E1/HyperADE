"""Branchless snapshots of a Git workspace, using only a disposable index."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfile
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile
from threading import RLock
from time import monotonic

from .runner import Git, GitOpError, directory, forbidden, invalid, plain_stat, relative, sensitive_segment
from .worktree import _oid, _regular

_KEEP = 30
_KINDS = {"before", "after", "pre_restore", "pre_discard"}
_COUNTS = ("files_changed", "additions", "deletions")
_SEQUENCE = re.compile(r"[0-9]{6,10}")
_LOCK = RLock()


def _identity(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise invalid("Invalid checkpoint identity")
    try:
        return value.encode("utf-8")
    except UnicodeError:
        raise invalid("Invalid checkpoint identity") from None


def _source(git):
    return sha256(os.fsencode(os.path.normcase(git.root)) + b"\0"
                  + os.fsencode(os.path.normcase(git.git_dir))).hexdigest()


def _prefix(git, thread_id):
    return f"refs/hyperade/checkpoints/{_source(git)}/{sha256(_identity(thread_id)).hexdigest()}/"


def _seq(value):
    if type(value) is not int or not 0 < value < 10**10:
        raise invalid("Expected a positive checkpoint sequence")
    return value


@contextmanager
def _budget(timeout):
    deadline = monotonic() + timeout
    if not _LOCK.acquire(timeout=timeout):
        raise GitOpError(504, "git_timeout", "Git operation timed out")
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise GitOpError(504, "git_timeout", "Git operation timed out")
        yield remaining
    finally:
        _LOCK.release()


def _open(workspace, timeout=30):
    try:
        git = Git(workspace, timeout=timeout)
    except FileNotFoundError:
        return None, None
    git.command += ["-c", "core.splitIndex=false", "-c", "core.sparseCheckout=false",
                    "-c", "index.sparse=false", "-c", "core.logAllRefUpdates=false",
                    "-c", "core.symlinks=false"]
    _, head = git._run("rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{tree}", codes=(0, 1))
    return git, _oid(head) if head else None


@contextmanager
def _temp_index(git):
    with TemporaryDirectory(prefix="hyperade-checkpoint-") as folder:
        path = Path(folder)
        yield path, dict(git.env, GIT_INDEX_FILE=str(path / "index"))


def _fields(raw):
    return raw.removesuffix(b"\0").split(b"\0") if raw else []


def _paths(git, env):
    return set(_fields(git._execute(("ls-files", "-z", "--cached", "--"), env=env)[1])) | set(
        _fields(git._execute(("ls-files", "-z", "--others", "--exclude-standard", "--"), env=env)[1]))


def _tree(git, tree):
    result = {}
    for row in _fields(git._execute(("ls-tree", "-r", "-z", tree))[1]):
        fields, _, name = row.partition(b"\t")
        mode, _, oid = fields.split()
        result[name] = (mode, _oid(oid))
    return result


def _parts(name):
    path = os.fsdecode(name)
    parts = relative(path)
    if "/".join(parts) != path or any(map(sensitive_segment, parts)):
        raise forbidden()
    return parts


def _protected(name):
    return any(map(sensitive_segment, os.fsdecode(name).replace("\\", "/").split("/")))


def _exact_pathspec(raw):
    # Even a literal directory pathspec matches descendants. Escaping the last
    # character in a glob pathspec makes Git match just this full name.
    name = os.fsdecode(raw)
    return b":(top,glob)" + os.fsencode(name[:-1].replace("[", "\\[") + "\\" + name[-1])


def _path(git, name):
    path = git.root
    parts = _parts(name)
    for idx, part in enumerate(parts):
        git.remaining()
        path /= part
        try:
            info = plain_stat(path)
        except FileNotFoundError:
            break
        if stat.S_ISDIR(info.st_mode):
            if (path / ".git").exists() or (path / ".git").is_symlink() or info.st_dev != git.root.stat().st_dev:
                raise forbidden()
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise forbidden()
        elif idx < len(parts) - 1:
            break  # a regular file currently blocks the rest of the path
        if idx == len(parts) - 1:
            return path, info
    return git.root.joinpath(*parts), None


def _metadata(git, prefix=None):
    # Ref and object writes must not traverse a linked directory or a linked ref.
    if prefix is None:
        objects = directory(git.common / "objects", metadata=True)
        with os.scandir(objects) as entries:
            for entry in entries:
                if re.fullmatch(r"[0-9a-f]{2}|pack|info", entry.name):
                    directory(Path(entry.path), metadata=True)
        return
    for root in (git.common, git.git_dir) if git.common != git.git_dir else (git.common,):
        for path in (root / prefix.rstrip("/"), root / "logs" / prefix.rstrip("/")):
            try:
                directory(path, metadata=True)
            except FileNotFoundError:
                continue
            with os.scandir(path) as entries:
                for entry in entries:
                    if not _SEQUENCE.fullmatch(entry.name):
                        raise forbidden()
                    _regular(Path(entry.path))


def _capture(git, head):
    _metadata(git)
    tracked = _tree(git, head)
    if any(_protected(name) or mode not in (b"100644", b"100755")
           for name, (mode, _) in tracked.items()):
        raise forbidden()
    with _temp_index(git) as (folder, env):
        git._execute(("read-tree", head), env=env)
        paths = set(tracked) | {name for name in _paths(git, env) if not _protected(name)}
        exact = []
        for raw in paths:
            _path(git, raw)
            exact.append(_exact_pathspec(raw))
        if exact:
            args = folder / "add-paths"
            args.write_bytes(b"\0".join(exact) + b"\0")
            with args.open("rb") as source:
                git._execute(("--no-literal-pathspecs", "add", "-A", "--pathspec-from-file=-",
                              "--pathspec-file-nul"), env=env, stdin=source)
        return _oid(git._execute(("write-tree",), env=env)[1])


def _rows(git, thread_id):
    source = _source(git)
    prefix = _prefix(git, thread_id)
    _metadata(git, prefix)
    _, raw = git._execute(("for-each-ref", "--format=%(refname)%00%(objectname)%00%(tree)%00%(contents:subject)",
                          prefix))
    rows = []
    for line in raw.splitlines():
        ref, oid, tree, message = line.split(b"\0", 3)
        name = ref.decode("ascii").removeprefix(prefix)
        if "/" in name or not _SEQUENCE.fullmatch(name) or name != f"{int(name):06d}" or not int(name):
            raise forbidden()
        try:
            data = json.loads(message)
            if (not isinstance(data, dict) or type(data.get("seq")) is not int or data["seq"] != int(name)
                    or data.get("thread_id") != thread_id or data.get("source") != source
                    or data.get("tree") != _oid(tree)
                    or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", data.get("base_tree", ""))
                    or (data.get("previous_seq") is not None and
                        (type(data["previous_seq"]) is not int or not 0 < data["previous_seq"] < data["seq"]))
                    or data.get("kind") not in _KINDS
                    or not isinstance(data.get("turn_id"), str) or not isinstance(data.get("ts"), str)
                    or any(type(data.get(key)) is not int or data[key] < 0 for key in _COUNTS)):
                raise ValueError
            record = {k: data[k] for k in ("seq", "kind", "turn_id", "ts", "tree", "base_tree", "previous_seq", *_COUNTS)}
        except (KeyError, ValueError, TypeError, RecursionError):
            raise GitOpError(409, "invalid_checkpoint", "Invalid checkpoint metadata") from None
        rows.append((record, _oid(oid)))
    return sorted(rows, key=lambda row: row[0]["seq"])


def _delete(git, prefix, rows):
    for row, oid in rows:
        git._execute(("update-ref", "--no-deref", "-d", f"{prefix}{row['seq']:06d}", oid))


def _publish(git, prefix, seq, commit, expired):
    # Saving and pruning are one transaction: a timeout cannot leave 31 refs.
    commands = ["start", "option no-deref", f"create {prefix}{seq:06d} {commit}"]
    for row, oid in expired:
        commands.extend(("option no-deref", f"delete {prefix}{row['seq']:06d} {oid}"))
    commands.extend(("prepare", "commit", ""))
    with TemporaryFile() as source:
        source.write("\n".join(commands).encode("ascii"))
        source.seek(0)
        git._execute(("update-ref", "--stdin"), stdin=source)


def _save(git, head, thread_id, turn_id, kind, tree, base=None):
    prefix = _prefix(git, thread_id)
    rows = _rows(git, thread_id)
    latest = rows[-1][0] if rows else None
    # Safety checkpoints are explicit undo targets even if the tree is unchanged.
    if latest and latest["tree"] == tree and kind in ("before", "after"):
        return None
    seq = _seq(latest["seq"] + 1 if latest else 1)
    base = base or (latest["tree"] if latest else head)
    previous = next((row["seq"] for row, _ in reversed(rows) if row["tree"] == base), None)
    counts = [0, 0, 0]
    stats = git._execute(("--attr-source=" + tree, "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                          "--no-relative", base, tree, "--"))[1]
    for row in _fields(stats):
        a, d, _ = row.split(b"\t", 2)
        counts[0] += 1
        counts[1] += int(a) if a != b"-" else 0
        counts[2] += int(d) if d != b"-" else 0
    meta = dict(seq=seq, kind=kind, turn_id=turn_id, ts=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                tree=tree, base_tree=base, previous_seq=previous, **dict(zip(_COUNTS, counts)))
    message = json.dumps(dict(meta, thread_id=thread_id, source=_source(git)), separators=(",", ":"))
    env = dict(git.env, GIT_AUTHOR_NAME="HyperADE", GIT_COMMITTER_NAME="HyperADE",
               GIT_AUTHOR_EMAIL="checkpoint@hyperade.invalid", GIT_COMMITTER_EMAIL="checkpoint@hyperade.invalid")
    _metadata(git)
    # A parent keeps this exact baseline Git-reachable, without retaining an
    # unbounded chain of expired checkpoint commits or moving ordinary branches.
    anchor = _oid(git._execute(("commit-tree", base, "--no-gpg-sign", "-m", "HyperADE checkpoint baseline"),
                               env=dict(env, GIT_AUTHOR_DATE="946684800 +0000",
                                        GIT_COMMITTER_DATE="946684800 +0000"))[1])
    commit = _oid(git._execute(("commit-tree", tree, "-p", anchor, "--no-gpg-sign", "-m", message), env=env)[1])
    _publish(git, prefix, seq, commit, rows[:max(0, len(rows) + 1 - _KEEP)])
    return meta


def snapshot_tree(workspace, *, timeout=4):
    """Capture before an adapter assigns its thread/turn IDs; do not publish a ref yet."""
    with _budget(timeout) as remaining:
        git, head = _open(workspace, remaining)
        return _capture(git, head) if head else None


def create_checkpoint(workspace, thread_id, turn_id, kind, *, before_tree=None, timeout=30):
    _identity(turn_id)
    _identity(thread_id)
    if not isinstance(kind, str) or kind not in _KINDS:
        raise invalid("Invalid checkpoint kind")
    if before_tree is not None:
        before_tree = _oid(_identity(before_tree))
    with _budget(timeout) as remaining:
        git, head = _open(workspace, remaining)
        if not head:
            return None
        tree = before_tree if kind == "before" and before_tree else _capture(git, head)
        return _save(git, head, thread_id, turn_id, kind, tree, before_tree if kind == "after" else None)


def list_checkpoints(workspace, thread_id):
    with _LOCK:
        git, head = _open(workspace)
        return [row for row, _ in _rows(git, thread_id)] if head else []


def _find(rows, seq):
    _seq(seq)
    for i, (row, _) in enumerate(rows):
        if row["seq"] == seq:
            return i, row
    raise GitOpError(404, "not_found", "Checkpoint not found")


def checkpoint_diff(workspace, thread_id, seq, *, render):
    """Diff against the exact Git-reachable baseline saved at capture time."""
    with _LOCK:
        git, head = _open(workspace)
        rows = _rows(git, thread_id) if head else []
        _, row = _find(rows, seq)

        def read(args):
            if args[0] not in ("diff", "cat-file"):
                raise forbidden()
            if args[0] == "diff":
                args = ("--attr-source=" + row["tree"], *args)
            return git._execute(args)

        def path_allowed(path):
            try:
                return bool(_parts(path))
            except GitOpError:
                return False

        return dict(render(git.root, read, row["base_tree"], row["tree"], path_allowed=path_allowed),
                    checkpoint_seq=seq, previous_seq=row["previous_seq"])


def _ignored(git, folder, names):
    if not names:
        return set()
    path = folder / "paths"
    path.write_bytes(b"\0".join(sorted(names)) + b"\0")
    with path.open("rb") as source:
        # check-ignore rejects even Git's global literal pathspec flag. The
        # paths here are already validated (including colons and wildcards).
        _, raw = git._execute(("--no-literal-pathspecs", "check-ignore", "--no-index", "-z", "--stdin"),
                             codes=(0, 1), stdin=source)
    return set(_fields(raw))


def _plan(git, folder, live, current, target):
    if any(mode not in (b"100644", b"100755") for mode, _ in target.values()):
        raise forbidden()
    live = {name for name in live if not _protected(name)}
    attr_dirs = {name.removesuffix(b".gitattributes") for name in current.keys() | target.keys()
                 if name.rsplit(b"/", 1)[-1] == b".gitattributes" and current.get(name) != target.get(name)}
    # Refuse case aliases rather than risk replacing a different path on Windows
    # or a case-insensitive macOS volume.
    spelling = {}
    for name in live | current.keys() | target.keys():
        parts = _parts(name)
        for i in range(1, len(parts) + 1):
            path = "/".join(parts[:i])
            if spelling.setdefault(path.casefold(), path) != path:
                raise forbidden()
    extras = (live | current.keys()) - target.keys()
    removals = {}
    for name in extras:
        path, info = _path(git, name)
        if info is not None and stat.S_ISREG(info.st_mode):
            removals[name] = path
    for name in _ignored(git, folder, removals.keys()):
        del removals[name]
    writes, dirs = {}, {}
    for name, entry in target.items():
        path, info = _path(git, name)
        if (current.get(name) == entry and info is not None and stat.S_ISREG(info.st_mode)
                and not any(name.startswith(parent) for parent in attr_dirs)):
            continue
        for parent in path.parents:
            if parent == git.root:
                break
            raw = os.fsencode(parent.relative_to(git.root).as_posix())
            _, parent_info = _path(git, raw)
            if parent_info is not None and stat.S_ISREG(parent_info.st_mode) and raw not in removals:
                raise forbidden()
        writes[name] = path
        if info is not None and stat.S_ISDIR(info.st_mode):
            pending = [path]
            while pending:
                parent = pending.pop()
                dirs[os.fsencode(parent.relative_to(git.root).as_posix()) + b"/"] = parent
                with os.scandir(parent) as children:
                    for child in children:
                        raw = os.fsencode(Path(child.path).relative_to(git.root).as_posix())
                        child_path, child_info = _path(git, raw)
                        if child_info and stat.S_ISDIR(child_info.st_mode):
                            pending.append(child_path)
                        elif raw not in removals:
                            raise forbidden()
    if _ignored(git, folder, writes.keys() | dirs.keys()):
        raise forbidden()
    return removals, dirs, writes


def _apply(git, folder, env, tree, plan):
    removals, dirs, writes = plan
    stage = folder / "checkout"
    stage.mkdir()
    git._execute(("read-tree", tree), env=env)
    paths = folder / "checkout-paths"
    if writes:
        paths.write_bytes(b"\0".join(sorted(writes)) + b"\0")
        with paths.open("rb") as source:
            # An empty destination needs no checkout-index force/bypass flag.
            git._execute(("--attr-source=" + tree, "checkout-index", "-z", "--stdin",
                          "--prefix=" + stage.as_posix() + "/"),
                         env=env, stdin=source)
    for name, path in removals.items():
        if _path(git, name)[1] is not None:
            path.unlink()
    for name, path in sorted(dirs.items(), key=lambda pair: -len(pair[1].parts)):
        _path(git, name[:-1])
        path.rmdir()
    for name, path in writes.items():
        _path(git, name)
        directory(path.parent, create=True)
        source = stage.joinpath(*_parts(name))
        info = _regular(source)
        # Same-directory replacement also works when the Git staging directory
        # is on another volume. Do not open or truncate the destination file.
        with NamedTemporaryFile(dir=path.parent, delete=False) as dst:
            temporary = Path(dst.name)
        try:
            copyfile(source, temporary)
            temporary.chmod(stat.S_IMODE(info.st_mode))
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def restore_checkpoint(workspace, thread_id, seq, *, required_kind=None):
    with _LOCK:
        git, head = _open(workspace)
        rows = _rows(git, thread_id) if head else []
        _, target = _find(rows, seq)
        if required_kind is not None and target["kind"] != required_kind:
            raise GitOpError(404, "not_found", "Checkpoint not found")
        tree = target["tree"]
        # If capture or persistence fails, never enter the working-tree writer.
        current = _capture(git, head)
        with _temp_index(git) as (folder, env):
            plan = _plan(git, folder, _paths(git, git.env), _tree(git, current), _tree(git, tree))
            safety = _save(git, head, thread_id, target["turn_id"], "pre_restore", current)
            try:
                _apply(git, folder, env, tree, plan)
            except (GitOpError, OSError):
                raise GitOpError(409, "restore_incomplete", "Restore did not finish; a safety checkpoint is available",
                                 pre_restore_seq=safety["seq"]) from None
        return dict(restored_seq=seq, pre_restore_seq=safety["seq"], files_restored=len(plan[2]),
                    files_removed=len(plan[0]))


def cleanup_thread_checkpoints(workspace, thread_id):
    """Delete only this thread's refs; never infer ownership from a worktree path."""
    with _LOCK:
        git, _ = _open(workspace)
        if git is None:
            return 0
        rows = _rows(git, thread_id)
        _delete(git, _prefix(git, thread_id), rows)
        return len(rows)
