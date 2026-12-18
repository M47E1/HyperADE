"""Build the standalone, stdlib-only HyperADE Node Agent from source."""

import argparse
import hashlib
import io
import stat
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

_ROOT = Path(__file__).resolve().parents[1]
if "hyperade_artifact_sandbox" not in sys.modules:
    sys.path.insert(0, str(_ROOT / "packages" / "artifact-sandbox"))
from hyperade_artifact_sandbox.policy import plain_segment, sensitive_segment


_PACKAGES = (
    "node-agent", "protocol", "mesh-auth", "drop-v2", "artifact-sandbox",
    "git-diff", "git-ops", "ops-dx", "loopback-auth",
    "adapters/base", "adapters/acp", "adapters/agy-acp", "adapters/claude-code",
    "adapters/codex", "adapters/dsh", "adapters/pi-rpc",
)
_MAIN = b"from hyperade_node_agent.__main__ import main\n\nmain()\n"


def _plain(path):
    name = path.name
    if name.startswith(".") or not plain_segment(name) or sensitive_segment(name):
        return False
    info = path.lstat()
    return not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _sources(folder):
    for path in folder.iterdir():
        name = path.name
        if not _plain(path):
            continue
        if path.is_dir():
            if name.isidentifier() and name.casefold() not in {"tests", "docs", "data", "cache", "__pycache__"}:
                yield from _sources(path)
        elif name.endswith(".py") and not name.startswith("test_") and path.is_file():
            yield path


def build_node_pyz_bytes(repo_root=None) -> tuple[bytes, str]:
    root = Path(repo_root).resolve() if repo_root is not None else _ROOT
    files = {"__main__.py": _MAIN}
    for project in _PACKAGES:
        folder = root
        for part in ("packages", *Path(project).parts):
            folder /= part
            if not _plain(folder):
                raise ValueError("Indirect node project path")
        # Include only the import package, never project-level fixtures or assets.
        package, = (p for p in folder.glob("hyperade_*") if p.name.isidentifier() and _plain(p) and p.is_dir())
        for path in _sources(package):
            rel = path.relative_to(folder)
            if rel.as_posix() == "hyperade_adapter_base/contract.py":
                continue
            # Other ops-dx commands depend on the Hub and are not node runtime.
            if project == "ops-dx" and path.name not in {"__init__.py", "handoff.py"}:
                continue
            files[rel.as_posix()] = path.read_bytes().replace(b"\r\n", b"\n")

    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, content in sorted(files.items()):
            info = ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    data = buffer.getvalue()
    return data, hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    output = parser.parse_args().output
    data, digest = build_node_pyz_bytes()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)
    output.with_name(output.name + ".sha256").write_bytes((digest + "\n").encode("ascii"))


if __name__ == "__main__":
    main()
