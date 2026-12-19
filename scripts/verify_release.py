"""Check the contents of the release archives before creating the draft."""

import hashlib
import io
import json
from pathlib import Path
import re
import stat
import sys
import tarfile
import unicodedata
import zipfile

from audit_compliance import SECRET
from build_node_pyz import build_node_pyz_bytes
from hyperade_artifact_sandbox.policy import plain_segment
from package_portable import _excluded

ROOT = Path(__file__).resolve().parents[1]
_PORTABLE_DIRS = {"packages", "packaging", "web-dist"}
_PORTABLE_FILES = {"hyperade", "hyperade.py", "hyperade.cmd", "LICENSE", "THIRD_PARTY_NOTICES.md", "manifest.json"}


def _layouts(tag):
    # Archive name -> (application root, edition, commercial). Portable is flat.
    return {
        f"HyperADE-{tag}-win-x64-lite.zip": ("HyperADE-win-x64", "lite", False),
        f"HyperADE-{tag}-win-x64-full.zip": ("HyperADE-win-x64-full", "full", False),
        f"HyperADE-{tag}-win-x64-commercial-lite.zip": ("HyperADE-win-x64-commercial-lite", "lite", True),
        f"HyperADE-{tag}-win-x64-commercial-full.zip": ("HyperADE-win-x64-commercial-full", "full", True),
        f"HyperADE-{tag}-portable.tar.gz": ("", "portable", False),
        f"HyperADE-{tag}-commercial-portable.tar.gz": ("", "portable", True),
    }


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def _member_path(member):
    if isinstance(member, zipfile.ZipInfo):
        # ZipInfo.filename can already have lost a NUL suffix or changed separators.
        name = member.orig_filename.replace("\\", "/")
        directory = name.endswith("/")
        attrs = member.external_attr
        kind = stat.S_IFMT(attrs >> 16)
        if (kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                or attrs & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DEVICE)
                or (attrs & stat.FILE_ATTRIBUTE_DIRECTORY and not directory)
                or (directory and member.file_size)):
            raise ValueError(f"Unsafe ZIP member type: {name}")
    else:
        name = member.name
        directory = member.isdir()
        if not (directory or member.isreg()) or (directory and member.size):
            raise ValueError(f"Unsafe tar member type: {name}")

    if directory:
        name = name.removesuffix("/")
    # Split before path normalization: empty, dot, drive and UNC segments must not disappear.
    if any(not plain_segment(p) or _excluded(p) or SECRET.fullmatch(p) for p in name.split("/")):
        raise ValueError(f"Unsafe release member: {name}")
    return name, directory


def _files(archive, root=None):
    """Validate every entry before reading, then index regular files relative to the expected root."""
    files = {}
    seen = set()
    members = archive.infolist() if isinstance(archive, zipfile.ZipFile) else archive
    for member in members:
        name, directory = _member_path(member)
        key = unicodedata.normalize("NFC", name).casefold()
        if key in seen:
            raise ValueError(f"Duplicate release member: {name}")
        seen.add(key)
        top, _, relative = name.partition("/")
        if root:
            if top != root or not (relative or directory):
                raise ValueError(f"Expected archive root {root}/: {name}")
            name = relative
        elif root == "":
            allowed = _PORTABLE_DIRS if directory or relative else _PORTABLE_FILES
            if top not in allowed:
                raise ValueError(f"Unexpected portable root: {name}")
        if not directory:
            files[name] = member
    return files


