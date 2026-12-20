"""Write actions on a registered worktree. The node supplies git-diff's path policy."""

from copy import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryFile
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import checkpoint as cp
from .runner import AGENT_DIRS, Git, GitOpError, _environment
from .worktree import (_allowed, _dirty, _is_managed, _plain, _read_file, _repository, _verify_identity,
                       _worktree_fields)

_BRANCH = re.compile(r"[\w][\w./-]{0,254}")
_DISCARD = "git/discard"


def _invalid(message):
    raise GitOpError(400, "invalid_request", message)


def _git(workspace, *, snapshot=False):
    root = Path(workspace).absolute()
    if any(root.is_relative_to(Path.home() / name) for name in AGENT_DIRS):
        raise GitOpError(403, "unsafe_path", "Protected workspace")
    if not _plain(root / ".git").exists():
        raise GitOpError(400, "not_git_repository", "Expected a Git workspace root")
    git = cp._git(root) if snapshot else Git(root)
    git.env["GIT_ATTR_NOSYSTEM"] = "1"
    git.command += ["-c", "gc.auto=0", "-c", "commit.gpgSign=false", "-c", "core.askPass=",
                    "-c", "credential.helper="]
    # Also validate the common dir before commands that delegate to another CLI.
    git._write(("rev-parse", "--is-inside-work-tree"))
    return git


def _probe(git):
    """Normal config for read-only probes only. Never run a write with this environment."""
    probe = copy(git)
    probe.command = [git.command[0], "--no-pager", "-c", "core.hooksPath=" + os.devnull,
                     "-c", "core.fsmonitor=false", "-c", "core.askPass=", "-c", "credential.helper="]
    probe.env = git.env.copy()
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        probe.env.pop(key, None)
        if key not in os.environ:
            continue
        value = os.environ[key]
        if key != "GIT_CONFIG_NOSYSTEM" and value and value != os.devnull:
            path = (git.root / value).resolve()
            if any(path.is_relative_to((Path.home() / name).resolve()) for name in AGENT_DIRS) or (
                    path.name != ".gitconfig" and cp._protected(path.name)):
                raise GitOpError(403, "unsafe_path", "Protected configuration path")
        probe.env[key] = value
    return probe


def _worktree_config(git, probe):
    crlf = probe._exec(("config", "--get", "core.autocrlf"), (0, 1)).decode().strip()
    if crlf:
        git.command += ["-c", "core.autocrlf=" + crlf]
    for key in ("core.excludesFile", "core.attributesFile"):
        value = probe._exec(("config", "--path", "--null", "--get", key), (0, 1)).decode().rstrip("\0")
        if not value or value == os.devnull:
            continue
        path = _plain(git.root / value)
        if cp._protected(str(path)) or path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise GitOpError(403, "unsafe_path", "Unsafe Git configuration file")
        git.command += ["-c", key + "=" + str(path)]


def _file(root, name, check):
    if (not isinstance(name, str) or not _allowed(name, False) or cp._protected(name)
            or any(p in (".", "..") for p in name.split("/"))):
        raise GitOpError(403, "unsafe_path", "Expected a safe relative path")
    try:
        info = check(root, name) if check else _plain(root / name).lstat()
    except FileNotFoundError:
        return  # Tracked deletion.
    except ValueError:
        raise GitOpError(403, "unsafe_path", "Unsafe workspace file") from None
    if info and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise GitOpError(403, "unsafe_path", "Expected a regular file")
    return info


def _index_entries(git, scope):
    # Limit explicit queries to the requested paths. An unmerged path has up
    # to three modes, and a regular last stage doesn't make the others safe.
    index = {}
    raw = git._exec(("ls-files", "-t", "-z", "--stage", "--abbrev=8", "--", *scope))
    for record in filter(None, raw.decode().split("\0")):
        entry, name = record.split("\t", 1)
        index.setdefault(name, []).append(entry.split())
    return index


