"""Audit workspace hygiene and, optionally, the built web landing budget."""

import argparse
import ast
import gzip
import json
import os
import re
import stat
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", "node_modules", "dist", "bin", "obj", "__pycache__", ".venv"}
PRIVATE = re.compile(
    r"signal" r"[-_ ]?link|nappa" r"[-_ ]?bags|(?<!\d)40" r"90(?!\d)|tab" r"let|strata" r"[-_ ]?qwen"
    r"|\b[a-z]:[/\\]+users[/\\]+[^/\\\s]+|(?<![a-z0-9.-])/(?:users|home)/[^/\s]+"
    r"|\.gemini[/\\]+antigravity[/\\]+scratch[/\\]+", re.IGNORECASE
)
SECRET = re.compile(r"(?:nodes|notify|setup)\.json|\.hyperade-private|\.env(?:\..*)?|state_5\.sqlite.*|.*\.(?:token|key|pem|pfx|part)", re.I)
FORBIDDEN_WORD = re.compile(r"\bul" r"tra\b|rog" r"eyeicon", re.I)
ASSET = re.compile(r"anon-.*\.webp|gemini\.svg", re.I)
ACCENT = re.compile(
    r"\b(?:border-(?:left|inline-start)(?:-(?:width|color|style))?|"
    r"border(?:Left|InlineStart)(?:Width|Color|Style)?)['\"]?\s*:"
    r"|\bborder-l(?:-[\w\[\]-]+)?(?=[\s'\";])"
    r"|\bbox-shadow\s*:[^;{}]*\binset\s+[1-9]\d*px\s+0(?:px)?\s+0(?:px)?\b"
    r"|\b(?:left[-_ ]accent(?:[-_ ]bar)?|accent[-_ ](?:bar|left|rail)|accentBar)\b", re.I
)
WAVE1 = {
    "protocol": "hyperade_protocol", "loopback-auth": "hyperade_loopback_auth",
    "mesh-auth": "hyperade_mesh_auth", "drop-v2": "hyperade_drop",
    "artifact-sandbox": "hyperade_artifact_sandbox",
    "notify": "hyperade_notify", "git-diff": "hyperade_git_diff",
    "qr-svg": "hyperade_qr",
    "ephemeral-worker": "hyperade_ephemeral_worker",
}
OPTIONAL_LOCAL_IMPORTS = {
    Path("packages/mesh-auth/hyperade_mesh_auth/ed25519.py"): {"cryptography"},
}


def git_files(*args):
    raw = subprocess.check_output(["git", "ls-files", "-z", *args], cwd=ROOT)
    return {Path(os.fsdecode(name)) for name in raw.split(b"\0") if name}


def indirect(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400


def copyright_assets():
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d.lower() != ".git" and not indirect(Path(folder) / d)]
        yield from ((Path(folder) / name).relative_to(ROOT) for name in files if ASSET.fullmatch(name))


def check_text(path, text, findings):
    for i, line in enumerate(text.splitlines(), 1):
        if PRIVATE.search(line):
            findings.append(f"{path}:{i}: forbidden legacy/private reference")
        if FORBIDDEN_WORD.search(line):
            findings.append(f"{path}:{i}: forbidden product name")
    if path.parts[:3] != ("packages", "web-ui", "src") or path.suffix.lower() not in {".css", ".ts", ".tsx"}:
        return
    code = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n") + " ", text, flags=re.S)
    hits = {code.count("\n", 0, m.start()) + 1 for m in ACCENT.finditer(code)}
    # Also catch a narrow, colored overlay pinned to the left without a border.
    for block in re.finditer(r"\{([^{}]*)\}", code):
        if all(re.search(pattern, block[1], re.I) for pattern in (
            r"\bposition\s*:\s*['\"]?(?:absolute|fixed)\b",
            r"\b(?:left|inset-?inline-?start)\s*:\s*['\"]?0(?:px|rem)?['\"]?(?=\s*(?:[,;!]|$))",
            r"\b(?:width|inline-?size)\s*:\s*['\"]?(?:[1-8](?:\.\d+)?(?:px)?|0?\.\d+rem)['\"]?(?=\s*(?:[,;!]|$))",
            r"\bbackground(?:-?color)?\s*:",
        )):
            hits.add(code.count("\n", 0, block.start(1)) + 1)
    findings.extend(f"{path}:{line}: left accent border/bar" for line in sorted(hits))


