"""Audit workspace hygiene and, optionally, the built web landing budget."""

import argparse
import ast
import fnmatch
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
SOFT_BUNDLE_BUDGET = 60 * 1024
HARD_BUNDLE_BUDGET = 75 * 1024
I18N = Path("packages/web-ui/src/i18n")
CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef\U00020000-\U000323af]")
SKIP = {".git", "node_modules", "dist", "bin", "obj", "__pycache__", ".venv"}
PRIVATE = re.compile(
    r"signal" r"[-_ ]?link|nappa" r"[-_ ]?bags|(?<!\d)40" r"90(?!\d)|tab" r"let|strata" r"[-_ ]?qwen"
    r"|\b[a-z]:[/\\]+users[/\\]+[^/\\\s]+|(?<![a-z0-9.-])/(?:users|home)/[^/\s]+"
    r"|\.gemini[/\\]+antigravity[/\\]+scratch[/\\]+", re.IGNORECASE
)
SECRET = re.compile(
    r"(?:nodes|ssh-nodes|notify|setup|secrets|stt|automations-secrets|bridge|tracker|channels|auth|\.?credentials|oauth_creds)\.json"
    r"|\.(?:claude|codex)(?:\.json)?|\.hyperade-private|\.env(?:\..*)?|state_.*\.sqlite.*|state\.db.*"
    r"|.*\.(?:token|key|pem|pfx|part)|\.hyperade-drop-.*\.(?:part\.meta|tmp)", re.I
)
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
    "notify": "hyperade_notify", "git-diff": "hyperade_git_diff", "git-ops": "hyperade_git_ops",
    "qr-svg": "hyperade_qr",
    "ephemeral-worker": "hyperade_ephemeral_worker",
    "state-store": "hyperade_state_store",
}
OPTIONAL_LOCAL_IMPORTS = {
    Path("packages/mesh-auth/hyperade_mesh_auth/ed25519.py"): {"cryptography"},
    Path("packages/notify/hyperade_notify/webpush.py"): {"cryptography"},
    Path("packages/mesh-auth/hyperade_mesh_auth/aead.py"): {"cryptography"},
}

