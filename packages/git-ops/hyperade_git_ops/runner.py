"""Bounded, non-interactive Git for local repositories."""

import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Thread
from time import monotonic

_FILTER = r"^filter\..*\.(clean|smudge|process|required)$"
_LIMIT = 4 << 20
AGENT_DIRS = tuple(f".{agent}" for agent in ("codex", "claude"))
PROTECTED_PATH = re.compile(r"(?:^|[/\\=])(?:\.git[/\\]hooks|\.gitconfig)(?:[/\\]|$)", re.I)
_OPTIONS = frozenset("""
    -b -d -m -u -z -- --no-checkout --porcelain --porcelain=v1 --no-renames
    --untracked-files=all --ignored=traditional --ignore-submodules=none
    --cached --name-only --no-ext-diff --no-textconv --verify --quiet --end-of-options --left-right --count
    --path-format=absolute --git-common-dir --show-toplevel --symbolic-full-name --is-ancestor
""".split())


class GitOpError(RuntimeError):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def _environment(root):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "LD_", "DYLD_"))}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CEILING_DIRECTORIES=str(root.parent), GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="", LC_ALL="C")
    return env


class Git:
    def __init__(self, root, *, timeout=20, filters=()):
        self.root = Path(root).absolute()
        self.deadline = monotonic() + timeout
        exe = shutil.which("git.exe" if os.name == "nt" else "git")
        if not exe or (executable := Path(exe).resolve()).is_relative_to(self.root):
            raise GitOpError(503, "git_unavailable", "No trusted Git executable")
        self.env = _environment(self.root)
        self.command = [str(executable), "--no-pager", "--literal-pathspecs", "--no-replace-objects",
                        "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
                        "-c", "core.autocrlf=false", "-c", "core.untrackedCache=false",
                        "-c", "core.excludesFile=" + os.devnull, "-c", "core.attributesFile=" + os.devnull,
                        "-c", "submodule.recurse=false"]
        # Both checkout and status can execute repository-configured filter drivers.
        keys = self._exec(("config", "--includes", "--null", "--name-only", "--get-regexp", _FILTER), codes=(0, 1))
        self.filters = set(filters).union(keys.split(b"\0")) - {b""}
        for raw in sorted(self.filters):
            key = os.fsdecode(raw)
            if not re.fullmatch(_FILTER, key) or re.search(r"[=\r\n]", key):
                raise GitOpError(403, "unsafe_git_config", "Invalid Git filter name")
            self.command += ["-c", key + ("=false" if key.endswith(".required") else "=")]

    def at(self, root):
        # Keep both contexts disabled: worktree remove runs status in the linked checkout.
        return self if self.root == root else Git(root, timeout=self.deadline - monotonic(), filters=self.filters)

    def run(self, *args, codes=(0,)):
        if args in (("ls-files", "-co", "--exclude-standard", "-z", "--"), ("ls-files", "-z", "--")):
            self._check_paths()
            return self._exec(args)
        # Use complete options only: Git also accepts abbreviated long flags.
        if any(PROTECTED_PATH.search(a) or a.startswith("-") and a not in _OPTIONS for a in args):
            raise GitOpError(403, "unsafe_git_command", "Git operation not allowed")
        match args:
            case ("merge-base", "--is-ancestor", _, _):
                return self._exec(args, (0, 1), returncode=True) == 0
            case ("worktree", "list", *_) | ("status" | "diff" | "rev-parse" | "rev-list", *_):
                return self._exec(args, codes)
            case ("worktree", "add", "--no-checkout", "-b", _, dest, _) | ("worktree", "remove", dest):
                return self._write(args, dest, codes)
            case ("read-tree", "-m", "-u", "HEAD") | ("branch", "-d", "--", _):
                return self._write(args, codes=codes)
        raise GitOpError(403, "unsafe_git_command", "Git operation not allowed")

    def _write(self, args, dest=None, codes=(0,), *, stdin=subprocess.DEVNULL):
        self._check_paths(dest)
        return self._exec(args, codes, stdin=stdin)

    def _check_paths(self, dest=None):
        # A .git file can redirect even a plain, registered workspace into a private home.
        paths = self._exec(("rev-parse", "--path-format=absolute", "--git-common-dir",
                            "--absolute-git-dir", "--show-toplevel")).decode().splitlines()
        if len(paths) != 3 or Path(paths[-1]) != self.root:
            raise GitOpError(403, "unsafe_path", "Unexpected Git worktree root")
        if dest is not None:
            paths.append(dest)
        home = Path.home()
        private = [(home / name).resolve() for name in AGENT_DIRS]
        for path in map(Path, paths):
            actual = path.resolve()
            if (not path.is_absolute() or PROTECTED_PATH.search(str(actual))
                    or any(actual.is_relative_to(root) for root in private)):
                raise GitOpError(403, "unsafe_path", "Protected Git location")

    def _exec(self, args, codes=(0,), *, stdin=subprocess.DEVNULL, limit=None, returncode=False):
        if limit is None:
            limit = _LIMIT
        if monotonic() >= self.deadline:
            raise GitOpError(504, "git_timeout", "Git operation timed out")
        out = None
        try:
            process = subprocess.Popen([*self.command, *args], cwd=self.root, env=self.env, shell=False,
                                       stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

            def drain():
                nonlocal out
                try:
                    with process.stdout as pipe:
                        out = pipe.read(limit + 1)
                except OSError:
                    return  # Never accept a partial status as clean.

            reader = Thread(target=drain, daemon=True)
            reader.start()
            reader.join(max(0, self.deadline - monotonic()))
            if out is None or len(out) > limit:
                process.kill()
            process.wait(timeout=max(0, self.deadline - monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise GitOpError(504, "git_timeout", "Git operation timed out") from None
        except OSError:
            raise GitOpError(503, "git_unavailable", "Could not run Git") from None
        if reader.is_alive():
            raise GitOpError(504, "git_timeout", "Git operation timed out")
        if out is not None and len(out) > limit:
            raise GitOpError(413, "git_output_limit", "Git output exceeded the safety limit")
        if out is None or process.returncode not in codes:
            raise GitOpError(409, "git_failed", "Git operation failed")
        return process.returncode if returncode else out
