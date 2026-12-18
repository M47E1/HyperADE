"""Build the standalone, stdlib-only HyperADE Node Agent from source."""

import argparse
import hashlib
import io
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


_PACKAGES = (
    "node-agent", "protocol", "mesh-auth", "drop-v2", "artifact-sandbox",
    "git-diff", "git-ops", "ops-dx", "loopback-auth",
    "adapters/base", "adapters/acp", "adapters/agy-acp", "adapters/claude-code",
    "adapters/codex", "adapters/dsh", "adapters/pi-rpc",
)
_MAIN = b"from hyperade_node_agent.__main__ import main\n\nmain()\n"


def build_node_pyz_bytes(repo_root=None) -> tuple[bytes, str]:
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[1]
    files = {"__main__.py": _MAIN}
    for project in _PACKAGES:
        folder = root / "packages" / project
        # Include only the import package, never project-level fixtures or assets.
        package, = (p.parent for p in folder.glob("hyperade_*/__init__.py"))
        for path in package.rglob("*.py"):
            rel = path.relative_to(folder)
            if (any(not part.isidentifier() or part in {"tests", "docs", "cache", "__pycache__"}
                    for part in rel.parts[:-1]) or path.name.startswith("test_")):
                continue
            # Other ops-dx commands depend on the Hub and are not node runtime.
            if project == "ops-dx" and path.name not in {"__init__.py", "handoff.py"}:
                continue
            if path.resolve() != path.absolute():
                raise ValueError("Indirect node source path")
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