def check_bundle(path, version, node):
    layout = _layouts(f"v{version}").get(path.name)
    if layout is None:
        raise ValueError(f"Version mismatch or unexpected release filename: {path}")
    root, edition, commercial = layout
    windows = edition != "portable"
    with (zipfile.ZipFile(path) if windows else tarfile.open(path, "r:gz")) as archive:
        files = _files(archive, root)

        def read(name):
            if name not in files:
                raise ValueError(f"Missing release file: {path}: {name}")
            if windows:
                return archive.read(files[name])
            with archive.extractfile(files[name]) as stream:
                return stream.read()

        if not read("web-dist/index.html"):
            raise ValueError(f"Empty Web UI: {path}")
        sprites = [n for n in files if n.startswith("web-dist/theme/sprites/") and n.endswith(".webp")]
        if len(sprites) != (0 if commercial else 28):
            raise ValueError(f"Wrong sprite count: {path}")
        for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
            if not read(name).startswith((ROOT / name).read_bytes()):
                raise ValueError(f"Wrong {name}: {path}")
        marker = json.loads(read("manifest.json"), object_pairs_hook=_unique_object)
        keys = {"edition", "commercial"}
        if not windows:
            keys.update(("files", "file_count", "total_bytes"))
        if not (isinstance(marker, dict) and marker.keys() == keys and marker["edition"] == edition
                and type(marker["commercial"]) is bool and marker["commercial"] == commercial):
            raise ValueError(f"Wrong edition manifest: {path}")
        if edition == "lite":
            with zipfile.ZipFile(io.BytesIO(read("hub/adapters.zip"))) as adapters:
                _files(adapters)

        def package(project, module):
            return ("hub/" if windows else f"packages/{project}/") + module + "/"

        hub = package("hub-gateway", "hyperade_hub_gateway")
        agent = package("node-agent", "hyperade_node_agent")
        mcp = package("mcp-server", "hyperade_mcp_server")
        for source, key in ((hub + "__init__.py", "__version__"), (agent + "__init__.py", "__version__"),
                            (mcp + "__init__.py", "__version__"), (mcp + "server.py", "SERVER_VERSION")):
            if f'{key} = "{version}"'.encode() not in read(source).splitlines():
                raise ValueError(f"Version mismatch: {path}: {source}")
        data, digest = node
        if (read(hub + "hyperade-node.pyz") != data
                or read(hub + "hyperade-node.pyz.sha256") != (digest + "\n").encode("ascii")):
            raise ValueError(f"SSH node archive differs from source build: {path}")


def check_modules(folder, tag):
    expected = json.loads((ROOT / "modules/registry.json").read_bytes())
    files = {"registry.json"}
    license_bytes = (ROOT / "LICENSE").read_bytes().replace(b"\r\n", b"\n")
    for entry in expected["modules"]:
        name = f"hyperade-mod-{entry['id']}-{entry['version']}.tar.gz"
        files.add(name)
        entry["url"] = entry["url"].replace("/latest/download/", f"/download/{tag}/")
        digest = hashlib.sha256((folder / name).read_bytes()).hexdigest()
        if not entry["url"].endswith(f"/download/{tag}/{name}") or digest != entry["sha256"]:
            raise ValueError(f"Wrong module URL or SHA-256: {name}")
        with tarfile.open(folder / name, "r:gz") as archive:
            members = _files(archive, entry["id"])
            with archive.extractfile(members["LICENSE"]) as stream:
                if stream.read() != license_bytes:
                    raise ValueError(f"Wrong module license: {name}")
    if (len(files) != 12 or files != {p.name for p in folder.iterdir()}
            or json.loads((folder / "registry.json").read_bytes(), object_pairs_hook=_unique_object) != expected):
        raise ValueError("Expected 11 modules and the matching tag-pinned registry")


if __name__ == "__main__":
    tag, *archives = sys.argv[1:]
    if not re.fullmatch(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", tag):
        raise ValueError("Expected release tag vX.Y.Z")
    expected = _layouts(tag)
    if len(archives) != len(expected) or {Path(p).name for p in archives} != expected.keys():
        raise ValueError(f"Expected four Windows ZIPs and two portable archives for {tag}")
    check_modules(Path("dist/modules"), tag)
    node = build_node_pyz_bytes()
    with zipfile.ZipFile(io.BytesIO(node[0])) as pyz:
        _files(pyz)
        if f'__version__ = "{tag[1:]}"'.encode() not in pyz.read("hyperade_node_agent/__init__.py").splitlines():
            raise ValueError("SSH node version mismatch")
    for filename in archives:
        check_bundle(Path(filename), tag[1:], node)
