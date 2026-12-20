"""Task branches and their private, node-owned worktree directories."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
import subprocess
import tempfile
from threading import Lock

from hyperade_git_diff import is_sensitive_path

from .runner import AGENT_DIRS, PROTECTED_PATH, Git, GitOpError

_TASK = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_PREFIX = "hyperade/"
_COPY_LIMIT = 16 << 20
_SLOTS = range(1, 65)
_SLOT_LOCK = Lock()
_INITIALIZING = set()
_STATUS = ("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=none")
_ROLLBACK_STATUS = (*_STATUS, "--ignored=traditional", "--")
_PRIVATE = {".git", ".ssh", ".gitconfig", "secrets.json", ".hyperade-private",
            "automations-secrets.json", "stt.json", "bridge.json", "tracker.json", "channels.json", *AGENT_DIRS}
_IDENTITY = ("auth.json", ".credentials.json", "credentials.json", "oauth_creds.json",
             *(name + ".json" for name in AGENT_DIRS))


def _task(task_id):
    if (not isinstance(task_id, str) or not _TASK.fullmatch(task_id)
            or os.name == "nt" and re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", task_id)):
        raise GitOpError(400, "invalid_task_id", "Expected a lowercase task ID")
    return task_id


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _plain(path):
    """Check before resolving or creating anything, including missing leaf paths."""
    if ".." in path.parts or path.drive.startswith("\\\\") or PROTECTED_PATH.search(str(path)):
        raise GitOpError(403, "unsafe_path", "Expected a plain local path")
    for item in (*reversed(path.parents), path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            break
        if _is_link(info):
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
        rows.append(dict(path=str(path), branch=branch, head=head if head.strip("0") else None,
                         locked="locked" in fields))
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
        return [], []
    except (OSError, UnicodeError, GitOpError):
        raise GitOpError(400, "invalid_worktreeinclude", "Invalid worktree include file") from None
    files, links = {}, {}
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.lstrip()
        if line.startswith("@link "):
            links[line[6:]] = None  # Do not normalize a trailing space into a different link.
        elif line and not line.startswith("#"):
            files[line.rstrip()] = None
    return list(files), list(links)


def _link_allowed(name):
    return (isinstance(name, str) and name.isprintable() and _allowed(name, False)
            and all(part == part.strip() and (part.casefold() == "node_modules" or not is_sensitive_path(part))
                    for part in name.split("/")))


def _link_source(primary, name):
    src = _plain(primary / name).resolve(strict=True)
    if not src.is_dir() or primary.resolve(strict=True) not in src.parents:
        raise GitOpError(403, "unsafe_path", "Expected a directory inside the primary checkout")
    return src


def _link_directory(primary, dest, name, expected=None):
    if not _link_allowed(name):
        return False
    try:
        src = _link_source(primary, name)
        dst = _plain(dest / name)
        if dst.exists() or dest.is_relative_to(src) or expected is not None and src != expected:
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            # cmd parses metacharacters even with shell=False.
            if re.search(r'[&|<>^%!"()\r\n]', str(dst) + str(src)):
                return False
            cmd_exe = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
            subprocess.run([cmd_exe, "/d", "/c", "mklink", "/J", str(dst), str(src)],
                           check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            os.symlink(src, dst, target_is_directory=True)
    except (OSError, GitOpError, subprocess.CalledProcessError):
        return False
    return True


def _link_entry(dest, name, primary):
    """Return the detachable entry and, only for a verified link, its restorable source."""
    if not _link_allowed(name):
        raise GitOpError(403, "unsafe_path", "Invalid worktree link")
    target = dest / name
    _plain(target.parent)
    if not _is_link(target.lstat()):
        raise GitOpError(409, "dirty_worktree", "Worktree link replaced", dirty_paths=[name])
    if primary is not None:
        try:
            src = _link_source(primary, name)
            if target.resolve(strict=True) == src:
                return target, src
        except (OSError, RuntimeError):
            pass  # A broken or redirected link can be detached, never recreated.
    return target, None


def _link_matches(dest, primary, name):
    try:
        _, src = _link_entry(dest, name, primary)
        return src is not None
    except (OSError, GitOpError):
        return False


def _restore_links(dest, primary, detached, error):
    if not detached or _missing(dest):
        return
    failed = [name for name, src in detached if not _link_directory(primary, dest, name, expected=src)]
    if failed:
        raise error from GitOpError(409, "worktree_link_restore_failed", "Could not restore links", dirty_paths=failed)


def _unlink_registered_links(dest, linked_dirs, primary=None):
    """Never let Git recursively remove a junction, even during forced cleanup."""
    targets = []
    for name in linked_dirs:
        try:
            target, src = _link_entry(dest, name, primary)
        except FileNotFoundError:
            continue
        targets.append((name, target, src))

    # Validate every entry before detaching the first one.
    detached = []
    unlink = os.rmdir if os.name == "nt" else os.unlink
    try:
        for name, target, src in targets:
            unlink(target)
            if src is not None:
                detached.append((name, src))
            if not _missing(target):
                raise GitOpError(409, "dirty_worktree", "Worktree link still present", dirty_paths=[name])
    except BaseException as error:
        _restore_links(dest, primary, detached, error)
        raise
    return detached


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


def _read_metadata(path):
    saved = json.loads(_read_file(path, 2 << 20))
    invalid = GitOpError(403, "unmanaged_worktree", "Invalid worktree baseline")
    if not isinstance(saved, dict):
        raise invalid
    if (saved.keys() == {"version", "files", "linked_dirs", "slot_id"}
            and type(saved["version"]) is int and saved["version"] == 2 and isinstance(saved["files"], dict)):
        slot, links = saved["slot_id"], saved["linked_dirs"]
        if (type(slot) is not int or slot not in _SLOTS
                or not isinstance(links, list) or not all(map(_link_allowed, links))):
            raise invalid
    else:
        # In a flat v1 map every key is a filename, including "version" and "slot_id".
        saved = dict(version=1, files=saved, linked_dirs=[], slot_id=None)
    for name, expected in saved["files"].items():
        if (not _allowed(name, True) or expected is not None
                and (not isinstance(expected, str) or not re.fullmatch("[0-9a-fA-F]{64}", expected))):
            raise invalid
    return saved


def _load_baseline(path):
    try:
        return _read_metadata(_baseline(path))
    except (OSError, ValueError, RecursionError):
        raise GitOpError(403, "unmanaged_worktree", "Missing or invalid worktree baseline") from None


def _used_slots(root):
    for directory in root.iterdir():
        if not _plain(directory).is_dir():
            continue
        live, verified = set(), set()
        for path in directory.iterdir():
            if _TASK.fullmatch(path.name) and path not in _INITIALIZING and path.is_dir():
                if _plain(path / ".git").exists():
                    live.add(_baseline(path))
                continue
            if not path.match(".*.json") or not _TASK.fullmatch(path.name[1:-5]):
                continue
            try:
                slot = _read_metadata(path)["slot_id"]
            except FileNotFoundError:
                continue
            verified.add(path)
            if slot is not None:
                yield slot
        if live - verified:
            raise GitOpError(409, "worktree_slot_unavailable", "Cannot verify existing worktree slot assignments")


def _allocate_slot(root, requested):
    try:
        used = set(_used_slots(root))
    except (GitOpError, OSError, ValueError, RecursionError):
        raise GitOpError(409, "worktree_slot_unavailable", "Cannot verify existing worktree slot assignments") from None
    if requested is not None:
        if requested in used:
            raise GitOpError(409, "worktree_slot_in_use", "Worktree slot is in use")
        return requested
    for slot in _SLOTS:
        if slot not in used:
            return slot
    raise GitOpError(409, "worktree_slots_exhausted", "No free worktree slots")


def _port_base(slot):
    return 19000 + slot * 10 if slot is not None else None


def worktree_runtime_env(workspace_path, data_dir) -> tuple[tuple[str, str], ...]:
    path = Path(workspace_path).absolute()
    if path.parent.parent != Path(data_dir).absolute() / "worktrees" or not _TASK.fullmatch(path.name):
        return ()
    try:
        if not _plain(path / ".git").is_file():
            return ()
        slot = _load_baseline(path)["slot_id"]
        if slot is None:
            return ()
        _, rows, directory = _repository(path, data_dir)
        if not any(Path(row["path"]) == path and _managed(row, directory) for row in rows[1:]):
            return ()
    except (GitOpError, OSError, ValueError):
        return ()
    return (("HYPERADE_WORKTREE_ID", path.name), ("HYPERADE_WORKTREE_SLOT", str(slot)),
            ("HYPERADE_PORT_BASE", str(_port_base(slot))))


def _save_baseline(path, metadata):
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(metadata, stream, ensure_ascii=False)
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
        return sha256(_read_file(path, _COPY_LIMIT)).hexdigest() == expected.lower()
    except FileNotFoundError:
        return expected is None


def _rollback_paths(target, checked_out, metadata, primary=None):
    if checked_out:
        return _dirty(target, primary, metadata, rollback=True)
    raw = target.run(*_ROLLBACK_STATUS)
    entries = [(item[:2], item[3:]) for item in raw.split(b"\0") if item]
    unexpected = {name for status, name in entries if status != b"D "}
    if unexpected or not entries:
        return unexpected
    # Staged deletions are expected only while the --no-checkout index is empty.
    return {name for _, name in entries} if target.run("ls-files", "-z", "--") else set()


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


def _commit(git, ref, kind):
    if not isinstance(ref, str) or not re.fullmatch(r"\w[\w./~^+-]{0,255}", ref) or ".." in ref:
        raise GitOpError(400, "invalid_request", "Invalid worktree ref")
    head = git.run("rev-parse", "--verify", "--quiet", "--end-of-options",
                   ref + "^{commit}", codes=(0, 1)).decode("ascii").strip()
    if not head:
        raise GitOpError(400, f"invalid_{kind}_ref", "Commit not found")
    return head


def create_worktree(workspace, data_dir, task_id=None, *, base_ref="HEAD", allow_env_include=False,
                    expected_path=None, slot_id=None):
    """Roll back only a verified clean initialization; never force a completed checkout."""
    from .checkpoint import _clear_checkpoints

    if (type(allow_env_include) is not bool
            or slot_id is not None and (type(slot_id) is not int or slot_id not in _SLOTS)):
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
    head = _commit(git, base_ref, "base")
    # Retry any interrupted cleanup before reusing this task's namespace.
    _clear_checkpoints(git, dest)
    primary = Path(rows[0]["path"])
    names, links = _includes(git.root)
    checked_out = False
    hashes, linked, skipped = {}, [], []
    metadata = dict(version=2, files=hashes, linked_dirs=linked)
    # Only checkouts currently being initialized here may lack a published baseline.
    with _SLOT_LOCK:
        git.run("worktree", "add", "--no-checkout", "-b", branch, str(dest), head)
        _INITIALIZING.add(dest)
    try:
        # includeIf can enable new filters only on the task branch.
        git.at(dest).run("read-tree", "-m", "-u", "HEAD")
        checked_out = True
        for name in links:
            if _link_directory(primary, dest, name):
                linked.append(name)
            else:
                skipped.append(name)
        # _plain rejects a linked destination or parent before recording any file baseline.
        _copy_files(git.root, dest, names, allow_env_include, hashes)
        # Allocate and publish together, without serializing independent Git checkouts.
        with _SLOT_LOCK:
            slot_id = metadata["slot_id"] = _allocate_slot(directory.parent, slot_id)
            _save_baseline(baseline, metadata)
    except Exception as exc:
        # Fresh deadline for rollback. Never drop a ref that has advanced since add.
        try:
            target = Git(git.root).at(dest)
            cleanup = target.at(git.root)  # Keep task-branch filters disabled during removal too.
            paths = _rollback_paths(target, checked_out, metadata, primary)
            if not paths:
                _unlink_registered_links(dest, linked)
                if checked_out:
                    paths = _remove_clean_checkout(cleanup, target, dest, hashes)
                else:
                    _force_remove(cleanup, dest)
        except (GitOpError, OSError) as error:
            raise GitOpError(500, "git_failed", "Could not verify or remove worktree during rollback") from error
        if paths:
            raise GitOpError(409, "dirty_worktree",
                             "Worktree initialization failed; rollback refused because worktree has local changes",
                             dirty_paths=[p.decode("utf-8", "replace") for p in sorted(paths)[:50]]) from exc
        cleanup._write(("update-ref", "--no-deref", "-d", "refs/heads/" + branch, head))
        if isinstance(exc, OSError):
            raise GitOpError(500, "git_failed", "Could not initialize worktree") from exc
        raise
    finally:
        with _SLOT_LOCK:
            _INITIALIZING.remove(dest)
    return dict(task_id=task_id, branch=branch, path=str(dest), head=head,
                slot_id=slot_id, port_base=_port_base(slot_id), linked_dirs=linked, skipped_links=skipped,
                copied_files=[name for name in names if hashes.get(name) is not None],
                skipped_files=[name for name in names if hashes.get(name) is None])


def _changed_includes(path, files=None):
    if files is None:
        files = _load_baseline(path)["files"]
    for name, expected in files.items():
        try:
            if _include_matches(path / name, expected):
                continue
        except (GitOpError, OSError):
            pass
        yield name


def _under_link(name, links):
    # Git for Windows can report descendants instead of the junction itself.
    while name:
        if name in links:
            return True
        name = name.rpartition(b"/")[0]
    return False


def _dirty(git, primary=None, metadata=None, *, rollback=False):
    if metadata is None:
        metadata = _load_baseline(git.root) if primary else {}
    paths, untracked = set(), set()
    status = _ROLLBACK_STATUS if rollback else (*_STATUS, "--")
    for item in git.run(*status).split(b"\0"):
        if item:
            (untracked if item[:2] in (b"??", b"!!") else paths).add(item[3:])
    # Check the index explicitly, including gitlinks hidden by submodule ignore rules.
    staged = git.run("diff", "--cached", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                     "--no-textconv", "--ignore-submodules=none", "--")
    paths.update(filter(None, staged.split(b"\0")))
    files = metadata.get("files", {})
    paths.update(name.encode() for name in _changed_includes(git.root, files))
    if rollback:
        untracked.difference_update(name.encode() for name, digest in files.items() if digest is not None)
    links = set()
    for name in metadata.get("linked_dirs", ()):
        (links if _link_matches(git.root, primary, name) else paths).add(name.encode())
    paths.update(p for p in untracked if not links or not _under_link(p, links))
    return paths


def list_worktrees(workspace, data_dir):
    _, rows, directory = _repository(workspace, data_dir)
    for index, row in enumerate(rows):
        _inspect(row, rows[0], index != 0 and _managed(row, directory))
    return rows


def _inspect(row, primary, managed):
    path, main = Path(row["path"]), primary["head"]
    row.update(is_hyperade=False, task_id=None, dirty=None, dirty_count=None, ahead=None, behind=None,
               slot_id=None, port_base=None, linked_dirs=[])
    try:
        if not _plain(path / ".git").exists():
            return
        current = Git(path)
        metadata = _load_baseline(path) if managed else {}
        paths = _dirty(current, Path(primary["path"]), metadata)
        if main and row["head"] == main:
            row.update(ahead=0, behind=0)
        elif main and row["head"]:
            counts = current.run("rev-list", "--left-right", "--count", row["head"] + "..." + main)
            row["ahead"], row["behind"] = map(int, counts.split())
    except (GitOpError, OSError, ValueError):
        return  # A single prunable or unreadable checkout is unknown, never clean.
    if managed:
        slot = metadata["slot_id"]
        row.update(is_hyperade=True, task_id=path.name, slot_id=slot, port_base=_port_base(slot),
                   linked_dirs=metadata["linked_dirs"])
    row.update(dirty=bool(paths), dirty_count=len(paths))


def prune_merged_worktrees(workspace, data_dir, *, target_ref="HEAD"):
    git, rows, directory = _repository(workspace, data_dir)
    commit = _commit(git, target_ref, "target")
    primary = Path(rows[0]["path"])
    pruned, skipped = [], []
    for row in rows[1:]:
        if not _managed(row, directory):
            continue
        path, branch = Path(row["path"]), row["branch"]
        item = dict(task_id=path.name, branch=branch)
        if row["locked"]:
            skipped.append(dict(item, reason="locked_worktree"))
            continue
        _inspect(row, rows[0], True)
        if row["dirty"] is not False:
            skipped.append(dict(item, reason="dirty_worktree" if row["dirty"] else "unreadable"))
            continue
        try:
            if not Git(primary).run("merge-base", "--is-ancestor", "refs/heads/" + branch, commit):
                skipped.append(dict(item, reason="unmerged_branch"))
                continue
            result = delete_worktree(primary, data_dir, path.name, force=False, delete_branch=True)
        except (GitOpError, OSError) as exc:
            skipped.append(dict(item, reason=getattr(exc, "code", "git_failed")))
            continue
        if result["branch_deleted"]:
            pruned.append(result)
        else:
            # The checkout is gone even when branch -d refuses the ref.
            skipped.append(dict(result, reason="branch_not_deleted"))
    return dict(target_ref=target_ref, pruned=pruned, skipped=skipped)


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
    registered = next((r for r in rows[1:] if r["branch"] == branch and _managed(r, directory)), None)
    if registered and registered["locked"]:
        raise GitOpError(409, "worktree_locked", "Worktree is locked")
    missing = _missing(dest)
    if missing:
        if registered:
            # Only unregister this prunable entry. Never force or prune siblings.
            git = git.at(_plain(Path(rows[0]["path"])))
            links = _load_baseline(dest)["linked_dirs"] if _plain(_baseline(dest)).exists() else []
        else:
            # A prior remove may have succeeded before baseline unlink failed.
            # A baseline alone never authorizes deletion of a branch.
            if any(Path(r["path"]) == dest or r["branch"] == branch for r in rows):
                raise GitOpError(403, "unmanaged_worktree", "Worktree identity changed")
            _load_baseline(dest)
    else:
        if not registered or not _plain(dest / ".git").is_file():
            raise GitOpError(403, "unmanaged_worktree", "Only managed linked worktrees can be removed")
        # The Git listing can outlive a moved checkout or a replaced .git pointer.
        target = git.at(dest)
        git = target.at(_plain(Path(rows[0]["path"])))
        if not _verify_identity(git, target, dest, branch):
            raise GitOpError(403, "unmanaged_worktree", "Worktree identity changed")
        metadata = _load_baseline(dest)
        paths = _dirty(target, git.root, metadata)
        if paths and not force:
            raise GitOpError(409, "dirty_worktree", "Worktree has local changes",
                             dirty_paths=[name.decode("utf-8", "replace") for name in sorted(paths)[:50]])
        links = metadata["linked_dirs"]
        if links:
            git._check_paths(dest)  # Unlink is a write too, before Git's own guard.
    if registered:
        detached = _unlink_registered_links(dest, links, git.root)
        try:
            if force and not missing:
                _force_remove(git, dest)
            else:
                git.run("worktree", "remove", str(dest))
            if not _missing(dest):
                raise GitOpError(409, "worktree_exists", "Worktree directory still exists")
        except BaseException as error:
            _restore_links(dest, git.root, detached, error)
            raise
    result = dict(ok=True, task_id=task_id, path=str(dest), branch=branch, branch_deleted=False)
    if registered and delete_branch:
        try:
            result["branch_deleted"] = bool(git.run("branch", "-d", "--", branch, codes=(0, 1)))
        except (GitOpError, OSError):
            result["branch_cleanup_pending"] = True
    try:
        _plain(_baseline(dest)).unlink(missing_ok=True)
    except (GitOpError, OSError):
        result["baseline_cleanup_pending"] = True
    try:
        _clear_checkpoints(git, dest)
    except (GitOpError, OSError):
        # The checkout is already gone. The node must unregister it regardless.
        result["checkpoint_cleanup_pending"] = True
    return result