RE_SENSITIVE_AGENT_STATE = re.compile(
    r"(?ix)(?:state_[a-z0-9_*.-]*\.sqlite[a-z0-9_-]*"
    r"|(?:\.claude[/\\]|\bclaude[/\\])?\.claude\.json"
    r"|\.codex(?:['\"]\s*/\s*['\"]|[/\\])[^\"'\s]*auth\.json)"
)
RE_AGENT_HOME = re.compile(
    r"(?x)(?:~[/\\]\.(?:claude|codex)\b"
    r"|Path\.home\(\)\s*/\s*['\"]\.?(?:claude|codex)"
    r"|expanduser\(\s*['\"]~[/\\]\.(?:claude|codex)"
    r"|['\"]\.(?:claude|codex)(?:[/\\][^'\"]*)?['\"])"
)
RE_DYNAMIC_INJECTION = re.compile(r"\b(?:LD_PRELOAD|DYLD_INSERT_LIBRARIES)\b")
RE_PATH_SHIM = re.compile(
    r"(?x)(?:export\s+PATH\s*=\s*[\"']?[^\"'\n]*:(?:\$PATH|\$\{PATH\})"
    r"|\$env:PATH\s*=\s*[\"']?[^\"'\n]*;\$env:PATH"
    r"|os\.environ(?:\.setdefault)?\s*\[\s*['\"]PATH['\"]\s*\]\s*="
    r"|os\.putenv\(\s*['\"]PATH['\"]"
    r"|\b(?:path_shim|shim_dir|install_shim)\b)"
)
RE_GIT_HOOK_PATH = re.compile(r"\.git[/\\]hooks(?:[/\\]|['\"]|$)")
RE_GIT_HOOK_WRITE_SHELL = re.compile(
    r"(?x)(?:>|>>|\btee\b|\bcp\b|\bmv\b|\bln\b|\bchmod\b|\binstall\b)[^\n]*\.git[/\\]hooks"
)
RE_DENYLIST_VAR = re.compile(
    r"(?i)^(?:_?)(?:DENY|BLOCK|FORBID|DISALLOW|EXCLUDE|RESTRICT|SENSITIVE|PROTECTED|UNSAFE|BANNED|IGNORE|PRIVATE|SECRET)"
)
RE_INLINE_ALLOW = re.compile(r"#\s*compliance-allow:\s*([A-Z0-9_]+)\s*\(([^)]+)\)")
ZI_WRITE_METHODS = {"write_text", "write_bytes", "mkdir", "touch", "symlink_to", "chmod", "replace", "rename"}
ZI_WRITE_MODES = {"w", "a", "x", "r+", "w+", "a+", "wb", "ab", "xb", "r+b", "w+b"}
ZI_SKIP_GLOBS = (
    "scripts/audit_compliance.py",
    "AGENTS.md",
    "README.md",
    "README.zh-CN.md",
    "*/README.md",
    "*/README.zh-CN.md",
    "docs/*.md",
    "docs/*/*.md",
    ".gitignore",
)
ZI_POLICY_AND_TEST_GLOBS = (
    "packages/artifact-sandbox/*",
    "packages/artifact-sandbox/*/*",
    "packages/artifact-sandbox/*/*/*",
    "packages/adapters/base/hyperade_adapter_base/workspaces.py",
    "packages/git-diff/tests/test_git_diff.py",
    "packages/git-ops/tests/test_worktree.py",
    "packages/node-agent/tests/test_node_agent.py",
    "packages/ops-dx/tests/test_compliance.py",
    "packages/protocol/fixtures/worktree_runtime.json",
    ".github/workflows/release.yml",
    "scripts/package-win.ps1",
)
# Narrow read-only allowlist for official CLI discovery and existing workspace/session projection;
# writes and auth/state files remain unconditionally blocked.
ZI_LEGACY_READONLY_HOME = {
    "packages/adapters/base/hyperade_adapter_base/discovery.py": (".claude/local",),
    "packages/adapters/claude-code/hyperade_adapter_claude_code/__init__.py": (".claude/projects",),
    "packages/adapters/codex/hyperade_adapter_codex/adapter.py": (".codex", ".codex-global-state.json"),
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
    ui_source = path.is_relative_to(I18N.parent) and path.suffix.lower() in {".ts", ".tsx"}
    for i, line in enumerate(text.splitlines(), 1):
        if ui_source and not path.is_relative_to(I18N) and CJK.search(line):
            findings.append(f"{path}:{i}: hardcoded CJK outside i18n")
        if PRIVATE.search(line):
            findings.append(f"{path}:{i}: forbidden legacy/private reference")
        if FORBIDDEN_WORD.search(line):
            findings.append(f"{path}:{i}: forbidden product name")
    web_ui = path.parts[:3] == ("packages", "web-ui", "src") and path.suffix.lower() in {".css", ".ts", ".tsx"}
    module_ui = (
        len(path.parts) >= 4 and path.parts[0] == "modules" and path.parts[2] == "ui"
        and path.suffix.lower() in {".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".html", ".htm"}
    )
    if not (web_ui or module_ui):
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


def check_dictionaries(sources, findings):
    # Dictionaries are flat JSON objects exported as TypeScript modules.
    names = ("shell", "board", "mesh", "shared", "commander", "drop", "settings", "modals", "room")
    scopes = {I18N, *(I18N / name for name in names)}
    for scope in sorted(scopes | {path.parent for path in sources}):
        pair = []
        for locale in ("en", "zh-CN"):
            path = scope / f"{locale}.ts"
            source = sources.get(path, "")
            match = re.fullmatch(r"\s*export default (\{.*\});?\s*", source, re.S)
            if not match:
                findings.append(f"{path}: missing or invalid i18n dictionary")
                continue
            try:
                rows = json.loads(match[1], object_pairs_hook=list)
            except json.JSONDecodeError as exc:
                findings.append(f"{path}: invalid i18n dictionary: {exc}")
                continue
            messages = dict(rows)
            if not messages or len(messages) != len(rows) or not all(isinstance(v, str) for v in messages.values()):
                findings.append(f"{path}: expected unique i18n keys with string values")
                continue
            pair.append({key: sorted(re.findall(r"\{(\w+)\}", value)) for key, value in messages.items()})
        if len(pair) == 2:
            en, zh = pair
            for key in sorted(en.keys() ^ zh.keys()):
                findings.append(f"{scope}: i18n key mismatch: {key}")
            for key in sorted(en.keys() & zh.keys()):
                if en[key] != zh[key]:
                    findings.append(f"{scope}: i18n placeholder mismatch: {key} {en[key]} != {zh[key]}")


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
            if own == "hyperade_git_ops" and top == "hyperade_git_diff":
                continue
            if top in optional_allowed and node not in top_level_nodes:
                continue
            findings.append(f"{path}:{node.lineno}: non-standalone import: {name}")


def _zi_match(rel: str, patterns: tuple[str, ...]) -> bool:
    if any(fnmatch.fnmatch(rel, pat) for pat in patterns):
        return True
    if patterns is ZI_SKIP_GLOBS and rel.endswith(("/README.md", "/README.zh-CN.md")):
        return True
    if patterns is ZI_SKIP_GLOBS and rel.startswith("docs/") and rel.endswith(".md"):
        return True
    return False


def _zi_has_allow(lines: list[str], lineno: int, rule_id: str) -> bool:
    if 1 <= lineno <= len(lines):
        match = RE_INLINE_ALLOW.search(lines[lineno - 1])
        return bool(match and match.group(1) == rule_id)
    return False


class _ZeroIntrusionVisitor(ast.NodeVisitor):
    def __init__(self, rel: str, policy_mode: bool):
        self.rel = rel
        self.policy_mode = policy_mode
        self.hits: list[tuple[str, int, str]] = []
        self._in_denylist = False

    def _add(self, rule_id: str, node: ast.AST, msg: str):
        self.hits.append((rule_id, getattr(node, "lineno", 1), msg))

    def _legacy_readonly(self, expr: str) -> bool:
        tokens = ZI_LEGACY_READONLY_HOME.get(self.rel)
        if not tokens or RE_SENSITIVE_AGENT_STATE.search(expr):
            return False
        return any(tok in expr for tok in tokens)

    def visit_Assign(self, node: ast.Assign):
        for target in node.targets:
            target_src = ast.unparse(target)
            if isinstance(target, ast.Subscript) and "environ" in target_src:
                if RE_DYNAMIC_INJECTION.search(target_src):
                    self._add("ZI_DYLIB_INJECT", node, f"forbidden dynamic-linker env injection: {target_src}")
                elif re.search(r"['\"]PATH['\"]", target_src):
                    self._add("ZI_PATH_SHIM", node, f"forbidden runtime PATH shim mutation: {target_src}")
        is_deny = self.policy_mode and all(
            isinstance(t, ast.Name) and RE_DENYLIST_VAR.match(t.id) for t in node.targets
        )
        prev = self._in_denylist
        self._in_denylist = is_deny
        self.generic_visit(node)
        self._in_denylist = prev

    def visit_BinOp(self, node: ast.BinOp):
        if isinstance(node.op, ast.Div) and not self._in_denylist:
            expr = ast.unparse(node)
            if RE_SENSITIVE_AGENT_STATE.search(expr):
                self._add("ZI_SENSITIVE_STATE", node, f"forbidden host agent state/auth path: {expr}")
            elif RE_AGENT_HOME.search(expr) and not self.policy_mode and not self._legacy_readonly(expr):
                self._add("ZI_AGENT_HOME", node, f"forbidden host agent home path: {expr}")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        call_src = ast.unparse(node)
        func_name = (
            node.func.attr if isinstance(node.func, ast.Attribute)
            else node.func.id if isinstance(node.func, ast.Name) else ""
        )
        if RE_SENSITIVE_AGENT_STATE.search(call_src) and not self._in_denylist:
            if not self.policy_mode or func_name in {"connect", "open", "read_text", "read_bytes", "Path"}:
                self._add("ZI_SENSITIVE_STATE", node, f"forbidden host agent state/auth access: {call_src}")
        is_write = func_name in ZI_WRITE_METHODS or (
            func_name == "open" and any(
                isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in ZI_WRITE_MODES
                for arg in list(node.args[1:2]) + [kw.value for kw in node.keywords if kw.arg == "mode"]
            )
        )
        if is_write:
            if RE_GIT_HOOK_PATH.search(call_src) or (".git" in call_src and "hooks" in call_src):
                self._add("ZI_GIT_HOOK_WRITE", node, f"forbidden .git/hooks write: {call_src}")
            if RE_AGENT_HOME.search(call_src):
                self._add("ZI_AGENT_HOME_WRITE", node, f"forbidden host agent home write: {call_src}")
        if func_name in {"putenv", "update", "setdefault"} or any(kw.arg == "env" for kw in node.keywords):
            if RE_DYNAMIC_INJECTION.search(call_src):
                self._add("ZI_DYLIB_INJECT", node, f"forbidden dynamic-linker env injection: {call_src}")
            if func_name in {"putenv", "setdefault"} and re.search(r"['\"]PATH['\"]", call_src):
                self._add("ZI_PATH_SHIM", node, f"forbidden PATH mutation via {func_name}")
        if func_name == "expanduser" and RE_AGENT_HOME.search(call_src) and not self.policy_mode:
            if not self._legacy_readonly(call_src):
                self._add("ZI_AGENT_HOME", node, f"forbidden host agent home expansion: {call_src}")
        self.generic_visit(node)


def check_zero_intrusion(path: Path, text: str, findings: list[str]):
    rel = path.as_posix()
    if _zi_match(rel, ZI_SKIP_GLOBS):
        return
    policy_mode = _zi_match(rel, ZI_POLICY_AND_TEST_GLOBS)
    lines = text.splitlines()
    hits: list[tuple[str, int, str]] = []
    if path.suffix.lower() == ".py":
        try:
            visitor = _ZeroIntrusionVisitor(rel, policy_mode=policy_mode)
            visitor.visit(ast.parse(text, filename=rel))
            hits.extend(visitor.hits)
        except SyntaxError:
            pass
    if not policy_mode:
        legacy_tokens = ZI_LEGACY_READONLY_HOME.get(rel, ())
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith(("#", "//")):
                continue
            if RE_SENSITIVE_AGENT_STATE.search(line):
                hits.append(("ZI_SENSITIVE_STATE", lineno, f"forbidden host agent state/auth reference: {stripped}"))
            elif RE_AGENT_HOME.search(line) and not (legacy_tokens and any(tok in line for tok in legacy_tokens)):
                hits.append(("ZI_AGENT_HOME", lineno, f"forbidden host agent home reference: {stripped}"))
            if RE_DYNAMIC_INJECTION.search(line):
                hits.append(("ZI_DYLIB_INJECT", lineno, f"forbidden dynamic-linker injection variable: {stripped}"))
            if RE_PATH_SHIM.search(line):
                hits.append(("ZI_PATH_SHIM", lineno, f"forbidden PATH shim mutation: {stripped}"))
            if RE_GIT_HOOK_WRITE_SHELL.search(line) or (path.suffix.lower() != ".py" and RE_GIT_HOOK_PATH.search(line)):
                hits.append(("ZI_GIT_HOOK_WRITE", lineno, f"forbidden .git/hooks manipulation: {stripped}"))
    seen: set[tuple[str, int]] = set()
    for rule_id, lineno, msg in hits:
        if policy_mode and _zi_has_allow(lines, lineno, rule_id):
            continue
        if (rule_id, lineno) in seen:
            continue
        seen.add((rule_id, lineno))
        findings.append(f"{rel}:{lineno}: [{rule_id}] {msg}")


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
    index = dist / "index.html"
    try:
        index.lstat()
    except FileNotFoundError:
        raise ValueError("packages/web-ui/dist/index.html not built") from None

    def require_safe(target):
        rel = target.relative_to(ROOT)
        if (_is_secret_parts(rel.parts) or _is_linked(target, len(rel.parts))
                or not target.is_file() or _is_secret_disk(target)):
            findings.append(f"{rel}: forbidden secret/runtime or linked file in bundle")
            return False
        return True

    if not require_safe(index):
        return
    parser = EntryAssets()
    parser.feed(index.read_text(encoding="utf-8-sig"))
    parser.close()
    paths, raw_paths = set(), []
    for ref in parser.refs:
        url = urlsplit(ref or "")
        if not url.path or url.netloc or url.scheme:
            raise ValueError(f"non-local or empty bundle entry: {ref!r}")
        rel_ref = Path(unquote(url.path).lstrip("/"))
        if rel_ref.is_absolute() or ".." in rel_ref.parts:
            raise ValueError(f"invalid bundle entry: {ref!r}")
        raw = dist / rel_ref
        raw_paths.append(raw)
        path = raw.resolve()
        if not path.is_relative_to(dist.resolve()) or path.suffix.lower() not in {".js", ".mjs", ".css"}:
            raise ValueError(f"invalid bundle entry: {ref!r}")
        paths.add(path)
    if not any(p.suffix == ".css" for p in paths) or not any(p.suffix in {".js", ".mjs"} for p in paths):
        raise ValueError("built index must reference both entry JS and CSS")
    manifest_path = dist / ".vite/manifest.json"
    if not require_safe(manifest_path):
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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
                rel_ref = Path(ref)
                if rel_ref.is_absolute() or ".." in rel_ref.parts:
                    raise ValueError(f"invalid route asset: {ref}")
                raw = dist / rel_ref
                raw_paths.append(raw)
                path = raw.resolve()
                if not path.is_relative_to(dist.resolve()) or path.suffix not in {".js", ".mjs", ".css"}:
                    raise ValueError(f"invalid route asset: {ref}")
                assets.add(path)
            pending.extend(chunk.get("imports", []))
        return assets

    entry = paths | assets_for("index.html")
    default = entry | assets_for(route_key("TopologyView"))
    graph = assets_for(route_key("meshGraph"))
    layouts = [
        ("Entry-only", entry),
        ("Entry+Default-route (TopologyView)", default),
    ]
    for locale in ("en", "zh-CN"):
        shell = default | assets_for(f"src/i18n/shell/{locale}.ts")
        if locale == "zh-CN":
            shell |= assets_for("src/i18n/zh-CN.ts")
        mesh = shell | graph | assets_for(f"src/i18n/mesh/{locale}.ts")
        layouts.extend([
            (f"{locale} DesktopBoard", shell | assets_for(route_key("DesktopBoard"), f"src/i18n/board/{locale}.ts")),
            (f"{locale} MobileHome + meshGraph", mesh | assets_for(route_key("MobileHome"))),
            (f"{locale} DesktopCloud + meshGraph", mesh | assets_for(route_key("DesktopCloud"))),
        ])
    for disk in sorted(dist.rglob("*")):
        rel = disk.relative_to(ROOT)
        if _is_secret_parts(rel.parts):
            findings.append(f"{rel}: forbidden secret/runtime file in bundle")
            continue
        if _is_linked(disk, len(rel.parts)) or not disk.is_file():
            continue
        if _is_secret_disk(disk):
            findings.append(f"{rel}: forbidden secret/runtime file in bundle")
            continue
        if disk.suffix.lower() in {".html", ".js", ".mjs", ".css", ".json", ".svg", ".webmanifest", ".md", ".txt"}:
            check_text(rel, disk.read_text(encoding="utf-8-sig"), findings)
    all_assets = sorted(set().union(*(assets for _, assets in layouts)))
    if any(not require_safe(p) for p in dict.fromkeys((*raw_paths, *all_assets))):
        return
    sizes = {p: len(gzip.compress(p.read_bytes(), compresslevel=6, mtime=0)) for p in all_assets}
    for label, assets in layouts:
        size = sum(sizes[p] for p in assets)
        print(f"{label} JS + CSS (gzip): {size:,} bytes; soft target < {SOFT_BUNDLE_BUDGET:,} bytes; "
              f"hard budget < {HARD_BUNDLE_BUDGET:,} bytes.")
        print("  " + ", ".join(f"{p.name}: {sizes[p]:,}" for p in sorted(assets)))
        bundle = f"packages/web-ui/dist/index.html: {label} bundle ({size:,} bytes)"
        if size >= HARD_BUNDLE_BUDGET:
            findings.append(f"{bundle} must be < {HARD_BUNDLE_BUDGET:,} gzip bytes")
        elif size >= SOFT_BUNDLE_BUDGET:
            print(f"WARN: {bundle} exceeds {SOFT_BUNDLE_BUDGET:,} soft target "
                  f"(hard budget < {HARD_BUNDLE_BUDGET:,} gzip bytes)")


def _is_secret_parts(parts):
    return any(SECRET.fullmatch(part.rstrip(" .")) for part in parts)


def _is_linked(disk, depth):
    try:
        return any(indirect(p) for p in reversed([disk, *disk.parents[:max(depth - 1, 0)]]))
    except FileNotFoundError:
        return True  # A tracked file may be deleted in the worktree.


def _is_secret_disk(disk):
    # Git or directory walks may name a Windows entry through a DOS alias. Check the
    # expanded repository-relative spelling before opening its bytes.
    return os.name == "nt" and _is_secret_parts(disk.resolve(strict=True).relative_to(ROOT).parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-bundle", action="store_true")
    args = parser.parse_args()
    findings = []
    dictionaries = {}
    try:
        tracked = git_files("--cached")
        paths = tracked | git_files("--others", "--exclude-standard")
        assets = {p for p in paths if ASSET.fullmatch(p.name)} | set(copyright_assets())
        findings.extend(f"{p}: forbidden wallpaper/logo asset" for p in sorted(assets))
        metadata = Path("pyproject.toml")
        for path in sorted(paths | {metadata}):
            if _is_secret_parts(path.parts):
                if path in tracked:
                    findings.append(f"{path}: tracked secret/runtime path")
                continue
            if any(part.lower() in SKIP for part in path.parts) or path.suffix.lower() == ".webp":
                continue
            if PRIVATE.search(path.as_posix()):
                findings.append(f"{path}: forbidden legacy/private filename")
            disk = ROOT / path
            if not _is_linked(disk, len(path.parts)) and disk.is_file():
                if _is_secret_disk(disk):
                    if path in tracked:
                        findings.append(f"{path}: tracked secret/runtime path")
                    continue
                raw = disk.read_bytes()
                encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                if encoding == "utf-16" or b"\0" not in raw:
                    code = raw.decode(encoding, errors="replace")
                    if path.is_relative_to(I18N) and path.name in {"en.ts", "zh-CN.ts"}:
                        dictionaries[path] = code
                    check_text(path, code, findings)
                    check_dependencies(path, code, findings)
                    check_zero_intrusion(path, code, findings)
                    continue
            if path == metadata:
                findings.append("pyproject.toml: missing or unreadable project metadata")
        check_dictionaries(dictionaries, findings)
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