def _select(git, paths, check, *, unstage=False, discard=False):
    all_files = paths == "*" and not discard
    if not all_files and (not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths)):
        _invalid("Expected file paths")
    scope = () if all_files else tuple(dict.fromkeys(paths))
    for name in scope:
        _file(git.root, name, check)

    index = _index_entries(git, scope)
    names = _staged(git, scope) if unstage else index.keys() | cp._names(git, "--others", "--", *scope)
    selected = {}
    for name in sorted(names) if all_files else scope:
        try:
            entries = index.get(name, ())
            if any(tag == "S" or mode not in ("100644", "100755") for tag, mode, _, _ in entries):
                raise GitOpError(403, "unsafe_path", "Indirect or sparse index entry")
            if all_files:
                _file(git.root, name, check)
            if name not in names:
                _invalid("Unknown or ignored file")
            if (discard or unstage) and any(stage != "0" for _, _, _, stage in entries):
                if all_files:
                    continue
                raise GitOpError(409, "merge_conflict", "Cannot discard or unstage an unmerged path")
            selected[name] = bool(entries)
        except GitOpError as exc:
            if not all_files or exc.code != "unsafe_path":
                raise
    return selected


def _check_filters(git, probe, names):
    if not names:
        return
    flags = probe._exec(("config", "--null", "--type=bool", "--get-regexp", r"^filter\..*\.required$"), (0, 1))
    required = dict(row.split("\n", 1) for row in flags.decode().split("\0") if row)
    with TemporaryFile() as stream:
        stream.write(b"".join(name.encode() + b"\0" for name in names))
        stream.seek(0)
        attrs = git._exec(("check-attr", "-z", "--stdin", "filter"), stdin=stream)
    for driver in attrs.decode().split("\0")[2::3]:
        if driver.lower() == "lfs" or required.get(f"filter.{driver}.required") == "true":
            raise GitOpError(409, "git_filter_required", "Required filter cannot run in isolated Git")


def _pathspec(git, args, names):
    # Never turn an empty selection into a whole-tree operation.
    if names:
        cp._feed(git, (*args, "--pathspec-from-file=-", "--pathspec-file-nul", "--"),
                 b"".join(name.encode() + b"\0" for name in names))


