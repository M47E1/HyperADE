"""Fixed Git writes for a registered worktree. No caller-supplied CLI flags."""

import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import NamedTemporaryFile, TemporaryFile
from urllib.parse import urlsplit
from uuid import uuid4

from . import checkpoint
from .runner import Git, GitOpError, _git_env, display, forbidden, invalid, plain_stat, run_cli
from .worktree import _dirty, _oid, _open_plain, _regular, task_id

_MAX_PATHS = 200
_MAX_CONFLICTS = 50
_REGULAR = {b"100644", b"100755"}
_REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}")
_PR_URL = re.compile(rb"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/([1-9][0-9]{0,11})")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")
_MERGE_ORIGIN = "hyperade-merge-origin"
_PUSH_AUTH_ERROR = re.compile(
    rb"^fatal: (?:could not read (?:Username|Password) for 'https://"
    rb"|Authentication failed for 'https://"
    rb"|unable to access 'https://[^\r\n]*': The requested URL returned error: (?:401|403)\b)", re.M,
)
DISCARD_THREAD = "workspace-discard"


def _open(workspace, *, timeout=15):
    try:
        git = Git(workspace, timeout=timeout)
    except FileNotFoundError:
        raise invalid("Expected an existing Git workspace") from None
    git.command += ["-c", "core.splitIndex=false", "-c", "core.sparseCheckout=false",
                    "-c", "index.sparse=false", "-c", "rerere.enabled=false"]
    return git


def _branch_ref(branch):
    if (not isinstance(branch, str) or branch == "HEAD" or not _BRANCH.fullmatch(branch)
            or ".." in branch or branch.endswith(".")
            or any(not p or p.startswith(".") or p.lower().endswith(".lock") for p in branch.split("/"))):
        raise invalid("Invalid branch name")
    return "refs/heads/" + branch


def _branch(git):
    _, ref = git._run("symbolic-ref", "--quiet", "HEAD", codes=(0, 1))
    if not ref.startswith(b"refs/heads/"):
        raise GitOpError(409, "detached_head", "A checked-out branch is required")
    branch = os.fsdecode(ref.rstrip(b"\n").removeprefix(b"refs/heads/"))
    _branch_ref(branch)
    return branch


def _head(git):
    _, raw = git._run("rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}", codes=(0, 1))
    return _oid(raw) if raw else None


def _optional_regular(path):
    try:
        return _regular(path)
    except FileNotFoundError:
        return None


def _paths_input(paths, *, all_allowed=True):
    if paths == "*" and all_allowed:
        return None
    if not isinstance(paths, list) or not 0 < len(paths) <= _MAX_PATHS:
        raise invalid("Expected a non-empty list of at most 200 paths")
    validated = []
    for path in paths:
        if not isinstance(path, str) or not 0 < len(path) <= 1024:
            raise invalid("Invalid Git path")
        # On POSIX an on-disk backslash is not a directory separator. Only
        # normalize caller input, never a filename returned by Git.
        try:
            raw = os.fsencode(path.replace("\\", "/"))
        except UnicodeError:
            raise invalid("Invalid Git path") from None
        checkpoint._parts(raw)
        validated.append(raw)
    return set(validated)


def action_path_allowed(path):
    """Validate a path for projecting a peer's conflict receipt; no filesystem I/O."""
    if not isinstance(path, str) or not 0 < len(path) <= 4096:
        return False
    try:
        checkpoint._parts(path.encode("utf-8"))
    except (GitOpError, UnicodeError):
        return False
    return True


def _select(git, paths, candidates):
    for name in paths or ():
        checkpoint._path(git, name)
    selected = []
    budget = 128 << 10
    for name in sorted(set(candidates)):
        # Bound both selection and the path receipt. Operators can select
        # smaller subsets if an all-path operation exceeds the limit.
        if checkpoint._protected(name):
            continue
        if paths is not None and not any(name == path or name.startswith(path + b"/") for path in paths):
            continue
        try:
            if len(name) > 4096:
                raise forbidden()
            checkpoint._path(git, name)
        except GitOpError as exc:
            if exc.code != "forbidden" or paths is not None:
                raise
            continue
        budget -= len(name) + 4
        if budget < 0:
            raise GitOpError(409, "git_output_limit", "Select a smaller set of changed paths")
        selected.append(name)
    return selected


