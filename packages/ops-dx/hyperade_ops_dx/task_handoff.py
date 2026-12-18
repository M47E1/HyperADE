"""Versioned, text-only task relay. Never export a transcript or rewrite patch bytes."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import shutil
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.parse import urlsplit, urlunsplit

from hyperade_adapter_base import utc_now
from hyperade_adapter_base.blocks import redact
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment
from hyperade_drop import is_plain_local
from hyperade_ops_dx.export_thread import _ARTIFACT, _redact
from hyperade_protocol import decode_json, validate_adapter_id, validate_handoff, validate_node_id
from hyperade_protocol.validation import validate_handoff_remote, validate_handoff_text

try:
    from hyperade_git_diff.policy import is_sensitive_path
except ModuleNotFoundError:
    is_sensitive_path = None


MAX_HANDOFF_PATCH_BYTES = 16 << 20
MAX_HANDOFF_REQUEST_BYTES = MAX_HANDOFF_PATCH_BYTES + (256 << 10)
HANDOFF_LIMITS = {"prepare": 256 << 10, "apply": MAX_HANDOFF_REQUEST_BYTES}
_LISTS = ("done_items", "open_questions", "constraints")
_NODE_ARTIFACT = re.compile(r"""(?i)(?:https?://[^/\s]+)?/node/v1/artifacts/[^/\s]+/[^\s<>"')\]]+""")


class HandoffError(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def _clean(text):
    text = _NODE_ARTIFACT.sub("[attachment]", _ARTIFACT.sub("[attachment]", text))
    return redact(_redact(text))


def sanitize_repo_remote(remote: str) -> str:
    """Keep a comparable, credential-free origin; never send a local filesystem path."""
    value = remote.strip()
    try:
        if "://" in value:
            url = urlsplit(value)
            value = urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
        else:
            # Git also accepts the scp-like user@host:path spelling.
            value = re.sub(r"^[^/@\s]+@(?=[^/]+:)", "", value)
        if _clean(value) == value:
            return validate_handoff_remote(value)
    except ValueError:
        pass
    # Distinct private origins must not all compare equal to "no origin".
    return "redacted:" + sha256(value.encode()).hexdigest()


def _unsafe():
    return HandoffError(400, "sensitive_patch_file", "Patch contains a sensitive or unsafe path")


def _check_name(name):
    from hyperade_git_ops.worktree import _protected

    if _protected(name) or is_sensitive_path and is_sensitive_path(name):
        raise _unsafe()
    for part in name.split("/"):
        if (not plain_segment(part) or sensitive_segment(part) or part.casefold().startswith(".env")
                or part.casefold() in ("secrets.json", "notify.json") or "~" in part):
            raise _unsafe()
    return name


def _headers(patch):
    # A removed "-- option" or an added "++ counter" is not a file header.
    # Walk lines lazily rather than expanding a many-line 16 MiB patch into a list.
    old = new = 0
    for line in re.finditer(r"(?m)^([^\n]).*", patch):
        if (old or new) and line[1] in " +-":
            old -= line[1] != "+"
            new -= line[1] != "-"
            if min(old, new) < 0:
                raise HandoffError(400, "invalid_request", "Invalid patch hunk")
            continue
        text = line[0].removesuffix("\r")
        if hunk := re.match(r"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@", text):
            old, new = (int(n or 1) for n in hunk.groups())
        else:
            yield text


def inspect_patch_paths(patch: str) -> list[str]:
    """Read both sides, including mode-only changes. Never interpret shell escapes."""
    paths = {}

    def add(name, *, prefixed=True):
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1]
        # C-escaped names (including octal-encoded traversal) fail closed. Our
        # own Git invocation emits UTF-8 and always uses the a/ and b/ prefixes.
        if prefixed and name.startswith(("a/", "b/")):
            name = name[2:]
        paths[_check_name(name)] = None

    if "\0" in patch:
        raise HandoffError(400, "invalid_request", "Only UTF-8 text patches are supported")
    for line in _headers(patch):
        if re.match(r"(?:new file mode|deleted file mode|old mode|new mode|index \S+)\s+0*(?:120000|160000)", line):
            raise _unsafe()
        if line == "GIT binary patch" or line.startswith("Binary files ") and line.endswith(" differ"):
            raise HandoffError(400, "invalid_request", "Only UTF-8 text patches are supported")
        match = re.fullmatch(r"(diff --git|---|\+\+\+|(?:copy|rename) (?:from|to))[ \t]+(.*)", line)
        if not match:
            continue
        header, value = match.groups()
        if header == "diff --git":
            # Git does not quote a space in an otherwise plain filename.
            mid = len(value) // 2
            if value.startswith("a/") and value[mid:mid + 3] == " b/" and value[2:mid] == value[mid + 3:]:
                add(value[:mid])
                continue
            pair = re.split(r' (?="?b/)', value, maxsplit=1)
            if len(pair) != 2:
                pair = value.split(" ", 1)
            if len(pair) != 2:
                raise _unsafe()
            for name in pair:
                add(name)
        elif header in ("---", "+++"):
            name = value.partition("\t")[0]
            if name != "/dev/null":
                add(name)
        else:
            add(value, prefixed=False)
    return list(paths)


def _patch_bytes(patch):
    if not isinstance(patch, str):
        raise HandoffError(400, "invalid_request", "Expected a text patch")
    raw = patch.encode("utf-8")
    if len(raw) > MAX_HANDOFF_PATCH_BYTES:
        raise HandoffError(413, "patch_too_large", "Patch exceeds 16 MiB")
    return raw


def _inspect(handoff, patch):
    warnings = []

    def field(key, text, clean=_clean):
        result = clean(text)
        if result != text:
            warnings.append(f"Redacted {key}")
        return result

    repo = handoff["repo_ref"]
    clean = dict(handoff, repo_ref=dict(repo, remote=field("repo_ref.remote", repo["remote"], sanitize_repo_remote)))
    validate_handoff(clean)
    clean["repo_ref"]["branch"] = field("repo_ref.branch", repo["branch"])
    clean["next_step"] = field("next_step", handoff["next_step"])
    for key in _LISTS:
        clean[key] = [field(f"{key}[{i}]", text) for i, text in enumerate(handoff[key])]
    paths = []
    if patch is not None:
        paths = inspect_patch_paths(patch)
        if _clean(patch) != patch:
            warnings.append("Possible secrets or private data in patch; review before sharing. Patch is unchanged.")
    return validate_handoff(clean), paths, warnings


def redact_handoff(handoff: dict, patch: str | None = None) -> tuple[dict, str | None, list[str]]:
    if patch is not None:
        _patch_bytes(patch)
    clean, _, warnings = _inspect(handoff, patch)
    return clean, patch, warnings


def verify_patch(handoff: dict, patch: str | None) -> bytes | None:
    raw = None if patch is None else _patch_bytes(patch)
    digest = None if raw is None else sha256(raw).hexdigest()
    if digest != handoff["patch_sha256"] or len(raw or b"") != handoff["patch_bytes"]:
        raise HandoffError(409, "patch_sha256_mismatch", "Patch does not match its digest and byte count")
    return raw


def build_relay_prompt(handoff: dict) -> str:
    validate_handoff(handoff)
    fields = ("repo_ref", "done_items", "next_step", "open_questions", "constraints")
    context = {key: handoff[key] for key in fields}
    return "Continue this task from its handoff:\n" + json.dumps(
        context, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def decode_handoff_request(action, body, *, hub=False):
    limit = HANDOFF_LIMITS[action]
    if len(body) > limit:
        raise HandoffError(413, "payload_too_large", "Handoff request exceeds size limit")
    args = decode_json(body, max_bytes=limit)
    if not isinstance(args, dict):
        raise ValueError("Expected handoff parameters")
    prepare = action == "prepare"
    selector = "node_id" if prepare else "target_node_id"
    required = {"adapter_id", "thread_id", "done_items", "next_step"} if prepare else {
        "adapter_id", "workspace_id", "handoff"}
    flags = {"include_patch"} if prepare else {"use_worktree", "allow_base_mismatch"}
    optional = {"workspace_id", "open_questions", "constraints"} if prepare else {"patch"}
    if hub:
        validate_node_id(args.get(selector))
        required.add(selector)
    if (not required <= args.keys() or args.keys() - required - optional - flags
            or any(type(args[key]) is not bool for key in flags & args.keys())):
        raise ValueError("Invalid handoff parameters")
    validate_adapter_id(args["adapter_id"])
    for key in ("thread_id", "workspace_id"):
        if key in args and (not isinstance(args[key], str) or not args[key].strip()):
            raise ValueError("Invalid handoff identifier")
    if prepare:
        validate_handoff_text(args)
    elif hub:
        validate_handoff(args["handoff"])
        if args.get("patch") is not None and not isinstance(args["patch"], str):
            raise ValueError("Invalid patch")
    return args


def _repository(root):
    from hyperade_git_ops.runner import Git

    if not is_plain_local(root) or not (is_plain_local(root / ".git") or is_plain_local(root / ".git", file=True)):
        raise HandoffError(400, "not_git_repository", "Expected a local Git workspace root")
    git = Git(root)
    # Use the runner's write-side repository and gitdir checks even for export.
    head = git._write(("rev-parse", "HEAD")).decode().strip()
    branch = git._exec(("rev-parse", "--abbrev-ref", "HEAD")).decode().strip()
    remote = git._exec(("remote", "get-url", "origin"), codes=(0, 2)).decode().rstrip("\r\n")
    return git, dict(remote=remote, branch=branch, base_commit=head)


def _local_file(root, name):
    path = root / _check_name(name)
    if os.path.lexists(path):
        if not is_plain_local(path, file=True) or path.lstat().st_nlink != 1:
            raise _unsafe()
        return path
    parent = next(p for p in path.parents if os.path.lexists(p))
    if not is_plain_local(parent):
        raise _unsafe()
    return None


def _diff(git):
    # Check tracked names before asking Git to print any file contents. No
    # external diff, text conversion, submodule recursion or implicit prefixes.
    args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative", "--no-renames",
            "--submodule=short", "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/")
    names = git._exec((*args, "--name-only", "-z", "HEAD", "--"))
    for name in filter(None, names.decode().split("\0")):
        _local_file(git.root, name)
    return git._exec(("-c", "core.quotePath=false", *args, "HEAD", "--"), limit=MAX_HANDOFF_PATCH_BYTES)


def prepare_handoff(app, args):
    aid, tid = args["adapter_id"], args["thread_id"]
    adapter = app._adapter(aid)
    thread = adapter.get_thread(tid)
    if "workspace_id" in args:
        _, root = app._git_workspace(aid, args["workspace_id"])
    else:
        workspace = app._thread_workspace(adapter, tid, thread)
        if not workspace:
            raise HandoffError(400, "invalid_request", "Thread has no workspace; specify workspace_id")
        _, root = workspace
    turns = thread.get("turn_count")
    if turns is None:
        turns = sum(m.get("role") == "user" for m in thread.get("messages", ()))
    git, repo = _repository(root)
    raw = _diff(git) if args.get("include_patch") else b""
    if args.get("include_patch") and git.run("rev-parse", "HEAD").decode().strip() != repo["base_commit"]:
        raise HandoffError(409, "repo_ref_mismatch", "Workspace changed during handoff")
    handoff = dict(schema_version=1, handoff_id=token_hex(16), created_at=utc_now(), repo_ref=repo,
                   patch_sha256=sha256(raw).hexdigest() if raw else None, patch_bytes=len(raw),
                   done_items=args["done_items"], next_step=args["next_step"],
                   open_questions=args.get("open_questions", []), constraints=args.get("constraints", []),
                   source_summary=dict(adapter_id=aid, turn_count=turns))
    clean, patch, warnings = redact_handoff(handoff, raw.decode() if raw else None)
    return dict(handoff=clean, patch=patch, warnings=warnings)


@contextmanager
def _patch_checkout(git, raw, paths):
    """Hold a rollback copy of just the touched files until the turn is accepted."""
    if not raw:
        yield
        return
    with TemporaryFile() as stream, TemporaryDirectory() as folder:
        stream.write(raw)
        stream.seek(0)
        args = ("apply", "-p1", "--whitespace=nowarn")
        # Git's own parser must agree with our headers. Do not let Git read
        # or overwrite a link, or let a fake header select a rollback file.
        stats = git._write((*args, "--numstat", "-z", "--"), stdin=stream)
        actual = {row.split("\t", 2)[-1] for row in stats.decode().split("\0") if row}
        if not actual or actual != set(paths):
            raise _unsafe()
        for name in paths:
            _local_file(git.root, name)
        stream.seek(0)
        git._write((*args, "--check", "--"), stdin=stream)
        copies, missing = {}, set()
        for i, name in enumerate(paths):
            target = git.root / name
            if _local_file(git.root, name):
                copies[target] = shutil.copy2(target, Path(folder) / str(i))
            else:
                copies[target] = None
                for parent in target.parents:
                    if parent.exists():
                        break
                    missing.add(parent)
        stream.seek(0)
        try:
            git._write((*args, "--"), stdin=stream)
            yield
        except BaseException:
            for target, backup in copies.items():
                _local_file(git.root, target.relative_to(git.root).as_posix())
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup, target)
            for parent in sorted(missing, key=lambda p: len(p.parts), reverse=True):
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            raise