def check_dependencies(path, text, findings):
    if path == Path("pyproject.toml"):
        project = re.search(r"(?ms)^\s*\[project\][^\S\n]*(?:#[^\n]*)?\n(.*?)(?=^\s*\[|\Z)", text)
        entries = re.findall(r"(?m)^\s*dependencies\s*=([^\n#]*)", project[1]) if project else []
        if len(entries) != 1 or not re.fullmatch(r"\s*\[\s*\]\s*", entries[0]):
            findings.append(f"{path}: [project] must explicitly set dependencies = []")
    own = WAVE1.get(path.parts[1]) if len(path.parts) >= 3 and path.parts[0] == "packages" else None
    if not own or path.suffix != ".py":
        return
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        findings.append(f"{path}:{exc.lineno}: cannot parse Python: {exc.msg}")
        return
    optional_allowed = OPTIONAL_LOCAL_IMPORTS.get(path, set())
    top_level_nodes = set(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            imports = [node.module]
        elif isinstance(node, ast.Call) and (
            getattr(node.func, "id", None) in {"__import__", "import_module"}
            or getattr(node.func, "attr", None) == "import_module"
        ):
            arg = node.args[0] if node.args else None
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                findings.append(f"{path}:{node.lineno}: non-literal dynamic import cannot be audited")
                continue
            imports = [] if arg.value.startswith(".") else [arg.value]
        else:
            continue
        for name in imports:
            top = name.split(".", 1)[0]
            if top == own or top in sys.stdlib_module_names:
                continue
            if top in optional_allowed and node not in top_level_nodes:
                continue
            findings.append(f"{path}:{node.lineno}: non-standalone import: {name}")


class EntryAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        rel = set((attrs.get("rel") or "").lower().split())
        if tag == "script" and "src" in attrs:
            self.refs.add(attrs["src"])
        if tag == "link" and ({"stylesheet", "modulepreload"} & rel
                              or "preload" in rel and attrs.get("as") in {"script", "style"}):
            self.refs.add(attrs.get("href"))


def check_bundle(findings):
    dist = ROOT / "packages/web-ui/dist"
    if not (dist / "index.html").is_file():
        raise ValueError("packages/web-ui/dist/index.html not built")
    parser = EntryAssets()
    parser.feed((dist / "index.html").read_text(encoding="utf-8-sig"))
    parser.close()
    paths = set()
    for ref in parser.refs:
        url = urlsplit(ref or "")
        if not url.path or url.netloc or url.scheme:
            raise ValueError(f"non-local or empty bundle entry: {ref!r}")
        path = (dist / unquote(url.path).lstrip("/")).resolve()
        if not path.is_relative_to(dist.resolve()) or path.suffix.lower() not in {".js", ".mjs", ".css"}:
            raise ValueError(f"invalid bundle entry: {ref!r}")
        paths.add(path)
    if not any(p.suffix == ".css" for p in paths) or not any(p.suffix in {".js", ".mjs"} for p in paths):
        raise ValueError("built index must reference both entry JS and CSS")
    manifest = json.loads((dist / ".vite/manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not all(isinstance(c, dict) for c in manifest.values()):
        raise ValueError("invalid Vite manifest")

    def route_key(name):
        # Shared Rollup chunks such as _meshGraph-<hash>.js have no stable source key.
        keys = [key for key, chunk in manifest.items()
                if chunk.get("name") == name or Path(key).stem == name]
        if len(keys) != 1 or not Path(manifest[keys[0]].get("file", "")).match(name + "*.js"):
            raise ValueError(f"missing or invalid {name} build assets")
        return keys[0]

    def assets_for(*roots):
        # Follow static imports only. Dynamic entries are selected per layout below.
        assets, visited, pending = set(), set(), list(roots)
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            chunk = manifest.get(key)
            if not chunk or not chunk.get("file"):
                raise ValueError(f"missing build chunk: {key}")
            for ref in [chunk["file"], *chunk.get("css", [])]:
                path = (dist / ref).resolve()
                if not path.is_relative_to(dist.resolve()) or path.suffix not in {".js", ".mjs", ".css"}:
                    raise ValueError(f"invalid route asset: {ref}")
                assets.add(path)
            pending.extend(chunk.get("imports", []))
        return assets

    entry = paths | assets_for("index.html")
    default = entry | assets_for(route_key("TopologyView"))
    graph = assets_for(route_key("meshGraph"))
    layouts = (
        ("Entry-only", entry),
        ("Entry+Default-route (TopologyView)", default),
        ("Mobile topology (Entry + TopologyView + MobileHome + meshGraph)",
         default | graph | assets_for(route_key("MobileHome"))),
        ("Desktop cloud (Entry + TopologyView + DesktopCloud + meshGraph)",
         default | graph | assets_for(route_key("DesktopCloud"))),
    )
    for disk in sorted(dist.rglob("*")):
        if disk.is_file() and disk.suffix in {".html", ".js", ".mjs", ".css", ".json", ".svg", ".webmanifest", ".md", ".txt"}:
            check_text(disk.relative_to(ROOT), disk.read_text(encoding="utf-8-sig"), findings)
    sizes = {p: len(gzip.compress(p.read_bytes(), compresslevel=6, mtime=0))
             for p in set().union(*(assets for _, assets in layouts))}
    for label, assets in layouts:
        size = sum(sizes[p] for p in assets)
        print(f"{label} JS + CSS (gzip): {size:,} bytes; must be < 61,440.")
        print("  " + ", ".join(f"{p.name}: {sizes[p]:,}" for p in sorted(assets)))
        if size >= 60 * 1024:
            findings.append(f"packages/web-ui/dist/index.html: {label} bundle exceeds gzip budget")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-bundle", action="store_true")
    args = parser.parse_args()
    findings = []
    try:
        tracked = git_files("--cached")
        paths = tracked | git_files("--others", "--exclude-standard")
        assets = {p for p in paths if ASSET.fullmatch(p.name)} | set(copyright_assets())
        findings.extend(f"{p}: forbidden wallpaper/logo asset" for p in sorted(assets))
        metadata = Path("pyproject.toml")
        for path in sorted(paths | {metadata}):
            if any(SECRET.fullmatch(part) for part in path.parts):
                if path in tracked:
                    findings.append(f"{path}: tracked secret/runtime path")
                continue
            if any(part.lower() in SKIP for part in path.parts) or path.suffix.lower() == ".webp":
                continue
            if PRIVATE.search(path.as_posix()):
                findings.append(f"{path}: forbidden legacy/private filename")
            disk = ROOT / path
            try:
                linked = any(indirect(p) for p in reversed([disk, *disk.parents[:len(path.parts) - 1]]))
            except FileNotFoundError:
                linked = True  # A tracked file may be deleted in the worktree.
            if not linked and disk.is_file():
                raw = disk.read_bytes()
                encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                if encoding == "utf-16" or b"\0" not in raw:
                    code = raw.decode(encoding, errors="replace")
                    check_text(path, code, findings)
                    check_dependencies(path, code, findings)
                    continue
            if path == metadata:
                findings.append("pyproject.toml: missing or unreadable project metadata")
        if args.check_bundle:
            check_bundle(findings)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        findings.append(f"audit could not complete: {exc}")
    if findings:
        print(f"Compliance: {len(findings)} finding(s)", file=sys.stderr)
        for item in findings:
            print(f"  {item}", file=sys.stderr)
    else:
        print("Compliance: clean")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