def _staged(git, scope=()):
    raw = git._exec(("diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                     "--no-textconv", "--ignore-submodules=none", "--", *scope))
    return set(filter(None, raw.decode().split("\0")))


def stage(workspace, paths, *, check=None):
    git = _git(workspace)
    probe = _probe(git)
    _worktree_config(git, probe)
    names = _select(git, paths, check)
    _check_filters(git, probe, names)
    _pathspec(git, ("add", "-A"), names)
    return dict(ok=True, count=len(names))


def unstage(workspace, paths, *, check=None):
    git = _git(workspace)
    names = _select(git, paths, check, unstage=True)
    # Path-limited reset uses the empty tree on an unborn branch.
    _pathspec(git, ("reset", "--quiet", "--no-refresh"), names)
    return dict(ok=True, count=len(names))


def _discard_refs(git):
    # One workspace-local undo slot, separate from all adapter/thread histories.
    ref = cp._prefix(git.root, _DISCARD) + "1"
    return ref, ref.replace(cp._PREFIX, cp._BASES)


def _absent_digest(names):
    # A tree cannot distinguish selected, absent paths from unselected ones.
    return sha256(b"\0".join(name.encode() for name in sorted(names))).hexdigest()


def _protect(git, saved):
    with cp._index(git):
        _pathspec(git, ("add", "-f"), [p for p in saved if saved[p]])
        tree = git._write(("write-tree",)).decode().strip()
    meta = dict(kind="pre_discard", tree=tree)
    absent = _absent_digest(name for name, info in saved.items() if info is None)
    commit = git._write(("commit-tree", tree, "-m", json.dumps(dict(meta, absent=absent)))).decode().strip()
    ref, receipt = _discard_refs(git)
    cp._feed(git, ("update-ref", "--no-deref", "--stdin"), f"update {ref} {commit}\ndelete {receipt}\n".encode())
    return dict(commit=commit, **meta)


def _fingerprint(path, info):
    if info is None:
        return None
    digest = sha256()
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise GitOpError(409, "checkpoint_conflict", "File changed during open")
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return [info.st_mode, digest.hexdigest()]


def _save_receipt(git, commit, metadata):
    ref, receipt = _discard_refs(git)
    with TemporaryFile() as stream:
        stream.write(json.dumps(metadata, ensure_ascii=False).encode())
        stream.seek(0)
        blob = git._write(("hash-object", "-w", "--stdin"), stdin=stream).decode().strip()
    cp._feed(git, ("update-ref", "--no-deref", "--stdin"), f"verify {ref} {commit}\ncreate {receipt} {blob}\n".encode())


def discard(workspace, paths, *, check=None):
    git = _git(workspace)
    probe = _probe(git)
    _worktree_config(git, probe)
    files = _select(git, paths, check, discard=True)
    _check_filters(git, probe, files)
    tracked = [p for p in files if files[p]]
    saved = {p: cp._eligible(git.root, p) for p in files}
    snapshot = _git(workspace, snapshot=True)
    protection = _protect(snapshot, saved)
    after = {}
    checked_out = False
    failure = None
    try:
        if any(cp._eligible(git.root, p) != saved[p] for p in files):
            raise GitOpError(409, "checkpoint_conflict", "Files changed during protection")
        if tracked:
            checked_out = True  # Even a failed checkout can have changed files.
            _pathspec(git, ("checkout",), tracked)
        for name in tracked:
            after[name] = _fingerprint(git.root / name, _file(git.root, name, check))
        for name in files:
            if files[name]:
                continue
            if not saved[name] or cp._eligible(git.root, name) != saved[name]:
                raise GitOpError(409, "checkpoint_conflict", "Untracked file changed")
            (git.root / name).unlink()
            after[name] = None
    except (GitOpError, OSError) as exc:
        failure = exc
    # Failed unlinks are untouched; a checkout without fingerprints is not reversible automatically.
    unverified = [name for name in tracked if name not in after] if checked_out else []
    if after or unverified:
        try:
            _save_receipt(snapshot, protection["commit"], dict(version=2, after=after, unverified=unverified))
        except (GitOpError, OSError) as exc:
            failure = failure or exc
    if failure:
        raise GitOpError(409, "checkpoint_conflict", "Discard incomplete; protection checkpoint preserved",
                         checkpoint_id=protection["commit"], unverified_paths=unverified) from failure
    return dict(ok=True, checkpoint_id=protection["commit"], pre_discard=protection)


def _parse_receipt(raw):
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        data = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(data, dict):
            raise ValueError
        # A legacy receipt can itself contain a file named "version".
        if type(data.get("version")) is not int:
            after, unverified = data, []
        else:
            if data["version"] != 2 or data.keys() != {"version", "after", "unverified"}:
                raise ValueError
            after, unverified = data["after"], data["unverified"]
        if not isinstance(after, dict) or not isinstance(unverified, list):
            raise ValueError
        for name in (*after, *unverified):
            if not isinstance(name, str) or not _allowed(name, False) or cp._protected(name):
                raise ValueError
        for value in after.values():
            if value is not None and (not isinstance(value, list) or len(value) != 2
                                      or type(value[0]) is not int or not isinstance(value[1], str)
                                      or not re.fullmatch("[0-9a-f]{64}", value[1])):
                raise ValueError
        return after, unverified
    except (ValueError, RecursionError):
        raise GitOpError(409, "invalid_checkpoint", "Invalid discard receipt") from None


def undo_discard(workspace, checkpoint_id=None, *, check=None):
    if checkpoint_id is not None and (not isinstance(checkpoint_id, str) or not cp._OID.fullmatch(checkpoint_id)):
        _invalid("Invalid discard checkpoint")
    git = _git(workspace, snapshot=True)
    ref, receipt = _discard_refs(git)
    commit = _rev(git, ref)
    if not commit or checkpoint_id is not None and checkpoint_id != commit:
        raise GitOpError(404, "checkpoint_not_found", "No matching discard to undo")
    blob = _rev(git, receipt)
    if not blob:
        raise GitOpError(409, "checkpoint_conflict", "Discard receipt missing; protection checkpoint preserved",
                         checkpoint_id=commit)
    after, unverified = _parse_receipt(git._exec(("cat-file", "blob", blob)))
    if unverified or not after:
        raise GitOpError(409, "checkpoint_conflict", "Discard not verified; protection checkpoint preserved",
                         checkpoint_id=commit, unverified_paths=unverified)
    # Check the set of checkouts missing from the tree independently
    # of today's index. Older protection commits only recorded kind and tree.
    try:
        tree, subject = git._exec(("show", "-s", "--format=%T %s", commit)).decode().split(" ", 1)
        meta = json.loads(subject)
        if not isinstance(meta, dict) or meta.get("kind") != "pre_discard" or meta.get("tree") != tree:
            raise ValueError
    except (ValueError, RecursionError):
        raise GitOpError(409, "invalid_checkpoint", "Invalid discard protection") from None
    before = cp._entries(git, tree)
    absent = meta.get("absent")
    if absent is not None and absent != _absent_digest(after.keys() - before.keys()):
        raise GitOpError(409, "invalid_checkpoint", "Invalid discard receipt")
    # An unlinked file must have saved bytes. Validate the entire plan before restoring any path.
    if any(expected is None and name not in before for name, expected in after.items()):
        raise GitOpError(409, "invalid_checkpoint", "Invalid discard receipt")
    # Either format may omit a failed unlink, but not an unverified checkout.
    if missing := sorted(before.keys() - after.keys()):
        indexed = set(git._exec(("ls-files", "-z", "--", *missing)).split(b"\0"))
        tracked_missing = [name for name in missing if name.encode() in indexed]
        if tracked_missing:
            raise GitOpError(409, "checkpoint_conflict",
                             "Discard receipt is incomplete; protection checkpoint preserved",
                             checkpoint_id=commit, unverified_paths=tracked_missing)
        # An omitted unlink is only safe to skip while the user's file still exists.
        missing_untracked = [name for name in missing if _file(git.root, name, check) is None]
        if missing_untracked:
            raise GitOpError(409, "checkpoint_conflict",
                             "Discard receipt is missing removed files; protection checkpoint preserved",
                             checkpoint_id=commit, unverified_paths=missing_untracked)
    # Every non-null fingerprint came from checkout, including files we
    # would overwrite rather than unlink. Validate the whole plan first.
    changed = GitOpError(409, "checkpoint_conflict", "Discarded files have since changed", checkpoint_id=commit)
    tracked = [name for name, expected in after.items() if expected is not None]
    if tracked:
        index = _index_entries(git, tracked)
        for name in tracked:
            match index.get(name):
                case [[tag, "100644" | "100755", _, "0"]] if tag != "S":
                    continue
                case None:
                    # Unstaging a new file can remove its index entry entirely.
                    raise changed
                case _:
                    raise GitOpError(409, "invalid_checkpoint", "Invalid discard receipt")
    saved = {}
    for name, expected in after.items():
        info = _file(git.root, name, check)
        saved[name] = cp._eligible(git.root, name) if info else None
        if _fingerprint(git.root / name, info) != expected:
            raise changed
    if tracked:
        # Unstage can turn identical checkout bytes into the user's only
        # copy. Compare content under checkout rules, not the raw restore
        # configuration. The fingerprint above already covers the live mode.
        worktree = copy(git)
        worktree.command = git.command.copy()
        worktree.env = git.env.copy()
        _worktree_config(worktree, _probe(git))
        mismatched = worktree._exec(("-c", "core.filemode=false", "diff", "--name-only", "-z", "--no-renames",
                                     "--no-ext-diff", "--no-textconv", "--", *tracked))
        if mismatched:
            raise GitOpError(409, "checkpoint_conflict", "Checkout differs from index; protection checkpoint preserved",
                             checkpoint_id=commit, unverified_paths=mismatched.decode().rstrip("\0").split("\0"))
    # Use raw bytes and only restore paths actually changed by this discard.
    restore = before.keys() & after.keys()
    if restore:
        with cp._index(git):
            git._write(("read-tree", tree))
            if any(cp._eligible(git.root, p) != saved[p] for p in restore):
                raise changed
            cp._feed(git, ("checkout-index", "-f", "-z", "--stdin"), b"".join(p.encode() + b"\0" for p in restore))
    for name in sorted(after.keys() - before.keys()):
        if cp._eligible(git.root, name) != saved[name]:
            raise changed
        _plain(git.root / name).unlink()
    cp._feed(git, ("update-ref", "--no-deref", "--stdin"),
             f"delete {ref} {commit}\ndelete {receipt} {blob}\n".encode())
    return dict(ok=True, checkpoint_id=commit)


def _identity(git):
    probe = _probe(git)
    values = [probe._exec(("config", "--no-includes", "--get", key), (0, 1)).decode().strip()
              for key in ("user.name", "user.email")]
    if not all(v and "\n" not in v for v in values):
        raise GitOpError(409, "git_identity_required", "Configure Git user.name and user.email first")
    for role in ("AUTHOR", "COMMITTER"):
        git.env[f"GIT_{role}_NAME"], git.env[f"GIT_{role}_EMAIL"] = values


def _head(git):
    return git.run("rev-parse", "--verify", "HEAD").decode().strip()


def _changes(git, *revisions):
    # --cached reads modes directly from the index, even if the working
    # file has been removed or replaced by an ordinary file.
    raw = git._exec(("diff", "--raw", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                     "--ignore-submodules=none", *revisions, "--"))
    records = iter(raw.decode().rstrip("\0").split("\0") if raw else ())
    changes = {}
    for record in records:
        old, new, _, _, status = record.split()
        if status == "U":
            raise GitOpError(409, "merge_conflict", "Resolve unmerged paths first")
        if new not in ("000000", "100644", "100755"):
            raise GitOpError(403, "unsafe_path", "Links and submodules are not allowed")
        changes[next(records)] = old == ":000000"
    return changes


def commit(workspace, message, *, check=None):
    if (not isinstance(message, str) or not message.strip() or "\0" in message
            or len(message.encode()) > 8192):
        _invalid("Expected a non-empty commit message up to 8 KiB")
    git = _git(workspace)
    for name in _changes(git, "--cached"):
        _file(git.root, name, check)
    _identity(git)
    cp._feed(git, ("commit", "--cleanup=verbatim", "-F", "-"), message.encode())
    return dict(ok=True, head=_head(git))


def _branch(value):
    if (not isinstance(value, str) or not _BRANCH.fullmatch(value) or ".." in value
            or any(not p or p.startswith(".") or p.endswith((".", ".lock")) for p in value.split("/"))):
        _invalid("Invalid branch name")
    return value


def _current(git, expected=None):
    name = git._exec(("symbolic-ref", "--quiet", "HEAD"), (0, 1)).decode().strip()
    if expected is not None and name != "refs/heads/" + _branch(expected):
        raise GitOpError(409, "branch_changed", "The checked-out branch changed")
    if not name.startswith("refs/heads/"):
        raise GitOpError(409, "detached_head", "Expected a checked-out branch")
    return _branch(name.removeprefix("refs/heads/"))


def merge_target(workspace, data_dir, source_branch=None, *, abort=False):
    """Resolve both leases without switching branches or trusting an HTTP path."""
    git, rows, _ = _repository(workspace, data_dir)
    main = Path(rows[0]["path"])
    if main != git.root:
        source_branch = _current(git, source_branch)
    elif source_branch is None and not abort:
        branches = git._exec(("for-each-ref", "--format=%(refname:strip=2)", "refs/heads/hyperade/")).decode().splitlines()
        if len(branches) != 1:
            _invalid("Specify a hyperade branch")
        source_branch = branches[0]
    if source_branch is not None and not _branch(source_branch).startswith("hyperade/"):
        _invalid("Expected a hyperade branch")
    if main != git.root:
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if git._write(common) != _git(main).run(*common):
            raise GitOpError(403, "unsafe_path", "Primary repository changed")
    task = next((Path(r["path"]) for r in rows[1:] if source_branch and r["branch"] == source_branch), None)
    return main, task, source_branch


def _primary(workspace):
    git = _git(workspace)
    primary = git.run("worktree", "list", "--porcelain", "-z").split(b"\0", 1)[0].decode()
    if Path(primary.removeprefix("worktree ")) != git.root:
        raise GitOpError(403, "unsafe_path", "Merge requires the primary checkout")
    return git


def _rev(git, ref):
    return git.run("rev-parse", "--verify", "--quiet", "--end-of-options", ref, codes=(0, 1)).decode().strip()


def _check_source_worktree(git, source_branch, data_dir=None):
    rows = list(_worktree_fields(git))
    if not rows:
        return
    primary_path = str(Path(rows[0]["worktree"]))
    unverifiable = "Cannot verify source worktree cleanliness before merge"
    for index, fields in enumerate(rows):
        if fields.get("branch") != "refs/heads/" + source_branch or "prunable" in fields:
            continue
        try:
            source_path = _plain(Path(fields["worktree"]).absolute())
            if any(source_path.is_relative_to(Path.home() / name) for name in AGENT_DIRS):
                raise GitOpError(403, "unsafe_path", "Protected workspace")
            if not source_path.is_dir() or not _plain(source_path / ".git").exists():
                raise GitOpError(409, "source_worktree_dirty", unverifiable)
            source_git = git.at(source_path)
            primary_git = source_git.at(git.root)
            if not _verify_identity(primary_git, source_git, source_path, source_branch):
                raise GitOpError(409, "source_worktree_dirty", unverifiable)
            row = dict(path=str(source_path), branch=source_branch)
            managed = index != 0 and _is_managed(row, primary_path, data_dir)
            dirty = _dirty(source_git, Path(primary_path) if managed else None)
            merging = bool(_rev(source_git, "MERGE_HEAD"))
        except (OSError, UnicodeError):
            raise GitOpError(409, "source_worktree_dirty", unverifiable) from None
        except GitOpError as exc:
            if exc.code in ("unsafe_path", "unsafe_git_config", "unsafe_git_command",
                            "git_timeout", "git_output_limit", "git_unavailable", "source_worktree_dirty"):
                raise
            raise GitOpError(409, "source_worktree_dirty", unverifiable) from None
        if dirty or merging:
            paths = sorted(name.decode("utf-8", "replace") for name in dirty)
            raise GitOpError(409, "source_worktree_dirty",
                             "Source worktree has uncommitted changes. Review and commit them before merging.",
                             dirty_paths=[p for p in paths if not cp._protected(p)][:50])


def _merge_plan(git, source):
    if git._exec(("config", "--name-only", "--get-regexp", r"^(merge\..*\.driver|branch\..*\.mergeoptions)$"), (0, 1)):
        raise GitOpError(403, "unsafe_git_config", "External merge options are not allowed")
    # Inspect the actual destinations after rename resolution, not just the
    # task's changes since the merge base. No checkout or real index update.
    raw = git._write(("merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", "HEAD", source),
                     codes=(0, 1))
    tree, *conflicts = raw.decode().rstrip("\0").split("\0")
    return _changes(git, "HEAD", tree), set(conflicts)


def merge(workspace, source_branch, *, target_branch=None, check=None, data_dir=None):
    if not _branch(source_branch).startswith("hyperade/"):
        _invalid("Expected a hyperade branch")
    git = _primary(workspace)
    branch = _current(git, target_branch)
    source = _rev(git, "refs/heads/" + source_branch)
    if not source or source_branch == branch:
        _invalid("Expected a different local task branch")
    if _rev(git, "MERGE_HEAD") or _staged(git):
        raise GitOpError(409, "dirty_worktree", "Finish the current changes before merging")
    _check_source_worktree(git, source_branch, data_dir)
    ahead = int(git.run("rev-list", "--count", f"HEAD..{source}").decode().strip() or "0")
    if ahead == 0:
        raise GitOpError(409, "nothing_to_merge", "Source branch has no new commits to merge.")
    changes, conflicts = _merge_plan(git, source)
    for name in changes.keys() | conflicts:
        if _file(git.root, name, check) and changes.get(name):
            raise GitOpError(409, "dirty_worktree", "Merge would overwrite a local file")
    _identity(git)
    # Git owns MERGE_MSG and removes it on commit/abort. Bind our marker to
    # both parents so a later manual merge cannot inherit abort permission.
    message = f"Merge {source_branch} into {branch}\n\nHyperADE-Merge: {_head(git)} {source}"
    _current(git, branch)
    git._write(("merge", "--no-ff", "--no-edit", "--no-autostash", "--no-overwrite-ignore",
                "-m", message, "--", source), codes=(0, 1))
    if _rev(git, "MERGE_HEAD"):
        paths = git._exec(("diff", "--name-only", "--diff-filter=U", "-z", "--no-ext-diff", "--no-textconv", "--"))
        conflicts = [p for p in paths.decode().split("\0") if p and not cp._protected(p)]
        raise GitOpError(409, "merge_conflict", "Resolve conflicts or abort", conflicts=conflicts[:100])
    if git._exec(("rev-list", "--max-count=1", "HEAD.." + source)):
        raise GitOpError(409, "git_failed", "Merge failed")
    return dict(ok=True, head=_head(git))


def _merge_source(git, source):
    directory = Path(git._exec(("rev-parse", "--absolute-git-dir")).decode().strip())
    try:
        message = _read_file(directory / "MERGE_MSG", 4 << 20).decode()
    except (OSError, UnicodeError):
        return None
    match = re.match(r"Merge (hyperade/[\w./-]+) into ([\w./-]+)\n\nHyperADE-Merge: (\w+) (\w+)\n", message)
    if match and match.groups()[1:] == (_current(git), _head(git), source):
        return match[1]


def merge_status(workspace):
    git = _git(workspace)
    source = _rev(git, "MERGE_HEAD")
    return dict(merging=bool(source), merge_source=_merge_source(git, source) if source else None)


def abort_merge(workspace, source_branch=None):
    git = _primary(workspace)
    source = _rev(git, "MERGE_HEAD")
    if not source:
        raise GitOpError(409, "no_merge_in_progress", "No merge to abort")
    owner = _merge_source(git, source)
    if not owner or source_branch and owner != source_branch:
        raise GitOpError(403, "merge_not_owned", "This merge was not started here")
    changes, conflicts = _merge_plan(git, source)
    if _staged(git) - changes.keys() - conflicts:
        raise GitOpError(409, "dirty_worktree", "Unstage unrelated changes before aborting")
    git._write(("merge", "--abort"))
    return dict(ok=True, head=_head(git))


def _push_destination(git, remote):
    if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", remote):
        _invalid("Invalid Git remote")
    # URL-specific helpers can take precedence over -c credential.helper=.
    if git._exec(("config", "--includes", "--name-only", "--get-regexp", r"^credential\..*\.helper$"), (0, 1)):
        raise GitOpError(403, "unsafe_git_config", "URL-specific credential helpers are not allowed")
    query = ("remote", "get-url", "--push", "--all", "--", remote)
    isolated = git._exec(query, (0, 2))
    if isolated != _probe(git)._exec(query, (0, 2)):
        raise GitOpError(403, "unsafe_git_config", "Push destination differs from normal Git")
    urls = isolated.decode().splitlines()
    if len(urls) != 1:
        _invalid("Expected one configured push destination")
    url = urls[0]
    if url.startswith(("https://", "ssh://")) or re.fullmatch(r"[\w.-]+@[\w.-]+:.+", url):
        return "https:ssh"
    # A local remote writes directly to this machine as the node user.
    if url.startswith("file://"):
        parsed = urlsplit(url)
        if parsed.netloc:
            _invalid("Expected a local Git directory")
        url = url2pathname(parsed.path)
    path = _plain(git.root / url)
    if (any(path.resolve().is_relative_to((Path.home() / name).resolve()) for name in AGENT_DIRS)
            or (path / "commondir").exists() or not _plain(path / "objects").is_dir()
            or not _plain(path / "refs").is_dir() or not _plain(path / "HEAD").is_file()
            or git._exec(("-C", str(path), "rev-parse", "--is-bare-repository")).strip() != b"true"):
        raise GitOpError(403, "unsafe_path", "Expected a plain local bare repository")
    return "file"


def push(workspace, remote="origin", set_upstream=False, *, expected_branch=None):
    if type(set_upstream) is not bool:
        _invalid("Expected boolean set_upstream")
    git = _git(workspace)
    branch = _current(git, expected_branch)
    protocol = _push_destination(git, remote)
    ref = "refs/heads/" + _current(git, branch)
    git.env.update(GIT_ALLOW_PROTOCOL=protocol, GIT_SSH_COMMAND="ssh -o BatchMode=yes",
                   GCM_INTERACTIVE="Never", SSH_ASKPASS_REQUIRE="never")
    command = [*git.command, "-c", f"remote.{remote}.mirror=false", "-c", "credential.interactive=false",
               "push", "--quiet", "--no-verify", "--no-signed", "--no-follow-tags", "--recurse-submodules=no"]
    if protocol == "file":
        # Local receive-pack runs in a separate Git context, without our -c overrides.
        command.append("--receive-pack=git -c core.hooksPath=" + os.devnull + " receive-pack")
    if set_upstream:
        command.append("--set-upstream")
    # Never inherit push.default, a configured push refspec or a mirror push.
    command += ["--", remote, f"{ref}:{ref}"]
    with TemporaryFile() as errors:
        try:
            result = subprocess.run(command, cwd=git.root, env=git.env, timeout=git.deadline - monotonic(),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors)
        except subprocess.TimeoutExpired:
            raise GitOpError(504, "git_timeout", "Git push timed out") from None
        if result.returncode:
            errors.seek(0)
            if re.search(rb"authentication|permission denied|could not read (username|password)|"
                         rb"terminal prompts disabled|access denied|error: (401|403)", errors.read(8192), re.I):
                raise GitOpError(409, "git_auth_required", "Git authentication required")
            raise GitOpError(409, "git_failed", "Git push failed")
    return dict(ok=True, remote=remote, branch=ref.removeprefix("refs/heads/"))


def _gh_env(git=None):
    env = git.env.copy() if git else _environment(Path.cwd())
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
               GH_NO_TELEMETRY="1", GIT_TERMINAL_PROMPT="0")
    if git:
        env.pop("GH_REPO", None)
        # gh may spawn Git. Pass on the same hooks and filter overrides.
        settings = [git.command[i + 1] for i, arg in enumerate(git.command) if arg == "-c"]
        env["GIT_CONFIG_COUNT"] = str(len(settings))
        for i, setting in enumerate(settings):
            key, _, value = setting.partition("=")
            env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def _gh_executable(*workspaces):
    found = shutil.which("gh")
    if not found or not Path(found).is_absolute():
        return None
    candidate = Path(found)
    path = candidate.resolve()
    if os.name == "nt" and path.suffix.lower() != ".exe":
        return None
    roots = [Path(root).resolve() for root in (Path.cwd(), *workspaces)]
    if any(candidate.is_relative_to(root) or path.is_relative_to(root) for root in roots):
        return None
    return str(path)


def _authenticated(exe):
    try:
        status = subprocess.run([exe, "auth", "status", "--active"], env=_gh_env(), timeout=8,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return status.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def pr_status(*workspaces):
    exe = _gh_executable(*workspaces)
    return dict(available=bool(exe), authenticated=bool(exe) and _authenticated(exe))


def create_pr(workspace, title, body, base=None, draft=False, *, expected_branch=None):
    if (not isinstance(title, str) or not title.strip() or not title.isprintable() or len(title) > 512
            or not isinstance(body, str) or "\0" in body or type(draft) is not bool):
        _invalid("Invalid pull request")
    if base is not None:
        _branch(base)
    git = _git(workspace)
    branch = _current(git, expected_branch)
    exe = _gh_executable(git.root)
    if not exe:
        raise GitOpError(503, "gh_unavailable", "GitHub CLI unavailable")
    if not _authenticated(exe):
        raise GitOpError(409, "gh_auth_required", "GitHub CLI authentication required")
    # An explicit head avoids the CLI's implicit push/fork workflow.
    args = [exe, "pr", "create", "--head", _current(git, branch), "--title", title, "--body-file", "-"]
    if base:
        args += ["--base", base]
    if draft:
        args.append("--draft")
    try:
        result = subprocess.run(args, cwd=git.root, env=_gh_env(git), timeout=git.deadline - monotonic(),
                                input=body.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise GitOpError(504, "git_timeout", "GitHub CLI timed out") from None
    url = result.stdout.decode().strip()
    match = re.fullmatch(r"https://[\w.-]+/[\w.-]+/[\w.-]+/pull/([1-9][0-9]{0,15})", url)
    if result.returncode or not match:
        raise GitOpError(409, "pr_failed", "Could not create pull request")
    return dict(url=url, number=int(match[1]))