def _index_modes(git):
    rows = git._run("ls-files", "--stage", "-z", "--")[1]
    entries = {}
    for row in checkpoint._fields(rows):
        header, _, name = row.partition(b"\t")
        entries.setdefault(name, set()).add(header.split(b" ", 1)[0])
    return entries


def _staged(git):
    return checkpoint._fields(git._run("diff", "--cached", "--name-only", "-z", "--no-renames",
                                      "--ignore-submodules=none", "--no-ext-diff", "--no-textconv", "--")[1])


def _path_command(git, args, paths):
    if paths:
        with TemporaryFile() as source:
            source.write(b"\0".join(map(checkpoint._exact_pathspec, paths)) + b"\0")
            source.seek(0)
            git._execute(("--no-literal-pathspecs", *args, "--pathspec-from-file=-",
                          "--pathspec-file-nul", "--"), stdin=source)


def _check_filters(git, paths):
    if not paths:
        return
    _, output = _stdin_command(git._execute, ("check-attr", "-z", "--stdin", "filter"), b"\0".join(paths) + b"\0")
    fields = checkpoint._fields(output)
    if (len(fields) != 3 * len(paths) or fields[::3] != paths
            or any(attr != b"filter" for attr in fields[1::3])):
        raise GitOpError(500, "invalid_git_output", "Could not verify Git filters")
    if any(value not in (b"", b"unspecified", b"unset") for value in fields[2::3]):
        raise GitOpError(409, "git_filter_unsupported", "Use your Git client for filter-managed paths")


