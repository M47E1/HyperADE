"""Worktree lifecycle with a repository-specific, node-owned destination."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .runner import Git, GitOpError, directory, display, forbidden, invalid, plain_stat, relative

_TASK = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,254}")
_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_PREFIX = "hyperade/"
_INCLUDE_LIMIT = 64 * 1024
_COPY_LIMIT = 16 << 20
_BASELINE_LIMIT = 1 << 20


def task_id(value):
    if not isinstance(value, str) or not _TASK.fullmatch(value):
        raise invalid("Invalid task_id")
    try:
        relative(value)
    except GitOpError:
        raise invalid("Invalid task_id") from None
    return value


def _oid(raw):
    value = raw.strip()
    if not _OID.fullmatch(value):
        raise GitOpError(500, "invalid_git_output", "Git returned an invalid commit ID")
    return value.decode("ascii")


def _open_plain(path, info):
    stream = os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                              | getattr(os, "O_BINARY", 0)), "rb")
    actual = os.fstat(stream.fileno())
    if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1 or not os.path.samestat(actual, info):
        stream.close()
        raise forbidden()
    return stream


def _regular(path):
    info = plain_stat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise forbidden()
    return info


def _include_plan(git, dest, allow_env):
    manifest = git.root / ".worktreeinclude"
    try:
        with _open_plain(manifest, _regular(manifest)) as stream:
            text = stream.read(_INCLUDE_LIMIT + 1)
        if len(text) > _INCLUDE_LIMIT:
            raise forbidden()
        lines = text.decode("utf-8-sig").split("\n")
    except FileNotFoundError:
        return {}, []
    except (GitOpError, OSError, UnicodeError):
        return {}, [".worktreeinclude"]
    planned, skipped, seen = {}, [], set()
    budget = _COPY_LIMIT
    for line in dict.fromkeys(line.strip(" \t\r") for line in lines):
        if not line or line.startswith("#"):
            continue
        try:
            git.remaining()
        except GitOpError:
            skipped.append(line)
            continue
        try:
            parts = relative(line, allow_env=allow_env)
            source, target = git.root.joinpath(*parts), dest.joinpath(*parts)
            key = os.path.normcase(str(target))
            if key in seen:
                raise forbidden()
            directory(source.parent)
            info = _regular(source)
            if info.st_size > budget:
                raise forbidden()
            with _open_plain(source, info) as stream:
                content = stream.read(budget + 1)
            if len(content) > budget:
                raise forbidden()
            directory(target.parent, create=True)
            try:
                plain_stat(target)
            except FileNotFoundError:
                pass
            else:
                raise forbidden()
            seen.add(key)
            budget -= len(content)
            planned["/".join(parts)] = (line, target, content)
        except (GitOpError, OSError):
            skipped.append(line)
    return planned, skipped


def _write_baseline(path, entries):
    data = json.dumps(entries, separators=(",", ":")).encode("ascii")
    if len(data) > _BASELINE_LIMIT:
        raise GitOpError(409, "git_output_limit", "Worktree include baseline exceeds the safety limit")
    staged = None
    try:
        directory(path.parent)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            staged = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
    except OSError:
        raise GitOpError(500, "worktree_baseline_unavailable", "Could not save the worktree include baseline") from None
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _includes(git, dest, allow_env, baseline):
    planned, skipped = _include_plan(git, dest, allow_env)
    # Persist the receipt before writing any bytes to ignored paths. A failed
    # publication leaves a conservative baseline rather than an unprotected file.
    _write_baseline(baseline, {name: [len(data), hashlib.sha256(data).hexdigest()]
                               for name, (_, _, data) in planned.items()})
    copied = []
    for name, (line, target, content) in planned.items():
        try:
            git.remaining()
            directory(target.parent)
            with target.open("xb") as stream:
                stream.write(content)
            copied.append(name)
        except (GitOpError, OSError):
            skipped.append(line)
    return copied, skipped


def _read_baseline(path):
    try:
        directory(path.parent)
        with _open_plain(path, _regular(path)) as stream:
            raw = stream.read(_BASELINE_LIMIT + 1)
        if len(raw) > _BASELINE_LIMIT:
            return None
        entries = json.loads(raw)
        if not isinstance(entries, dict):
            return None
        total = 0
        for name, record in entries.items():
            if ("/".join(relative(name, allow_env=True)) != name or not isinstance(record, list) or len(record) != 2
                    or type(record[0]) is not int or record[0] < 0
                    or not isinstance(record[1], str) or not re.fullmatch(r"[a-f0-9]{64}", record[1])):
                return None
            total += record[0]
        return entries if total <= _COPY_LIMIT else None
    except (GitOpError, OSError, ValueError, RecursionError):
        return None


def _include_changed(git, name, size, digest):
    target = git.root.joinpath(*name.split("/"))  # canonical relative path validated by _read_baseline
    try:
        directory(target.parent)
        info = _regular(target)
        if info.st_size != size:
            return True
        with _open_plain(target, info) as stream:
            data = stream.read(size + 1)
        return len(data) != size or hashlib.sha256(data).hexdigest() != digest
    except (GitOpError, OSError):
        return True  # missing, unreadable or now linked is not a clean copy


def _dirty(git, baseline=None):
    # Never invoke Git in nested submodule repositories. Treat a populated gitlink
    # as dirty as well: its independent working files must not be lost by default.
    _, status = git._run("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                         "--ignore-submodules=all", "--")
    paths = dict.fromkeys(record[3:] for record in status.split(b"\0") if record)
    # The status command deliberately ignores submodules. Compare HEAD with the
    # index only so a staged gitlink add, move, or removal is still visible.
    _, staged = git._run("diff", "--cached", "--raw", "-z", "--no-renames", "--ignore-submodules=dirty",
                         "--no-ext-diff", "--no-textconv", "--")
    records = iter(staged.split(b"\0"))
    for header, raw in zip(records, records):
        if b"160000" in header.removeprefix(b":").split(b" ", 2)[:2]:
            paths[raw] = None
    _, index = git._run("ls-files", "--stage", "-z", "--")
    for row in index.split(b"\0"):
        if row.startswith(b"160000 "):
            raw = row.partition(b"\t")[2]
            try:
                mount = git.root.joinpath(*relative(os.fsdecode(raw)))
                directory(mount.parent)
                if stat.S_ISDIR(plain_stat(mount).st_mode):
                    with os.scandir(mount) as children:
                        if next(children, None) is None:
                            continue
            except FileNotFoundError:
                continue
            except GitOpError:
                pass  # unsafe gitlink path: do not declare it clean
            paths[raw] = None
    entries = _read_baseline(baseline) if baseline is not None else {}
    if entries is not None:
        for name, (size, digest) in entries.items():
            git.remaining()
            raw = os.fsencode(name)
            if raw not in paths and _include_changed(git, name, size, digest):
                paths[raw] = None
    return paths, entries is not None


def _check_removal_tree(git):
    # Do not rely on platform-specific Git recursion to distinguish junctions
    # from directories. POSIX symbolic links themselves are safe to unlink.
    device = git.root.lstat().st_dev
    pending = [git.root]
    while pending:
        with os.scandir(pending.pop()) as children:
            for child in children:
                git.remaining()
                info = os.lstat(child.path) if os.name == "nt" else child.stat(follow_symlinks=False)
                if info.st_dev != device or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise forbidden()
                if stat.S_ISDIR(info.st_mode):
                    pending.append(child.path)


class Worktrees:
    """One operation budget; the caller serializes access to its managed tree store."""

    def __init__(self, workspace, data_dir, *, timeout=15):
        try:
            self.git = Git(workspace, timeout)
        except FileNotFoundError:
            raise invalid("Expected an existing Git workspace") from None
        self.root = directory(data_dir) / "worktrees"
        identity = os.fsencode(os.path.normcase(str(self.git.common)))
        self.bucket = self.root / hashlib.sha256(identity).hexdigest()

    def _rows(self):
        raw = self.git._run("worktree", "list", "--porcelain", "-z")[1]
        rows, fields = [], {}
        for item in raw.split(b"\0"):
            if item:
                key, _, value = item.partition(b" ")
                fields[key] = value
                continue
            if not fields:
                continue
            path = Path(os.fsdecode(fields[b"worktree"]))
            ref = display(fields.get(b"branch", b""))
            branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
            head = _oid(fields[b"HEAD"]) if b"HEAD" in fields else None
            rows.append((path, branch, head))
            fields = {}
        return rows

    def _inspect(self, path):
        git = Git(path, parent=self.git)
        if git.common != self.git.common:
            raise forbidden()
        return git

    def _baseline(self, name):
        return self.bucket / f"{name}.includes.json"

    def _check_metadata_targets(self, name):
        common = self.git.common
        for path in (common / "worktrees", common / "refs/heads/hyperade", common / "logs/refs/heads/hyperade"):
            try:
                directory(path, metadata=True)
                if path.name == "hyperade":
                    _regular(path / name)
            except FileNotFoundError:
                pass

    def list(self):
        rows = self._rows()
        result = []
        for path, branch, head in rows:
            managed_branch = bool(branch and branch.startswith(_PREFIX))
            row = dict(path=display(path), branch=branch, head=head, is_hyperade=managed_branch,
                       dirty=None, dirty_count=None, ahead=None, behind=None)
            if managed_branch and _TASK.fullmatch(name := branch[len(_PREFIX):]):
                row["task_id"] = name
            try:
                git = self._inspect(path)
            except (FileNotFoundError, GitOpError) as exc:
                if isinstance(exc, GitOpError) and exc.status not in (400, 403):
                    raise
            else:
                baseline = (self._baseline(path.name) if path.parent == self.bucket and _TASK.fullmatch(path.name)
                            else None)
                paths, complete = _dirty(git, baseline)
                row.update(dirty=bool(paths) if paths or complete else None,
                           dirty_count=len(paths) if complete else None)
                if head and head.strip("0"):
                    _, upstream = git._run("rev-parse", "--verify", "--quiet", "--end-of-options",
                                           "@{upstream}^{commit}", codes=(0, 1))
                    base = _oid(upstream) if upstream else rows[0][2]
                    if base and base.strip("0"):
                        ahead, behind = git._run("rev-list", "--left-right", "--count", f"{head}...{base}", "--")[1].split()
                        row.update(ahead=int(ahead), behind=int(behind))
            result.append(row)
        return result

    def create(self, name=None, base_ref="HEAD", *, allow_env_include=False, prepare=None):
        name = uuid4().hex if name is None else task_id(name)
        if (type(allow_env_include) is not bool or not isinstance(base_ref, str) or not _REF.fullmatch(base_ref)
                or ".." in base_ref):
            raise invalid("Invalid base_ref or allow_env_include")
        relative(base_ref)
        git = self.git
        code, target = git._run("rev-parse", "--verify", "--quiet", "--end-of-options", base_ref + "^{commit}", codes=(0, 1))
        if code:
            raise invalid("Unknown base_ref")
        head, branch = _oid(target), _PREFIX + name
        dest = self.bucket / name
        directory(self.bucket, create=True)
        try:
            plain_stat(dest)
        except FileNotFoundError:
            pass
        else:
            raise GitOpError(409, "worktree_exists", "Worktree destination already exists")
        self._check_metadata_targets(name)
        if prepare is not None:
            prepare(dest)
        git._run("worktree", "add", "-b", branch, "--", str(dest), head)
        copied, skipped = _includes(git, directory(dest), allow_env_include, self._baseline(name))
        return dict(task_id=name, path=str(dest), branch=branch, head=head, copied_files=copied, skipped_files=skipped)

    def delete(self, name, *, force=False, delete_branch=False):
        name = task_id(name)
        if type(force) is not bool or type(delete_branch) is not bool:
            raise invalid("Expected boolean delete options")
        branch, expected = _PREFIX + name, self.bucket / name
        rows = self._rows()
        target = next(((i, path, ref) for i, (path, ref, _) in enumerate(rows)
                       if path == expected or ref == branch), None)
        if target is None:
            if any(path.name == name or ref == name for path, ref, _ in rows):
                raise forbidden()
            raise GitOpError(404, "not_found", "Worktree not found")
        index, path, ref = target
        if index == 0 or path != expected or ref != branch:
            raise forbidden()
        try:
            path = directory(path)
        except FileNotFoundError:
            raise GitOpError(404, "not_found", "Worktree directory not found") from None
        if path != expected or not path.is_relative_to(self.root) or path == self.root:
            raise forbidden()
        git = self._inspect(path)
        if git.git_dir.parent != git.common / "worktrees":
            raise forbidden()
        self._check_metadata_targets(name)
        baseline = self._baseline(name)
        paths, complete = _dirty(git, baseline)
        if paths and not force:
            raise GitOpError(409, "dirty_worktree", "Worktree contains local changes",
                             dirty_paths=[display(raw) for raw in list(paths)[:50]])
        if not complete and not force:
            raise GitOpError(409, "worktree_baseline_unavailable", "Worktree include baseline is unavailable")
        _check_removal_tree(git)
        # Use Git's own remove (and its independent cleanliness check when unforced).
        anchor = self._inspect(rows[0][0]) if self.git.root == path else self.git
        if anchor is not git:
            anchor.command += git.filter_options
        _, current = git._run("symbolic-ref", "--quiet", "HEAD", codes=(0, 1))
        if current.strip() != ("refs/heads/" + branch).encode("ascii"):
            raise forbidden()
        anchor._run("worktree", "remove", *(("--force",) if force else ()), "--", str(path))
        result = dict(task_id=name, branch=branch, path=str(path), removed=True, branch_deleted=False)
        try:
            baseline.unlink(missing_ok=True)
        except OSError:
            result["baseline_cleanup_pending"] = True
        if delete_branch:
            try:
                anchor._run("branch", "-D", "--", branch)
                result["branch_deleted"] = True
            except GitOpError as exc:
                result["branch_error"] = exc.code
        return result
