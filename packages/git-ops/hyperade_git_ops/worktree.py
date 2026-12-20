"""Task branches and their private, node-owned worktree directories."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
import tempfile

from .runner import AGENT_DIRS, PROTECTED_PATH, Git, GitOpError

_TASK = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_PREFIX = "hyperade/"
_COPY_LIMIT = 16 << 20
_ROLLBACK_STATUS = ("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                    "--ignored=traditional", "--ignore-submodules=none", "--")
_PRIVATE = {".git", ".ssh", ".gitconfig", "secrets.json", ".hyperade-private",
            "automations-secrets.json", "stt.json", "bridge.json", "tracker.json", "channels.json", *AGENT_DIRS}
_IDENTITY = ("auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
             *(name + ".json" for name in AGENT_DIRS))


def _task(task_id):
    if (not isinstance(task_id, str) or not _TASK.fullmatch(task_id)
            or os.name == "nt" and re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", task_id)):
        raise GitOpError(400, "invalid_task_id", "Expected a lowercase task ID")
    return task_id


def _plain(path):
    """Check before resolving or creating anything, including missing leaf paths."""
    if ".." in path.parts or path.drive.startswith("\\\\") or PROTECTED_PATH.search(str(path)):
        raise GitOpError(403, "unsafe_path", "Expected a plain local path")
    for item in (*reversed(path.parents), path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise GitOpError(403, "unsafe_path", "Links and junctions are not allowed")
        if item != path and not stat.S_ISDIR(info.st_mode):
            raise GitOpError(403, "unsafe_path", "Expected a directory parent")
    return path


def _worktree_fields(git):
    listing = git.run("worktree", "list", "--porcelain", "-z")
    for block in listing.rstrip(b"\0").split(b"\0\0"):
        if block:
            yield dict(line.partition(" ")[::2] for line in block.decode("utf-8").split("\0"))


def _repository(workspace, data_dir):
    root = Path(workspace).absolute()
    if not _plain(root / ".git").exists():
        raise GitOpError(400, "not_git_repository", "Expected a Git workspace root")
    git = Git(root)
    rows = []
    for fields in _worktree_fields(git):
        path = Path(fields["worktree"])
        branch = fields.get("branch", "").removeprefix("refs/heads/") or None
        head = fields.get("HEAD", "")
        rows.append(dict(path=str(path), branch=branch, head=head if head.strip("0") else None))
    if not any(Path(row["path"]) == root for row in rows):
        raise GitOpError(403, "unsafe_path", "Workspace is not a registered Git worktree")
    directory = _plain(Path(data_dir).absolute() / "worktrees" / _repo_hash(rows[0]["path"]))
    return git, rows, directory


def _repo_hash(primary_path):
    return sha256(os.fsencode(os.path.normcase(primary_path))).hexdigest()[:24]


def _baseline(path):
    return path.with_name(f".{path.name}.json")


def _managed(row, directory):
    path = Path(row["path"])
    return path.parent == directory and bool(_TASK.fullmatch(path.name)) and row["branch"] == _PREFIX + path.name


def _is_managed(row, primary_path, data_dir=None):
    repo_hash = _repo_hash(primary_path)
    if data_dir is not None:
        return _managed(row, _plain(Path(data_dir).absolute() / "worktrees" / repo_hash))
    directory = Path(row["path"]).parent
    return directory.name == repo_hash and directory.parent.name == "worktrees" and _managed(row, directory)


def _protected(name):
    return any(part.rstrip(" .") in _PRIVATE or part.startswith(_IDENTITY) or ".sqlite" in part
               for part in name.replace("\\", "/").casefold().split("/"))


def _allowed(name, allow_env):
    if _protected(name):
        return False
    for part in name.casefold().split("/"):
        if (not part or part.endswith((" ", ".")) or re.search(r'[\x00-\x1f\ud800-\udfff\\:*?"<>|~]', part)
                or part.startswith(".env") and not allow_env):
            return False
    return True


def _read_file(path, limit):
    info = _plain(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise OSError("Not a plain file within the include budget")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise OSError("File changed during open")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise OSError("Include budget exceeded")
    return data


def _includes(root):
    try:
        text = _read_file(root / ".worktreeinclude", 64 << 10).decode("utf-8-sig")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, GitOpError):
        raise GitOpError(400, "invalid_worktreeinclude", "Invalid worktree include file") from None
    return list(dict.fromkeys(line for line in map(str.strip, text.splitlines()) if line and not line.startswith("#")))


def _copy_files(root, dest, names, allow_env, hashes):
    remaining = _COPY_LIMIT
    for name in names:
        if not _allowed(name, allow_env):
            continue
        try:
            target = _plain(dest / name)
            if target.exists():
                continue
            data = _read_file(root / name, remaining)
        except FileNotFoundError:
            hashes[name] = None  # An ignored file created later is a local change.
            continue
        except (GitOpError, OSError):
            continue
        hashes[name] = None  # A partial write is not a verified copy.
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:  # Never replace checked-out files.
            stream.write(data)
        remaining -= len(data)
        hashes[name] = sha256(data).hexdigest()


def _save_baseline(path, hashes):
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(hashes, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
    finally:
        Path(staged).unlink(missing_ok=True)


def _destination(directory, task_id):
    return _plain(directory / _task(token_hex(8) if task_id is None else task_id))


def worktree_path(workspace, data_dir, task_id=None):
    """Plan a registration without creating a branch or directory."""
    _, _, directory = _repository(workspace, data_dir)
    return _destination(directory, task_id)


def _force_remove(git, dest):
    git._write(("worktree", "remove", "--force", str(_plain(dest))), dest)


def _include_matches(path, expected):
    try:
        if expected is None:
            _plain(path).lstat()
            return False
        return sha256(_read_file(path, _COPY_LIMIT)).hexdigest() == expected
    except FileNotFoundError:
        return expected is None


def _rollback_paths(target, checked_out, hashes):
    paths = _dirty(target, False) if checked_out else set()
    raw = target.run(*_ROLLBACK_STATUS)
    entries = [(item[:2], item[3:]) for item in raw.split(b"\0") if item]
    if not checked_out:
        unexpected = {name for status, name in entries if status != b"D "}
        if unexpected or not entries:
            return unexpected
        # Staged deletions are expected only while the --no-checkout index is empty.
        return {name for _, name in entries} if target.run("ls-files", "-z", "--") else set()

    untracked = {name for status, name in entries if status in (b"??", b"!!")}
    paths.update(untracked)
    for name, expected in hashes.items():
        key = name.encode()
        if not _include_matches(target.root / name, expected):
            paths.add(key)
        elif expected is not None and key in untracked:
            paths.discard(key)
    # A staged change must survive even if the same path also appeared as untracked.
    paths.update(name for status, name in entries if status not in (b"??", b"!!"))
    return paths


def _remove_clean_checkout(cleanup, target, dest, hashes):
    """Unlink only an unchanged copy that is still untracked or ignored."""
    for name, expected in hashes.items():
        if expected is None:
            continue
        path = dest / name
        key = name.encode()
        status = target.run(*_ROLLBACK_STATUS, "./" + name if name.startswith("-") else name)
        if status not in (b"?? " + key + b"\0", b"!! " + key + b"\0") or not _include_matches(path, expected):
            return {key}
        path.unlink()
    late = _rollback_paths(target, True, {})
    if late:
        return late
    cleanup.run("worktree", "remove", str(dest))
    return set()


def create_worktree(workspace, data_dir, task_id=None, *, base_ref="HEAD", allow_env_include=False, expected_path=None):
    """Roll back only a verified clean initialization; never force a completed checkout."""
    from .checkpoint import _clear_checkpoints

    if (not isinstance(base_ref, str) or not re.fullmatch(r"\w[\w./~^+-]{0,255}", base_ref)
            or ".." in base_ref or type(allow_env_include) is not bool):
        raise GitOpError(400, "invalid_request", "Invalid worktree options")
    git, rows, directory = _repository(workspace, data_dir)
    dest = _destination(directory, task_id)
    if expected_path is not None and dest != expected_path:
        raise GitOpError(403, "unsafe_path", "Worktree destination changed")
    task_id = dest.name
    baseline = _plain(_baseline(dest))
    branch = _PREFIX + task_id
    if dest.exists() or baseline.exists() or any(r["branch"] == branch for r in rows):
        raise GitOpError(409, "worktree_exists", "Worktree already exists")
    head = git.run("rev-parse", "--verify", "--quiet", "--end-of-options",
                   base_ref + "^{commit}", codes=(0, 1)).decode("ascii").strip()
    if not head:
        raise GitOpError(400, "invalid_base_ref", "Base commit not found")
    # Retry any interrupted cleanup before reusing this task's namespace.
    _clear_checkpoints(git, dest)
    names = _includes(git.root)
    checked_out = False
    hashes = {}
    git.run("worktree", "add", "--no-checkout", "-b", branch, str(dest), head)
    try:
        # includeIf can enable new filters only on the task branch.
        git.at(dest).run("read-tree", "-m", "-u", "HEAD")
        checked_out = True
        _copy_files(git.root, dest, names, allow_env_include, hashes)
        _save_baseline(baseline, hashes)
    except Exception as exc:
        # Fresh deadline for rollback. Never drop a ref that has advanced since add.
        try:
            target = Git(git.root).at(dest)
            cleanup = target.at(git.root)  # Keep task-branch filters disabled during removal too.
            paths = _rollback_paths(target, checked_out, hashes)
        except (GitOpError, OSError):
            raise GitOpError(500, "git_failed", "Could not verify worktree cleanliness during rollback") from exc
        if not paths:
            try:
                if checked_out:
                    paths = _remove_clean_checkout(cleanup, target, dest, hashes)
                else:
                    _force_remove(cleanup, dest)
            except (GitOpError, OSError) as error:
                raise GitOpError(500, "git_failed", "Could not remove worktree during rollback") from error
        if paths:
            raise GitOpError(409, "dirty_worktree",
                             "Worktree initialization failed; rollback refused because worktree has local changes",
                             dirty_paths=[p.decode("utf-8", "replace") for p in sorted(paths)[:50]]) from exc
        cleanup._write(("update-ref", "--no-deref", "-d", "refs/heads/" + branch, head))
        if isinstance(exc, OSError):
            raise GitOpError(500, "git_failed", "Could not initialize worktree") from exc
        raise
    return dict(task_id=task_id, branch=branch, path=str(dest), head=head,
                copied_files=[name for name in names if hashes.get(name) is not None],
                skipped_files=[name for name in names if hashes.get(name) is None])


def _baseline_hashes(path):
    try:
        saved = _read_file(_baseline(path), 2 << 20)
        hashes = json.loads(saved)
    except (OSError, ValueError, RecursionError):
        raise GitOpError(403, "unmanaged_worktree", "Missing or invalid worktree baseline") from None
    if not isinstance(hashes, dict):
        raise GitOpError(403, "unmanaged_worktree", "Invalid worktree baseline")
    for name, expected in hashes.items():
        if (not _allowed(name, True) or expected is not None
                and (not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected))):
            raise GitOpError(403, "unmanaged_worktree", "Invalid worktree baseline")
    return hashes


def _changed_includes(path):
    for name, expected in _baseline_hashes(path).items():
        try:
            if _include_matches(path / name, expected):
                continue
        except (GitOpError, OSError):
            pass
        yield name


def _dirty(git, managed):
    raw = git.run("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                  "--ignore-submodules=none", "--")
    paths = {item[3:] for item in raw.split(b"\0") if item}
    # Check the index explicitly, including gitlinks hidden by submodule ignore rules.
    staged = git.run("diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                     "--no-textconv", "--ignore-submodules=none", "--")
    paths.update(filter(None, staged.split(b"\0")))
    if managed:
        paths.update(name.encode() for name in _changed_includes(git.root))
    return paths


def list_worktrees(workspace, data_dir):
    _, rows, directory = _repository(workspace, data_dir)
    main = rows[0]["head"]
    for index, row in enumerate(rows):
        path = Path(row["path"])
        row.update(is_hyperade=False, task_id=None, dirty=None, dirty_count=None, ahead=None, behind=None)
        try:
            if not _plain(path / ".git").exists():
                continue
            managed = index != 0 and _managed(row, directory)
            current = Git(path)
            paths = _dirty(current, managed)
            if main and row["head"] == main:
                row.update(ahead=0, behind=0)
            elif main and row["head"]:
                counts = current.run("rev-list", "--left-right", "--count", row["head"] + "..." + main)
                row["ahead"], row["behind"] = map(int, counts.split())
        except (GitOpError, OSError, ValueError):
            # A single prunable or unreadable checkout is unknown, never clean.
            continue
        row.update(is_hyperade=managed, task_id=path.name if managed else None,
                   dirty=bool(paths), dirty_count=len(paths))
    return rows


def _verify_identity(primary, target, dest, branch):
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    identity = target.run(*common, "--show-toplevel", "--symbolic-full-name", "HEAD").decode().splitlines()
    expected_common = primary.run(*common).decode().strip()
    if len(identity) != 3 or not expected_common or not identity[0] or not identity[1]:
        return False
    norm = lambda p: os.path.normcase(os.path.abspath(p))
    return (norm(identity[0]) == norm(expected_common)
            and norm(identity[1]) == norm(dest)
            and identity[2] == "refs/heads/" + branch)


def _missing(path):
    try:
        _plain(path).lstat()
    except FileNotFoundError:
        return True
    return False


def delete_worktree(workspace, data_dir, task_id, *, force=False, delete_branch=False):
    """Refuse dirty trees by default. Only the authenticated local desktop owner
    on the primary loopback Hub may explicitly opt in to the boolean force=True.
    Never bypass checks on an existing checkout, even if its .git is missing.
    """
    from .checkpoint import _clear_checkpoints

    task_id = _task(task_id)
    if type(force) is not bool or type(delete_branch) is not bool:
        raise GitOpError(400, "invalid_request", "Expected boolean delete options")
    git, rows, directory = _repository(workspace, data_dir)
    dest = directory / task_id
    branch = _PREFIX + task_id
    registered = any(r["branch"] == branch and _managed(r, directory) for r in rows[1:])
    missing = _missing(dest)
    if missing:
        if registered:
            # Only unregister this prunable entry. Never force or prune siblings.
            git = git.at(_plain(Path(rows[0]["path"])))
            git.run("worktree", "remove", str(dest))
        else:
            # A prior remove may have succeeded before baseline unlink failed.
            # A baseline alone never authorizes deletion of a branch.
            if any(Path(r["path"]) == dest or r["branch"] == branch for r in rows):
                raise GitOpError(403, "unmanaged_worktree", "Worktree identity changed")
            _baseline_hashes(dest)
    else:
        if not registered or not _plain(dest / ".git").is_file():
            raise GitOpError(403, "unmanaged_worktree", "Only managed linked worktrees can be removed")
        # The Git listing can outlive a moved checkout or a replaced .git pointer.
        target = git.at(dest)
        git = target.at(_plain(Path(rows[0]["path"])))
        if not _verify_identity(git, target, dest, branch):
            raise GitOpError(403, "unmanaged_worktree", "Worktree identity changed")
        paths = _dirty(target, True)
        if paths and not force:
            raise GitOpError(409, "dirty_worktree", "Worktree has local changes",
                             dirty_paths=[name.decode("utf-8", "replace") for name in sorted(paths)[:50]])
        if force:
            _force_remove(git, dest)
        else:
            git.run("worktree", "remove", str(dest))
    if not _missing(dest):
        raise GitOpError(409, "worktree_exists", "Worktree directory still exists")
    removed = registered and delete_branch and bool(git.run("branch", "-d", "--", branch, codes=(0, 1)))
    result = dict(ok=True, task_id=task_id, path=str(dest), branch=branch, branch_deleted=removed)
    try:
        baseline = _plain(_baseline(dest))
        if missing and registered and baseline.exists():
            _baseline_hashes(dest)
        baseline.unlink(missing_ok=True)
    except (GitOpError, OSError):
        result["baseline_cleanup_pending"] = True
    try:
        _clear_checkpoints(git, dest)
    except (GitOpError, OSError):
        # The checkout is already gone. The node must unregister it regardless.
        result["checkpoint_cleanup_pending"] = True
    return result
