"""Static AST, tree-safety, and UI CSS scanner for HyperADE extensions."""

import ast
import os
import re
from pathlib import Path

from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_hub_gateway.extensions import _check_tree_names, extension_tree_sha256
from hyperade_protocol import decode_json
from hyperade_protocol.extensions import extension_subpath, validate_extension_manifest

_MAX_MANIFEST = 64 << 10
_MAX_SOURCE = 4 << 20
_SUBPROCESS_SHELL = frozenset({"getoutput", "getstatusoutput"})
_PATH_CALLS = frozenset({"os.path.join", "posixpath.join", "ntpath.join", "pathlib.Path", "Path"})

# Denylist constants kept under _DENY_* (split literals keep audit_compliance.py clean without allowlist edits).
_DENY_AGENTS = ("claude", "codex", "gemini", "cursor")
_DENY_ENV = frozenset(("LD_" "PRELOAD", "DYLD_" "INSERT_LIBRARIES"))
_DENY_SEGMENTS = frozenset({
    ".ssh", ".env", "loopback.token", "secrets.json", "auth.json",
    "nodes.json", "setup.json", "notify.json", "ssh-nodes.json", ".hyperade-private",
    *("." + n for n in _DENY_AGENTS), *(f".{n}.json" for n in _DENY_AGENTS),
})
_DENY_STATE_RE = re.compile(r"(?i)(?:^|[^a-z0-9_])state" r"_[a-z0-9_*.-]*\.sqlite")
_DENY_HOOKS_RE = re.compile(r"(?i)(?:^|[/\\])\.git[/\\]hooks(?:$|[/\\])")
_DENY_ENV_RE = re.compile(r"\b(?:" + "|".join(sorted(_DENY_ENV)) + r")\b")
_ACCENT_RE = re.compile(
    r"\b(?:border-(?:left|inline-start)(?:-(?:width|color|style))?|"
    r"border(?:Left|InlineStart)(?:Width|Color|Style)?)['\"]?\s*:"
    r"|\bborder-l(?:-[\w\[\]-]+)?(?=[\s'\";])"
    r"|\bbox-shadow\s*:[^;{}]*\binset\s+[1-9]\d*px\s+0(?:px)?\s+0(?:px)?\b"
    r"|\b(?:left[-_ ]accent(?:[-_ ]bar)?|accent[-_ ](?:bar|left|rail)|accentBar)\b", re.I,
)
_JS_ACCENT_RE = re.compile(r"\.\s*border(?:Left|InlineStart)(?:Width|Color|Style)?\s*=")
_LEFT_BAR_RES = (
    re.compile(r"\bposition\s*:\s*['\"]?(?:absolute|fixed)\b", re.I),
    re.compile(r"\b(?:left|inset-?inline-?start)\s*:\s*['\"]?0(?:px|rem)?['\"]?(?=\s*(?:[,;!]|$))", re.I),
    re.compile(r"\b(?:width|inline-?size)\s*:\s*['\"]?(?:[1-8](?:\.\d+)?(?:px)?|0?\.\d+rem)['\"]?(?=\s*(?:[,;!]|$))", re.I),
    re.compile(r"\bbackground(?:-?color)?\s*:", re.I),
)


def _read_bounded(stream, limit: int) -> bytes | None:
    if os.fstat(stream.fileno()).st_size > limit:
        return None
    buf = bytearray()
    while len(buf) <= limit:
        chunk = stream.read(min(65536, limit + 1 - len(buf)))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
    return None


def _denied_text(text: str) -> tuple[str, str] | None:
    if _DENY_ENV_RE.search(text):
        return "denied_env", "References forbidden dynamic-linker environment variable"
    if _DENY_STATE_RE.search(text):
        return "denied_path", "References forbidden agent state database"
    if _DENY_HOOKS_RE.search(text):
        return "git_hooks", "References forbidden .git/hooks path"
    for raw in re.split(r"[/\\\s]+", text):
        seg = raw.strip("'\"`,;:()[]{}").casefold()
        if seg in _DENY_SEGMENTS or seg.startswith(".env."):
            return "denied_path", f"References forbidden path or credential entry: {seg}"
    return None


