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
SKIP = {".git", "node_modules", "dist", "bin", "obj", "__pycache__", ".venv"}
PRIVATE = re.compile(
    r"signal" r"[-_ ]?link|nappa" r"[-_ ]?bags|(?<!\d)40" r"90(?!\d)|tab" r"let|strata" r"[-_ ]?qwen"
    r"|\b[a-z]:[/\\]+users[/\\]+[^/\\\s]+|(?<![a-z0-9.-])/(?:users|home)/[^/\s]+"
    r"|\.gemini[/\\]+antigravity[/\\]+scratch[/\\]+", re.IGNORECASE
)
SECRET = re.compile(r"(?:nodes|notify|setup)\.json|\.hyperade-private|\.env(?:\..*)?|state_5\.sqlite.*|.*\.(?:token|key|pem|pfx|part)", re.I)
FORBIDDEN_WORD = re.compile(r"\bul" r"tra\b|rog" r"eyeicon", re.I)
ASSET = re.compile(r"anon-.*\.webp|gemini\.svg", re.I)
CJK = re.compile(r"[\u4e00-\u9fff]")
WEB = Path("packages/web-ui")
I18N = WEB / "src/i18n"
WEB_SHELL = {WEB / "index.html", WEB / "public/manifest.webmanifest", WEB / "manifest.webmanifest"}
SCOPED_DICT = re.compile(r"[a-z][a-z0-9-]*\.(?:en|zh-CN)\.ts")
QUOTED = r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*')"""
PLACEHOLDER = re.compile(r"\{(\w+)\}", re.ASCII)
DICT_ENTRY = re.compile(rf"\s*(['\"])([\w.-]+)\1\s*:\s*({QUOTED})\s*,?\s*")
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
}
OPTIONAL_LOCAL_IMPORTS = {
    Path("packages/mesh-auth/hyperade_mesh_auth/ed25519.py"): {"cryptography"},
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
    "packages/git-ops/hyperade_git_ops/runner.py",
    "packages/git-ops/tests/test_worktree.py",
    "packages/node-agent/tests/test_node_agent.py",
    "packages/ops-dx/tests/test_compliance.py",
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


def dictionary_path(path):
    return (
        path.parent == I18N and path.name in {"en.ts", "zh-CN.ts"}
        or path.parent == I18N / "scopes" and SCOPED_DICT.fullmatch(path.name) is not None
    )


def without_web_comments(path, text):
    # Recognize quoted tokens before comments so URLs and comment-like text in
    # UI strings remain subject to the check. Preserve source line numbers.
    comments = r"<!--.*?-->" if path.suffix in {".html", ".svg"} else r"/\*.*?\*/"
    quotes = QUOTED
    if path.suffix in {".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs"}:
        comments += r"|//[^\r\n]*"
        quotes += r"|`(?:\\.|[^`\\])*`"
    tokens = re.compile(rf"(?P<literal>{quotes})|(?P<comment>{comments})", re.S)
    return tokens.sub(lambda m: "\n" * m[0].count("\n") + " " if m["comment"] else m[0], text)


def check_web_cjk(path, text, findings):
    if path not in WEB_SHELL and (WEB / "src") not in path.parents:
        return
    if dictionary_path(path) and path.name.endswith("zh-CN.ts"):
        return
    code = without_web_comments(path, text)
    if path == I18N / "en.ts":
        # Only the exact opt-in language name, not a phrase containing it.
        code = re.sub(r"""(?m)^(\s*['"]settings\.languageZhCN['"]\s*:\s*)(['"])\u7b80\u4f53\u4e2d\u6587\2(?=\s*,?\s*$)""",
                      r"\1''", code)
    for i, line in enumerate(code.splitlines(), 1):
        if CJK.search(line):
            findings.append(f"{path}:{i}: CJK text outside the Chinese dictionaries")


def read_dictionary(path, code, findings):
    code = without_web_comments(path, code)
    body = re.search(r"(?ms)^\s*(?:export )?const (?:en|zhCN)\s*=\s*\{\s*\n(.*?)^\}", code)
    if not body:
        findings.append(f"{path}: expected a literal i18n dictionary")
        return {}
    entries = {}
    for offset, line in enumerate(body[1].splitlines(), code.count("\n", 0, body.start(1)) + 1):
        if not line.strip():
            continue
        entry = DICT_ENTRY.fullmatch(line)
        if not entry:
            findings.append(f"{path}:{offset}: expected a literal i18n key and message")
            continue
        _, key, value = entry.groups()
        if key in entries:
            findings.append(f"{path}:{offset}: duplicate i18n key {key}")
        try:
            message = json.loads(value) if value.startswith('"') else ast.literal_eval(value)
        except (ValueError, SyntaxError):
            findings.append(f"{path}:{offset}: invalid i18n message literal")
            continue
        entries[key] = set(PLACEHOLDER.findall(message))
    return entries


def check_i18n_parity(dictionaries, findings):
    scopes = {p.name.rsplit(".", 2)[0] for p in dictionaries if p.parent == I18N / "scopes"}
    pairs = [(I18N / "en.ts", I18N / "zh-CN.ts")]
    pairs.extend((I18N / "scopes" / f"{name}.en.ts", I18N / "scopes" / f"{name}.zh-CN.ts")
                 for name in sorted(scopes))
    for en, zh in pairs:
        if en not in dictionaries or zh not in dictionaries:
            findings.extend(f"{p}: missing i18n dictionary" for p in (en, zh) if p not in dictionaries)
            continue
        left, right = (read_dictionary(p, dictionaries[p], findings) for p in (en, zh))
        for p, missing in ((en, right.keys() - left.keys()), (zh, left.keys() - right.keys())):
            findings.extend(f"{p}: missing i18n key {key}" for key in sorted(missing))
        for key in sorted(left.keys() & right.keys()):
            if left[key] != right[key]:
                findings.append(f"{zh}: placeholder mismatch for {key}: "
                                f"en={sorted(left[key])}, zh-CN={sorted(right[key])}")


def check_text(path, text, findings):
    check_web_cjk(path, text, findings)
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
        dictionaries = {}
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
                    if dictionary_path(path):
                        dictionaries[path] = code
                    check_dependencies(path, code, findings)
                    check_zero_intrusion(path, code, findings)
                    continue
            if path == metadata:
                findings.append("pyproject.toml: missing or unreadable project metadata")
        check_i18n_parity(dictionaries, findings)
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