def stage_paths(workspace, paths):
    paths = _paths_input(paths)
    git = _open(workspace)
    _optional_regular(git.git_dir / "index")
    checkpoint._metadata(git)
    records = git._run("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                       "--ignore-submodules=all", "--")[1]
    index = _index_modes(git)
    picked = _select(git, paths, (r[3:] for r in checkpoint._fields(records) if r[1:2] != b" "))
    if any(index.get(name, set()) - _REGULAR for name in picked):
        raise forbidden()
    _check_filters(git, picked)
    _path_command(git, ("add", "-A"), picked)
    return {"staged": len(picked), "paths": [display(p) for p in picked]}


def unstage_paths(workspace, paths):
    paths = _paths_input(paths)
    git = _open(workspace)
    _optional_regular(git.git_dir / "index")
    head = _head(git)
    picked = _select(git, paths, _staged(git))
    index, tree = _index_modes(git), checkpoint._tree(git, head) if head else {}
    if any(index.get(name, set()) - _REGULAR or (name in tree and tree[name][0] not in _REGULAR)
           for name in picked):
        raise forbidden()
    # On an unborn branch the index is the only staged copy. Remove just the
    # entry even if the on-disk file has been edited since staging.
    _path_command(git, ("reset", head) if head else ("rm", "--cached", "-f"), picked)
    return {"unstaged": len(picked), "paths": [display(p) for p in picked]}


def _discard_file(git, name):
    path, info = checkpoint._path(git, name)
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise forbidden()
    # A checkout could replace a blocking ancestor file to bring back its
    # former descendants. That ancestor is not part of this discard request.
    for parent in path.parents:
        if parent == git.root:
            break
        try:
            if not stat.S_ISDIR(plain_stat(parent).st_mode):
                raise forbidden()
        except (FileNotFoundError, NotADirectoryError):
            continue
    return path, info


def discard_paths(workspace, paths, *, thread_id=None):
    paths = sorted(_paths_input(paths, all_allowed=False))
    thread_id = DISCARD_THREAD if thread_id is None else thread_id
    checkpoint._identity(thread_id)
    git = _open(workspace)
    _optional_regular(git.git_dir / "index")
    head = _head(git)
    index, tree = _index_modes(git), checkpoint._tree(git, head) if head else {}
    spelling = {os.fsdecode(name).casefold() for name in index.keys() | tree.keys()}
    tracked, untracked = [], []
    for name in paths:
        if name not in index and name not in tree and os.fsdecode(name).casefold() in spelling:
            raise forbidden()  # Do not mistake an alias of a tracked file for an untracked file.
        _, info = _discard_file(git, name)
        if name in index:
            if index[name] - _REGULAR:
                raise forbidden()
            tracked.append(name)
        elif info is not None:
            untracked.append(name)
        else:
            raise invalid("Path does not identify a file in the workspace")
    _check_filters(git, tracked)
    # Do not unlink ignored files. Also refuse a live file that an existing
    # HEAD-based checkpoint could omit (for example a forced, ignored add).
    with checkpoint._temp_index(git) as (folder, _):
        if checkpoint._ignored(git, folder, set(untracked) | (set(tracked) - tree.keys() if head else set())):
            raise forbidden()
    seq = None
    if head:
        row = checkpoint.create_checkpoint(git.root, thread_id, uuid4().hex, kind="pre_discard",
                                           timeout=git.remaining())
        if row is None:
            raise GitOpError(409, "git_failed", "Could not save the discard checkpoint")
        seq = row["seq"]
    try:
        for name in tracked:
            _discard_file(git, name)
        _path_command(git, ("restore", "--worktree"), tracked)
        for name in untracked:
            path, info = _discard_file(git, name)
            if info is not None:
                path.unlink()
    except (OSError, GitOpError):
        if seq is None:
            raise
        raise GitOpError(409, "discard_incomplete", "Discard did not finish; a safety checkpoint is available",
                         pre_discard_seq=seq) from None
    return {"discarded": [display(p) for p in paths], "pre_discard_seq": seq}


def undo_discard(workspace, seq):
    return checkpoint.restore_checkpoint(workspace, DISCARD_THREAD, seq, required_kind="pre_discard")


def _text(value, maximum, *, nonempty=False):
    if not isinstance(value, str) or "\0" in value or (nonempty and not value.strip()):
        raise invalid("Invalid text")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise invalid("Invalid text") from None
    if len(encoded) > maximum:
        raise invalid("Text exceeds the size limit")
    return encoded


def _stdin_command(execute, args, data, **kwargs):
    with TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        return execute(args, stdin=source, **kwargs)


def _identity_env(git):
    env = dict(git.env)
    # The write command never enables global config. If needed, use a separate
    # read-only query for exactly the missing identity field; do not follow
    # global includes or load global filters, hooks, helpers or signing.
    global_env = {key: value for key, value in git.env.items() if key != "GIT_CONFIG_GLOBAL"}
    for key, field in (("user.name", "NAME"), ("user.email", "EMAIL")):
        query = ("--null", "--get", key)
        _, raw = git._execute(("config", *query), codes=(0, 1))
        if not raw:
            _, raw = git._execute(("config", "--global", "--no-includes", *query), env=global_env, codes=(0, 1))
        if raw:
            value = raw.removesuffix(b"\0")
            if value and not re.search(rb"[\x00-\x1f\x7f]", value):
                try:
                    text = value.decode("utf-8")
                except UnicodeError:
                    raise invalid("Git identity must be valid UTF-8") from None
                env["GIT_AUTHOR_" + field] = env["GIT_COMMITTER_" + field] = text
    return env


def commit_changes(workspace, message):
    data = _text(message, 8 << 10, nonempty=True)
    git = _open(workspace)
    _optional_regular(git.git_dir / "index")
    merging = _merge_head(git)
    if merging and _unmerged(git):
        raise GitOpError(409, "merge_conflict", "Resolve all conflicts before committing")
    staged = _staged(git)
    if not staged and not merging:
        raise GitOpError(409, "nothing_to_commit", "There are no staged changes")
    for name in staged:
        checkpoint._path(git, name)
    index = _index_modes(git)
    if any(index.get(name, set()) - _REGULAR for name in staged):
        raise forbidden()
    checkpoint._metadata(git)
    # Detached commits are allowed here (unlike push); return null for branch.
    _, ref = git._run("symbolic-ref", "--quiet", "--short", "HEAD", codes=(0, 1))
    _stdin_command(git._execute, ("commit", "--no-gpg-sign", "--cleanup=verbatim", "-F", "-"), data,
                   env=_identity_env(git))
    if merging:
        _clear_merge_origin(git)
    commit = _head(git)
    summary = git._execute(("log", "-1", "--format=%s", commit, "--"))[1].rstrip(b"\n")
    return dict(commit=commit, branch=display(ref.rstrip(b"\n")) if ref else None, summary=display(summary[:8192]))


def _main(git):
    raw = git._run("worktree", "list", "--porcelain", "-z")[1].split(b"\0", 1)[0]
    if not raw.startswith(b"worktree "):
        raise forbidden()
    root = Path(os.fsdecode(raw.removeprefix(b"worktree ")))
    main = git if root == git.root else Git(root, parent=git)
    if main.common != git.common or main.git_dir != git.common:
        raise forbidden()
    return main


def main_worktree(workspace):
    """NodeApp uses this only to lock the second workspace before a merge write."""
    return _main(_open(workspace, timeout=4)).root


def _merge_head(git):
    return _optional_regular(git.git_dir / "MERGE_HEAD") is not None


def _merge_origin(main, source, branch, *, tip=None):
    path = main.git_dir / "MERGE_HEAD"
    with _open_plain(path, _regular(path)) as stream:
        raw, st = stream.read(256), os.fstat(stream.fileno())
    # Only a single-parent merge can be owned by this task. Bind the receipt
    # to this particular MERGE_HEAD file, not just an OID a later merge may reuse.
    oid = _oid(raw)
    if tip is not None and oid != tip:
        raise forbidden()
    return (f"{checkpoint._source(source)} {branch} {oid} "
            f"{st.st_dev} {st.st_ino} {st.st_ctime_ns} {st.st_mtime_ns}\n").encode("ascii")


def _save_merge_origin(main, source, branch, tip):
    data = _merge_origin(main, source, branch, tip=tip)
    path = main.git_dir / _MERGE_ORIGIN
    _optional_regular(path)
    temp = None
    try:
        with NamedTemporaryFile(dir=main.git_dir, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _clear_merge_origin(git):
    try:
        (git.git_dir / _MERGE_ORIGIN).unlink(missing_ok=True)
    except OSError:
        pass  # A stale receipt cannot match a newly created MERGE_HEAD.


def _managed_branch(git):
    if git.git_dir.parent != git.common / "worktrees":
        raise forbidden()
    branch = _branch(git)
    if not branch.startswith("hyperade/"):
        raise forbidden()
    task_id(branch.removeprefix("hyperade/"))
    return branch


def merge_worktree(workspace, target_branch=None):
    if target_branch is not None:
        _branch_ref(target_branch)
    git = _open(workspace)
    main = _main(git)
    try:
        branch = _managed_branch(git)
    except GitOpError:
        raise forbidden() from None
    if main is git:
        raise forbidden()
    target = _branch(main)
    if target_branch is not None and target != target_branch:
        raise GitOpError(409, "target_branch_mismatch", "The target branch is not checked out in the main worktree")
    _optional_regular(main.git_dir / "index")
    if _merge_head(main) or _dirty(main)[0]:
        raise GitOpError(409, "dirty_worktree", "The main worktree is not clean")
    source_tip, target_tip = _head(git), _head(main)
    if not source_tip or not target_tip:
        raise invalid("Both merge branches must have a commit")
    source_tree, target_tree = checkpoint._tree(git, source_tip), checkpoint._tree(main, target_tip)
    for name in source_tree.keys() | target_tree.keys():
        if source_tree.get(name) == target_tree.get(name):
            continue
        for tree in (source_tree, target_tree):
            if name in tree and tree[name][0] not in _REGULAR:
                raise forbidden()
        checkpoint._path(main, name)
    checkpoint._metadata(main)
    # No repo-configured strategy arguments, external merge drivers, signing,
    # autostash or overwrite of ignored local files.
    _, drivers = main._execute(("config", "--name-only", "--get-regexp", r"^merge\..*\.driver$"), codes=(0, 1))
    if drivers:
        raise forbidden()
    opts = ("-c", f"branch.{target}.mergeOptions=", "-c", "rerere.enabled=false")
    try:
        main._execute((*opts, "merge", "--no-ff", "--no-edit", "--no-gpg-sign", "--no-autostash",
                       "--no-overwrite-ignore", "-s", "ort", "--", _branch_ref(branch)), env=_identity_env(main))
    except GitOpError as exc:
        if exc.code != "git_failed" or not _merge_head(main):
            raise
        try:
            _save_merge_origin(main, git, branch, source_tip)
        except (OSError, GitOpError):
            # Preserve the conflicted merge. Without a receipt only the main
            # workspace itself can abort it.
            pass
        conflicts = []
        for name in _unmerged(main):
            try:
                checkpoint._parts(name)
            except GitOpError:
                continue
            if len(name) <= 4096:
                conflicts.append(display(name))
            if len(conflicts) >= _MAX_CONFLICTS:
                break
        raise GitOpError(409, "merge_conflict", "Resolve the conflicts or abort the merge", conflicts=conflicts) from None
    return dict(merged=True, branch=branch, target_branch=target, commit=_head(main))


def _unmerged(git):
    rows = git._run("ls-files", "--unmerged", "-z", "--")[1]
    return dict.fromkeys(row.partition(b"\t")[2] for row in checkpoint._fields(rows))


def abort_merge(workspace):
    git = _open(workspace)
    if not _merge_head(git):
        main = _main(git)
        if git is main or not _merge_head(main):
            raise GitOpError(409, "no_merge_in_progress", "No merge is in progress")
        try:
            branch = _managed_branch(git)
            expected = _merge_origin(main, git, branch)
            path = main.git_dir / _MERGE_ORIGIN
            with _open_plain(path, _regular(path)) as stream:
                owned = stream.read(len(expected) + 1) == expected
        except (OSError, GitOpError):
            owned = False
        if not owned:
            raise GitOpError(409, "merge_owner_mismatch", "Abort from the owning task or the main worktree")
        git = main
    _optional_regular(git.git_dir / "index")
    for name in {*_staged(git), *_unmerged(git)}:
        checkpoint._path(git, name)
    git._execute(("merge", "--abort"))
    _clear_merge_origin(git)
    return {"aborted": True}


def _push_error(stderr):
    if _PUSH_AUTH_ERROR.search(stderr):
        return GitOpError(401, "git_auth_required",
                          "HTTPS authentication or permission denied; this Git backend cannot prompt or run credential helpers")
    return None


def push_branch(workspace, *, remote="origin", set_upstream=True):
    if not isinstance(remote, str) or not _REMOTE.fullmatch(remote) or type(set_upstream) is not bool:
        raise invalid("Invalid remote or upstream option")
    git = _open(workspace, timeout=30)
    branch = _branch(git)
    if not _head(git):
        raise GitOpError(409, "git_failed", "The branch does not have a commit")
    if remote.encode("ascii") not in git._execute(("remote",))[1].splitlines():
        raise invalid("Unknown Git remote")
    options = ("-c", f"remote.{remote}.mirror=false", "-c", "push.followTags=false",
               "-c", "push.gpgSign=false", "-c", "push.recurseSubmodules=no", "-c", "push.negotiate=false",
               "-c", "core.sshCommand=ssh", "-c", "credential.helper=")
    ref = _branch_ref(branch)
    git._execute((*options, "push", "--no-follow-tags", "--no-signed", "--recurse-submodules=no",
                  "--receive-pack=git-receive-pack", *(("-u",) if set_upstream else ()),
                  "--", remote, f"{ref}:{ref}"),
                 env=dict(git.env, GIT_ALLOW_PROTOCOL="file:https:ssh"), classify_error=_push_error)
    return dict(remote=remote, branch=branch, pushed=True)


def _gh_command(workspace, *, timeout):
    exe = shutil.which("gh")
    if not exe:
        return None
    git = _open(workspace, timeout=timeout)
    exe = Path(exe).resolve(strict=True)
    if exe.is_relative_to(git.root) or exe.suffix.lower() in {".cmd", ".bat"}:
        raise forbidden()
    env = {k: v for k, v in _git_env().items() if not k.upper().startswith(("GH_", "GITHUB_"))}
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
               GH_TELEMETRY="false", DO_NOT_TRACK="1", GIT_ALLOW_PROTOCOL="")

    def execute(args, **kwargs):
        return run_cli([str(exe), *args], git.root, env, git.remaining, **kwargs)

    return git, execute


def _repo_host(git):
    _, raw = git._execute(("remote",))
    remotes = [name for row in raw.splitlines() if _REMOTE.fullmatch(name := os.fsdecode(row))]
    # Use an explicitly selected gh base remote first, then the usual names.
    preferred = [name for name in remotes if git._execute(
        ("config", "--get", f"remote.{name}.gh-resolved"), codes=(0, 1))[1].strip() == b"base"]
    for name in dict.fromkeys([*preferred, "upstream", "github", "origin", *remotes]):
        if name not in remotes:
            continue
        _, url = git._execute(("remote", "get-url", "--", name), codes=(0, 2))
        value = os.fsdecode(url.rstrip(b"\n"))
        host = None
        if "://" in value:
            try:
                parsed = urlsplit(value)
                if parsed.scheme in ("https", "http", "ssh", "git"):
                    host = parsed.hostname
            except ValueError:
                continue
        elif not re.match(r"^[A-Za-z]:", value) and (scp := re.fullmatch(r"(?:[^@/:\\]+@)?([^/:\\]+):/?[^/\\][^\\]*", value)):
            host = scp[1]
        if host and len(host) <= 253 and _HOST.fullmatch(host):
            return "github.com" if host.lower() == "ssh.github.com" else host.lower()
    return "github.com"


def pr_status(workspace):
    cli = _gh_command(workspace, timeout=5)
    if cli is None:
        return dict(available=False, authenticated=False, reason="gh_unavailable")
    git, execute = cli
    try:
        host = _repo_host(git)
        # Never retry without --no-refresh, even with an older gh that rejects
        # the flag. Only inspect the exit code; do not expose CLI diagnostics.
        code, _ = execute(("auth", "status", "--hostname", host, "--active", "--no-refresh"), codes=(0, 1))
    except GitOpError:
        return dict(available=True, authenticated=False, reason="gh_status_failed")
    return dict(available=True, authenticated=code == 0, **({"reason": "gh_not_authenticated"} if code else {}))


def create_pr(workspace, *, title, body, base=None, draft=True):
    _text(title, 1024, nonempty=True)
    data = _text(body, 64 << 10)
    if len(title) > 256 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in title) or type(draft) is not bool:
        raise invalid("Invalid PR title or draft option")
    if base is not None:
        _branch_ref(base)
    cli = _gh_command(workspace, timeout=30)
    if cli is None:
        raise GitOpError(503, "gh_unavailable", "GitHub CLI is not available")
    git, execute = cli
    # Supplying --head avoids gh's implicit push/fork flow. Push explicitly first.
    args = ["pr", "create", "--title", title, "--body-file", "-", "--head", _branch(git)]
    if draft:
        args.append("--draft")
    if base is not None:
        args += ["--base", base]
    _, raw = _stdin_command(execute, args, data)
    if not (match := _PR_URL.fullmatch(raw.strip())):
        raise GitOpError(502, "invalid_pr_response", "Could not verify a pull request receipt; check GitHub before retrying")
    return {"url": raw.strip().decode("ascii"), "number": int(match[1])}