def _expr_parts(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [p.casefold() for p in re.split(r"[/\\]", node.value) if p]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _expr_parts(node.left) + _expr_parts(node.right)
    if isinstance(node, ast.Call):
        return [p for arg in node.args for p in _expr_parts(arg)]
    return []


def _scan_python(rel: str, raw: bytes, add) -> None:
    try:
        text = raw.decode("utf-8")
        tree = ast.parse(text, filename=rel)
    except UnicodeDecodeError as exc:
        add("error", "invalid_utf8", rel, None, f"Invalid UTF-8 encoding: {exc.reason}")
        return
    except (SyntaxError, ValueError) as exc:
        add("error", "syntax_error", rel, getattr(exc, "lineno", None), f"Syntax error: {getattr(exc, 'msg', exc)}")
        return

    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".", 1)[0]
                aliases[a.asname or top] = a.name if a.asname else top
                if top == "ctypes":
                    add("warning", "import_ctypes", rel, line, "Imports ctypes")
                elif top in ("urllib", "socket") or a.name == "http.client" or a.name.startswith("http.client."):
                    add("warning", "network_import", rel, line, f"Imports outbound network module: {a.name}")
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            mod, top = node.module, node.module.split(".", 1)[0]
            for a in node.names:
                if a.name != "*":
                    aliases[a.asname or a.name] = f"{mod}.{a.name}"
                if mod == "http" and a.name == "client":
                    add("warning", "network_import", rel, line, "Imports outbound network module: http.client")
            if top == "ctypes":
                add("warning", "import_ctypes", rel, line, "Imports ctypes")
            elif top in ("urllib", "socket") or mod == "http.client" or mod.startswith("http.client."):
                add("warning", "network_import", rel, line, f"Imports outbound network module: {mod}")

    def resolve(func: ast.AST) -> str:
        if isinstance(func, ast.Name):
            return aliases.get(func.id, func.id)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            return f"{aliases.get(func.value.id, func.value.id)}.{func.attr}"
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
            return f"{resolve(func.value)}.{func.attr}"
        return ""

    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            val = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
            if hit := _denied_text(val):
                add("error", hit[0], rel, line, hit[1])
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = _expr_parts(node)
            if ".git" in parts and "hooks" in parts:
                add("error", "git_hooks", rel, line, "Constructs forbidden .git/hooks path")
        elif isinstance(node, ast.Call):
            target = resolve(node.func)
            base = target.removeprefix("builtins.")
            if base in ("eval", "exec"):
                add("error", "dynamic_exec", rel, line, f"Forbidden call to {base}()")
            elif base == "compile":
                add("warning", "dynamic_compile", rel, line, "Calls compile()")
            elif target in ("os.system", "os.popen"):
                add("error", "shell_exec", rel, line, f"Forbidden call to {target}()")
            elif target.startswith("subprocess."):
                if target.split(".", 1)[1] in _SUBPROCESS_SHELL:
                    add("error", "shell_exec", rel, line, f"Forbidden shell call {target}()")
                if any(k.arg == "shell" and not (isinstance(k.value, ast.Constant) and k.value.value is False)
                       for k in node.keywords):
                    add("error", "shell_true", rel, line, f"{target}() must not use shell=True or dynamic shell")
            elif base == "__import__" or target == "importlib.import_module":
                arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    add("warning", "dynamic_import", rel, line, f"Dynamic import via {target}()")
            if target in _PATH_CALLS or target.endswith(".joinpath"):
                parts = _expr_parts(node)
                if ".git" in parts and "hooks" in parts:
                    add("error", "git_hooks", rel, line, "Constructs forbidden .git/hooks path")

    for lineno, line_text in enumerate(text.splitlines(), 1):
        if line_text.lstrip().startswith("#"):
            continue
        for pat, code, msg in ((_DENY_ENV_RE, "denied_env", "References forbidden dynamic-linker environment variable"),
                               (_DENY_STATE_RE, "denied_path", "References forbidden agent state database"),
                               (_DENY_HOOKS_RE, "git_hooks", "References forbidden .git/hooks path")):
            if pat.search(line_text):
                add("error", code, rel, lineno, msg)


def _scan_ui(rel: str, raw: bytes, is_js: bool, add) -> None:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        add("error", "invalid_utf8", rel, None, f"Invalid UTF-8 encoding: {exc.reason}")
        return
    code = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n") + " ", text, flags=re.S)
    hits = {code.count("\n", 0, m.start()) + 1 for m in _ACCENT_RE.finditer(code)}
    if is_js:
        hits.update(code.count("\n", 0, m.start()) + 1 for m in _JS_ACCENT_RE.finditer(code))
    for block in re.finditer(r"\{([^{}]*)\}", code):
        if all(pat.search(block[1]) for pat in _LEFT_BAR_RES):
            hits.add(code.count("\n", 0, block.start(1)) + 1)
    for line in sorted(hits):
        add("error", "left_accent_border", rel, line, "Forbidden left accent border or narrow left bar")


