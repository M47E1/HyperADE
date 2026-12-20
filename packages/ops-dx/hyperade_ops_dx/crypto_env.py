"""Opt-in Hub crypto runtime. Discovery never creates state or installs packages."""

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from hyperade_loopback_auth.fs import ensure_state_dir, instance_lock, private_directory
from hyperade_protocol import encode_json

from . import startup_path

DEFAULT_FLAGS = ("-I", "-S", "-B")
CRYPTO_FLAGS = ("-I", "-B")
CRYPTO_REQUIREMENT = "cryptography>=42,<45"
_PROBE = """\
import sys
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
if sys.version_info >= (3, 10) and sys.flags.isolated and not sys.flags.no_site:
    print("crypto-ok")
"""


def _plain_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Expected a regular local file")
    return info


def plain_executable(python_path):
    """Check the supplied name and every parent before invoking it. Never search PATH."""
    path = Path(python_path)
    if (not path.is_absolute() or ".." in path.parts or not str(path).isprintable()
            or os.name == "nt" and (path.drive.startswith("\\") or ":" in str(path)[2:])
            or not re.fullmatch(r"python(?:3(?:\.\d+)?)?" + (r"\.exe" if os.name == "nt" else ""),
                                path.name, re.IGNORECASE)):
        raise ValueError("Expected an absolute Python executable")
    startup_path(path)
    for parent in reversed(path.parents):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Unsafe interpreter directory")
        if os.name == "posix" and (info.st_uid not in (0, os.geteuid())
                                  or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise PermissionError("Untrusted interpreter directory")
    info = _plain_file(path)
    if (not os.access(path, os.X_OK) or os.name == "posix"
            and (info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022)):
        raise PermissionError("Unsafe Python executable")
    return str(path)


def _python(data, explicit, *, create=False):
    root = data / "crypto-venv"
    if explicit is not None:
        path = Path(explicit)
        if not path.is_relative_to(root):
            return plain_executable(path)
    with private_directory(root, create=create):
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700)):
            raise PermissionError("Expected a user-owned private crypto-venv")
        if create and not any(root.iterdir()):
            # Retry an interrupted first creation, never clear or rebuild a populated tree.
            _run([sys.executable, *DEFAULT_FLAGS, "-m", "venv", "--copies", str(root)], timeout=120)
        cfg = root / "pyvenv.cfg"
        if _plain_file(cfg).st_size > 16384:
            raise ValueError("Invalid private venv")
        lines = cfg.read_text(encoding="utf-8").splitlines()
        system_site = [v.strip().lower() for k, _, v in (line.partition("=") for line in lines)
                       if k.strip().lower() == "include-system-site-packages"]
        if system_site != ["false"]:
            raise ValueError("Expected an isolated venv")
        path = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if explicit is not None and Path(explicit) != path:
            raise ValueError("Unexpected private interpreter")
        return plain_executable(path)


def _run(command, *, timeout, probe=False):
    from hyperade_loopback_auth import ENV_TOKEN

    env = os.environ.copy()
    env.pop(ENV_TOKEN, None)
    env["PIP_CONFIG_FILE"] = os.devnull
    return subprocess.run(command, shell=False, stdin=subprocess.DEVNULL, env=env, timeout=timeout,
                          stdout=subprocess.PIPE if probe else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          check=True, **({"umask": 0o077} if os.name == "posix" else {}))


def _verified_python(data, explicit):
    python = _python(data, explicit)
    result = _run([python, *CRYPTO_FLAGS, "-c", _PROBE], timeout=8, probe=True)
    if result.stdout.strip() != b"crypto-ok":
        raise ValueError("Python lacks the required crypto capabilities")
    return python


def _discover(data_dir):
    from hyperade_hub_gateway.setup import SetupStore

    try:
        data = startup_path(data_dir)
        with private_directory(data, create=False):
            explicit = SetupStore(data).load().get("crypto_python")
            python = _verified_python(data, explicit)
            return python, "crypto_python" if explicit else "crypto-venv"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None, "default"


def crypto_status(data_dir):
    python, source = _discover(data_dir)
    return {"crypto_available": python is not None, "source": source}


def resolve_hub_python(data_dir, default_python=sys.executable):
    python, _ = _discover(data_dir)
    return (python, CRYPTO_FLAGS) if python else (default_python, DEFAULT_FLAGS)


def enable_crypto_env(data_dir, *, python_path=None):
    """Only the explicit enable command may install wheels or modify private settings."""
    from hyperade_hub_gateway.paths import INSTANCE_LOCK
    from hyperade_hub_gateway.setup import SetupStore

    data = ensure_state_dir(startup_path(data_dir))
    lock = instance_lock(data / INSTANCE_LOCK)
    with lock:
        lock.verify_dir(data)
        store = SetupStore(data)
        settings = store.load()
        explicit = str(python_path) if python_path is not None else None
        if explicit is None:
            python = _python(data, None, create=True)
            _run([python, *CRYPTO_FLAGS, "-m", "pip", "--isolated", "--disable-pip-version-check",
                  "--no-input", "install", "--only-binary=:all:", "--no-cache-dir", CRYPTO_REQUIREMENT],
                 timeout=300)
        _verified_python(data, explicit)
        if explicit is not None or "crypto_python" in settings:
            if explicit is not None:
                settings["crypto_python"] = explicit
            lock.verify_dir(data)
            store.save(settings, keep_conflicts=store.custom_acp_conflicts, clear_crypto_python=explicit is None)
    return {"crypto_available": True, "source": "crypto_python" if explicit else "crypto-venv"}


def relaunch_hub(data, launcher, args):
    """Re-evaluate the policy at launch, not when a shortcut is installed."""
    python, flags = resolve_hub_python(data, default_python=sys.executable)
    same_python = os.path.normcase(python) == os.path.normcase(sys.executable)
    if same_python and (
            flags == DEFAULT_FLAGS
            or (sys.flags.isolated and sys.flags.dont_write_bytecode and sys.flags.no_site == ("-S" in flags))):
        return None
    command = [python, *flags, "-X", "utf8", str(launcher), *args]
    if os.name == "nt":
        # Preserve the foreground process and the shell's parent-stdin pipe on Windows.
        return subprocess.run(command, shell=False).returncode
    os.execv(python, command)


def main(argv=None):
    from hyperade_hub_gateway.paths import default_data_dir

    parser = argparse.ArgumentParser(prog="hyperade crypto", description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("status", "enable"))
    parser.add_argument("--data-dir", default=str(default_data_dir()))
    parser.add_argument("--python", "--python-path", dest="python_path", help="use an existing Python with crypto")
    args = parser.parse_args(argv)
    if args.action == "status":
        if args.python_path is not None:
            parser.error("--python requires enable")
        result = crypto_status(args.data_dir)
    else:
        try:
            result = enable_crypto_env(args.data_dir, python_path=args.python_path)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            parser.exit(2, "hyperade crypto: enable failed; stop the Hub and check permissions, Python and wheels.\n")
    print(encode_json(result).decode("utf-8"))
    return 0
