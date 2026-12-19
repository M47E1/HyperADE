"""Check the contents of the release archives before creating the draft."""

import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import sys
import tarfile
import zipfile

from audit_compliance import SECRET
from build_node_pyz import build_node_pyz_bytes
from package_portable import _excluded

ROOT = Path(__file__).resolve().parents[1]


def check_names(names):
    for name in names:
        parts = PurePosixPath(name.replace("\\", "/")).parts
        if any(p in ("/", "..") or _excluded(p) or SECRET.fullmatch(p.rstrip(" .")) for p in parts):
            raise ValueError(f"Unsafe release member: {name}")


def check_bundle(path, version, node):
    windows = path.suffix == ".zip"
    commercial = "-commercial-" in path.name
    with (zipfile.ZipFile(path) if windows else tarfile.open(path, "r:gz")) as archive:
        names = archive.namelist() if windows else archive.getnames()
        check_names(names)
        prefix = names[0].split("/")[0] + "/" if windows else ""

        def read(name):
            if windows:
                return archive.read(prefix + name)
            with archive.extractfile(name) as stream:
                return stream.read()

        if not read("web-dist/index.html") or len(set(names)) != len(names):
            raise ValueError(f"Empty Web UI or duplicate members: {path}")
        sprites = [n for n in names if n.startswith(prefix + "web-dist/theme/sprites/") and n.endswith(".webp")]
        if len(sprites) != (0 if commercial else 28):
            raise ValueError(f"Wrong sprite count: {path}")
        for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
            if not read(name).startswith((ROOT / name).read_bytes()):
                raise ValueError(f"Wrong {name}: {path}")
        marker = json.loads(read("manifest.json"))
        if windows:
            edition = "lite" if path.name.endswith("-lite.zip") else "full"
            if marker != {"edition": edition, "commercial": commercial}:
                raise ValueError(f"Wrong edition: {path}")
            if edition == "lite":
                with zipfile.ZipFile(io.BytesIO(read("hub/adapters.zip"))) as adapters:
                    check_names(adapters.namelist())
        elif marker["edition"] != "portable" or marker["commercial"] is not commercial:
            raise ValueError(f"Wrong portable edition: {path}")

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
            check_names(archive.getnames())
            with archive.extractfile(entry["id"] + "/LICENSE") as stream:
                if stream.read() != license_bytes:
                    raise ValueError(f"Wrong module license: {name}")
    if (len(files) != 12 or files != {p.name for p in folder.iterdir()}
            or json.loads((folder / "registry.json").read_bytes()) != expected):
        raise ValueError("Expected 11 modules and the matching tag-pinned registry")


if __name__ == "__main__":
    tag, *archives = sys.argv[1:]
    if len(archives) != 6 or len(set(archives)) != 6:
        raise ValueError("Expected four Windows ZIPs and two portable archives")
    check_modules(Path("dist/modules"), tag)
    node = build_node_pyz_bytes()
    with zipfile.ZipFile(io.BytesIO(node[0])) as pyz:
        check_names(pyz.namelist())
        if f'__version__ = "{tag[1:]}"'.encode() not in pyz.read("hyperade_node_agent/__init__.py").splitlines():
            raise ValueError("SSH node version mismatch")
    for filename in archives:
        check_bundle(Path(filename), tag[1:], node)