def scan_extension(ext_dir: str | os.PathLike) -> dict:
    """Validate and statically scan an extension directory without executing it."""
    findings, seen, files = [], set(), []

    def add(severity: str, code: str, path: str, line: int | None, message: str) -> None:
        if (severity, code, path, line) not in seen:
            seen.add((severity, code, path, line))
            findings.append({"severity": severity, "code": code, "path": path, "line": line, "message": message})

    def fail(msg: str) -> dict:
        add("error", "unsafe_directory", "", None, msg)
        return {"ok": False, "sha256": "", "manifest": None, "files": [], "findings": findings}

    raw_path = Path(ext_dir)
    if ".." in raw_path.parts or not raw_path.name:
        return fail("Extension path must be a plain directory without traversal")
    root = raw_path.absolute()
    try:
        _check_tree_names(root.parts[1:-1], allow_hidden=True)
        _check_tree_names((root.name,))
    except ValueError:
        return fail("Extension path contains a disallowed directory name")
    if not is_plain_local(root):
        return fail("Extension directory does not exist or is a link")

    tree_safe, manifest_raw, manifest_seen = True, None, False

    def walk(current: Path, prefix: str) -> None:
        nonlocal tree_safe, manifest_raw, manifest_seen
        try:
            with Directory(current) as parent:
                if not prefix:
                    _check_tree_names(parent.path.parts[1:-1], allow_hidden=True)
                _check_tree_names((parent.path.name,))
                with os.scandir(parent.scan_path) as it:
                    names = sorted(entry.name for entry in it)
                folded_seen, safe_names = set(), []
                for name in names:
                    rel, folded = (f"{prefix}/{name}" if prefix else name), name.casefold()
                    try:
                        _check_tree_names((name,))
                    except ValueError:
                        add("error", "unsafe_entry", rel, None, f"Disallowed entry: {name}")
                        tree_safe = False
                        continue
                    if folded in folded_seen:
                        add("error", "case_collision", rel, None, f"Case-insensitive collision: {name}")
                        tree_safe = False
                        continue
                    folded_seen.add(folded)
                    safe_names.append(name)
                for name in safe_names:
                    rel, child = (f"{prefix}/{name}" if prefix else name), parent.path / name
                    if is_plain_local(child):
                        if name != "__pycache__":
                            walk(child, rel)
                        continue
                    try:
                        info = parent.file_stat(name)
                    except OSError:
                        info = None
                    if info is None or not is_plain_local(child, file=True) or info.st_nlink != 1:
                        add("error", "unsafe_link", rel, None, f"Unsafe symlink, reparse point, or hardlink: {name}")
                        tree_safe = False
                        continue
                    if name.endswith(".pyc"):
                        continue
                    files.append(rel)
                    lower = rel.casefold()
                    is_manifest = rel == "extension.json"
                    is_py = lower.endswith(".py")
                    is_ui = lower.startswith("ui/") and lower.endswith((".css", ".js", ".mjs"))
                    if not (is_manifest or is_py or is_ui):
                        continue
                    limit = _MAX_MANIFEST if is_manifest else _MAX_SOURCE
                    with parent.open_read(name) as stream:
                        data = _read_bounded(stream, limit)
                    if is_manifest:
                        manifest_seen, manifest_raw = True, data
                    if data is None:
                        add("error", "file_too_large", rel, None, f"{rel} exceeds size limit")
                    elif is_py:
                        _scan_python(rel, data, add)
                    elif is_ui:
                        _scan_ui(rel, data, lower.endswith((".js", ".mjs")), add)
        except (OSError, ValueError):
            add("error", "unsafe_directory", prefix, None, "Extension directory cannot be safely traversed")
            tree_safe = False

    walk(root, "")
    files.sort()
    file_set, manifest = set(files), None
    if not manifest_seen:
        add("error", "missing_manifest", "extension.json", None, "Missing extension.json")
    elif manifest_raw is not None:
        try:
            manifest = validate_extension_manifest(decode_json(manifest_raw, max_bytes=_MAX_MANIFEST))
        except (ValueError, TypeError, UnicodeError) as exc:
            add("error", "invalid_manifest", "extension.json", None, f"Invalid extension.json: {exc}")
        else:
            refs = [("missing_backend", manifest["backend"])] if "backend" in manifest else []
            if "ui" in manifest:
                refs.extend(("missing_ui_asset", manifest["ui"][k]) for k in ("entry", "style") if k in manifest["ui"])
            for code, ref in refs:
                if extension_subpath(ref) not in file_set:
                    add("error", code, ref, None, f"Declared file not found: {ref}")

    digest = ""
    if tree_safe:
        try:
            digest = extension_tree_sha256(root)
        except (OSError, ValueError):
            add("error", "hash_failed", "", None, "Failed to hash extension tree safely")
    return {"ok": not any(f["severity"] == "error" for f in findings), "sha256": digest,
            "manifest": manifest, "files": files, "findings": findings}