def apply_handoff(app, args):
    # No workspace lookup, Git command or worktree allocation before integrity.
    handoff = validate_handoff(args["handoff"])
    patch = args.get("patch")
    raw = verify_patch(handoff, patch)
    aid, wid = args["adapter_id"], args["workspace_id"]
    app._require_configured(aid)
    _, root = app._git_workspace(aid, wid)
    _, repo = _repository(root)
    expected = handoff["repo_ref"]
    mismatch = (repo["base_commit"] != expected["base_commit"]
                or sanitize_repo_remote(repo["remote"]) != expected["remote"])
    if mismatch and not args.get("allow_base_mismatch"):
        raise HandoffError(409, "repo_ref_mismatch", "Workspace origin or HEAD differs from the handoff")
    clean, paths, warnings = _inspect(handoff, patch)
    if mismatch:
        warnings.append("Applying to a different origin or base commit by explicit request")
    created = None

    def checkout(actual):
        # NodeApp runs this inside the same exclusive lease as start_turn.
        if actual != (Path(created["path"]) if created else root):
            raise HandoffError(409, "repo_ref_mismatch", "Workspace changed during handoff")
        git, current = _repository(actual)
        if (current["base_commit"] != repo["base_commit"]
                or sanitize_repo_remote(current["remote"]) != sanitize_repo_remote(repo["remote"])):
            raise HandoffError(409, "repo_ref_mismatch", "Workspace changed during handoff")
        return _patch_checkout(git, raw, paths)

    try:
        if args.get("use_worktree"):
            task = "ho-" + clean["handoff_id"][:12].lower()
            created = app.worktrees(aid, wid, "create", task_id=task, base_ref=repo["base_commit"])
        target = created["workspace_id"] if created else wid
        turn = app.start_turn(aid, dict(workspace_id=target, prompt=build_relay_prompt(clean)),
                              prepare_workspace=checkout)
    except BaseException:
        if created:
            # Never force deletion: a concurrent local change must survive.
            app.worktrees(aid, wid, "delete", task_id=task, delete_branch=True)
        raise
    result = dict(handoff_id=clean["handoff_id"], workspace_id=target, thread_id=turn["thread_id"], warnings=warnings)
    if created:
        result["worktree_branch"] = created["branch"]
    if turn.get("turn_id"):
        result["turn_id"] = turn["turn_id"]
    return result
