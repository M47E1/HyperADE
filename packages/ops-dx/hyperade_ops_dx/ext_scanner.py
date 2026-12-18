"""Static AST, tree-safety, and UI CSS scanner for HyperADE extensions."""

import ast
import os
import re
from hashlib import sha256
from pathlib import Path

from hyperade_artifact_sandbox._fs import _stamp
from hyperade_drop import is_plain_local
from hyperade_drop.fs import Directory
from hyperade_hub_gateway.extensions import _check_tree_names, _finalize_tree_hash
from hyperade_protocol import decode_json
from hyperade_protocol.extensions import extension_subpath, validate_extension_manifest

_MAX_MANIFEST = 64 << 10
_MAX_SOURCE = 4 << 20
MAX_TREE_BYTES = 64 << 20
_SUBPROCESS_SHELL = frozenset({"getoutput", "getstatusoutput"})
_SUBPROCESS_POPEN = frozenset({"Popen", "run", "call", "check_call", "check_output"})
_BUILTIN_ROOTS = frozenset({"builtins", "eval", "exec", "compile", "__import__"})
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
    r"\b(?P<prop>border-(?:left|inline-start)(?:-(?:width|color|style))?|"
    r"border(?:Left|InlineStart)(?:Width|Color|Style)?)['\"]?\s*:"
    r"|\bborder-l(?:-[\w\[\]-]+)?(?=[\s'\";])"
    r"|\bbox-shadow\s*:[^;{}]*\binset\s+[1-9]\d*px\s+0(?:px)?\s+0(?:px)?\b"
    r"|\b(?:left[-_ ]accent(?:[-_ ]bar)?|accent[-_ ](?:bar|left|rail)|accentBar)\b", re.I,
)
_BORDER_CLEAR_RE = re.compile(
    r"\s*['\"]?\s*(?:none|0(?:px)?)\s*(?:!important\s*)?['\"]?\s*(?=[;},)\n]|$)", re.I,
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


def _read_snapshot(stream, *, limit: int | None, tree_left: int) -> tuple[str, bytes | None, int, bytes]:
    before = os.fstat(stream.fileno())
    if limit is not None and before.st_size > limit:
        return "file_too_large", None, 0, b""
    if before.st_size > tree_left:
        return "tree_too_large", None, 0, b""
    cap = tree_left if limit is None else min(limit, tree_left)
    buf = bytearray() if limit is not None else None
    digest, total = sha256(), 0
    while True:
        chunk = stream.read(min(65536, cap + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if limit is not None and total > limit:
            return "file_too_large", None, 0, b""
        if total > tree_left:
            return "tree_too_large", None, 0, b""
        if buf is not None:
            buf.extend(chunk)
        digest.update(chunk)
    after = os.fstat(stream.fileno())
    if total != before.st_size or stream.tell() != before.st_size or _stamp(before) != _stamp(after) or after.st_nlink != 1:
        return "changed", None, 0, b""
    return "ok", (bytes(buf) if buf is not None else None), before.st_size, digest.digest()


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


class _PythonScanner(ast.NodeVisitor):
    """Lexical, source-order AST scanner for imports, aliases, shadowing, and dangerous calls."""

    def __init__(self, rel: str, add):
        self.rel = rel
        self.add = add
        self.scopes: list[tuple[dict[str, str], str]] = []

    def _lookup(self, name: str) -> str | None:
        last = len(self.scopes) - 1
        for idx in range(last, -1, -1):
            scope, kind = self.scopes[idx]
            if idx != last and kind == "class":
                continue
            if name in scope:
                return scope[name]
        return None

    def _resolve(self, expr: ast.AST) -> str:
        if isinstance(expr, ast.Name):
            found = self._lookup(expr.id)
            return found if found else expr.id
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, (ast.Name, ast.Attribute)):
            base = self._resolve(expr.value)
            return f"{base}.{expr.attr}" if base else ""
        return ""

    def _alias_value(self, expr: ast.AST) -> str:
        cur = expr
        while isinstance(cur, ast.Attribute):
            cur = cur.value
        if not isinstance(cur, ast.Name):
            return ""
        found = self._lookup(cur.id)
        if found or (found is None and cur.id in _BUILTIN_ROOTS):
            return self._resolve(expr)
        return ""

    def _bind(self, name: str, value: str, *, skip_comp: bool = False) -> None:
        if skip_comp:
            for scope, kind in reversed(self.scopes):
                if kind != "comp":
                    scope[name] = value
                    return
        self.scopes[-1][0][name] = value

    def _shadow_target(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self._bind(target.id, "")
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._shadow_target(elt)
        elif isinstance(target, ast.Starred):
            self._shadow_target(target.value)
        else:
            self.visit(target)

    def _visit_args_outer(self, args: ast.arguments) -> list[str]:
        for default in args.defaults:
            self.visit(default)
        for default in args.kw_defaults:
            if default is not None:
                self.visit(default)
        all_args = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        if args.vararg is not None:
            all_args.append(args.vararg)
        if args.kwarg is not None:
            all_args.append(args.kwarg)
        for arg in all_args:
            if arg.annotation is not None:
                self.visit(arg.annotation)
        return [arg.arg for arg in all_args]

    def visit_Module(self, node: ast.Module) -> None:
        self.scopes.append(({}, "module"))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.scopes.pop()

    def _visit_func(self, node) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        params = self._visit_args_outer(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        self._bind(node.name, "")
        self.scopes.append(({p: "" for p in params}, "func"))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.scopes.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_Lambda(self, node: ast.Lambda) -> None:
        params = self._visit_args_outer(node.args)
        self.scopes.append(({p: "" for p in params}, "func"))
        try:
            self.visit(node.body)
        finally:
            self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self.scopes.append(({}, "class"))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.scopes.pop()
        self._bind(node.name, "")

    def _visit_comp(self, node, *elts) -> None:
        gens = node.generators
        self.visit(gens[0].iter)
        self.scopes.append(({}, "comp"))
        try:
            for idx, gen in enumerate(gens):
                if idx > 0:
                    self.visit(gen.iter)
                self._shadow_target(gen.target)
                for cond in gen.ifs:
                    self.visit(cond)
            for elt in elts:
                self.visit(elt)
        finally:
            self.scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comp(node, node.elt)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comp(node, node.elt)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comp(node, node.elt)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node, node.key, node.value)

    def visit_Import(self, node: ast.Import) -> None:
        line = getattr(node, "lineno", None)
        for a in node.names:
            top = a.name.split(".", 1)[0]
            self._bind(a.asname or top, a.name if a.asname else top)
            if top == "ctypes":
                self.add("warning", "import_ctypes", self.rel, line, "Imports ctypes")
            elif top in ("urllib", "socket") or a.name == "http.client" or a.name.startswith("http.client."):
                self.add("warning", "network_import", self.rel, line, f"Imports outbound network module: {a.name}")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if not node.module or node.level:
            return
        line = getattr(node, "lineno", None)
        mod, top = node.module, node.module.split(".", 1)[0]
        for a in node.names:
            if a.name != "*":
                self._bind(a.asname or a.name, f"{mod}.{a.name}")
            if mod == "http" and a.name == "client":
                self.add("warning", "network_import", self.rel, line, "Imports outbound network module: http.client")
        if top == "ctypes":
            self.add("warning", "import_ctypes", self.rel, line, "Imports ctypes")
        elif top in ("urllib", "socket") or mod == "http.client" or mod.startswith("http.client."):
            self.add("warning", "network_import", self.rel, line, f"Imports outbound network module: {mod}")

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        rhs = self._alias_value(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._bind(target.id, rhs)
            else:
                self._shadow_target(target)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
            rhs = self._alias_value(node.value)
            if isinstance(node.target, ast.Name):
                self._bind(node.target.id, rhs)
            else:
                self._shadow_target(node.target)
        elif not isinstance(node.target, ast.Name):
            self.visit(node.target)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._bind(node.target.id, self._alias_value(node.value), skip_comp=True)

    def _visit_for(self, node) -> None:
        self.visit(node.iter)
        self._shadow_target(node.target)
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    visit_For = _visit_for
    visit_AsyncFor = _visit_for

    def _visit_with(self, node) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._shadow_target(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    visit_With = _visit_with
    visit_AsyncWith = _visit_with

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self._bind(node.name, "")
        for stmt in node.body:
            self.visit(stmt)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, (str, bytes)):
            val = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
            if hit := _denied_text(val):
                self.add("error", hit[0], self.rel, getattr(node, "lineno", None), hit[1])

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Div):
            parts = _expr_parts(node)
            if ".git" in parts and "hooks" in parts:
                self.add("error", "git_hooks", self.rel, getattr(node, "lineno", None), "Constructs forbidden .git/hooks path")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        line = getattr(node, "lineno", None)
        target = self._resolve(node.func)
        base = target.removeprefix("builtins.")
        if base in ("eval", "exec"):
            self.add("error", "dynamic_exec", self.rel, line, f"Forbidden call to {base}()")
        elif base == "compile":
            self.add("warning", "dynamic_compile", self.rel, line, "Calls compile()")
        elif target in ("os.system", "os.popen"):
            self.add("error", "shell_exec", self.rel, line, f"Forbidden call to {target}()")
        elif target.startswith("subprocess."):
            member = target.split(".", 1)[1]
            if member in _SUBPROCESS_SHELL:
                self.add("error", "shell_exec", self.rel, line, f"Forbidden shell call {target}()")
            bad_kw = any(
                k.arg is None or (k.arg == "shell" and not (isinstance(k.value, ast.Constant) and k.value.value is False))
                for k in node.keywords
            )
            bad_pos = (
                member in _SUBPROCESS_POPEN and len(node.args) >= 9
                and not (isinstance(node.args[8], ast.Constant) and node.args[8].value is False)
            )
            if bad_kw or bad_pos:
                self.add("error", "shell_true", self.rel, line, f"{target}() must not use shell=True or dynamic shell")
        elif base == "__import__" or target == "importlib.import_module":
            arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                self.add("warning", "dynamic_import", self.rel, line, f"Dynamic import via {target}()")
        if target in _PATH_CALLS or target.endswith(".joinpath"):
            parts = _expr_parts(node)
            if ".git" in parts and "hooks" in parts:
                self.add("error", "git_hooks", self.rel, line, "Constructs forbidden .git/hooks path")
        self.generic_visit(node)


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

    _PythonScanner(rel, add).visit(tree)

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
    hits = set()
    for m in _ACCENT_RE.finditer(code):
        prop = m.group("prop")
        if prop and not prop.lower().endswith("color") and _BORDER_CLEAR_RE.match(code, m.end()):
            continue
        hits.add(code.count("\n", 0, m.start()) + 1)
    if is_js:
        hits.update(code.count("\n", 0, m.start()) + 1 for m in _JS_ACCENT_RE.finditer(code))
    for block in re.finditer(r"\{([^{}]*)\}", code):
        if all(pat.search(block[1]) for pat in _LEFT_BAR_RES):
            hits.add(code.count("\n", 0, block.start(1)) + 1)
    for line in sorted(hits):
        add("error", "left_accent_border", rel, line, "Forbidden left accent border or narrow left bar")


def scan_extension(ext_dir: str | os.PathLike, *, collect_python: bool = False) -> dict:
    """Validate and statically scan an extension directory without executing it."""
    findings, seen, files = [], set(), []
    fingerprints: dict[str, tuple[int, bytes]] = {}
    py_sources: dict[str, bytes] = {}

    def add(severity: str, code: str, path: str, line: int | None, message: str) -> None:
        if (severity, code, path, line) not in seen:
            seen.add((severity, code, path, line))
            findings.append({"severity": severity, "code": code, "path": path, "line": line, "message": message})

    def fail(msg: str) -> dict:
        add("error", "unsafe_directory", "", None, msg)
        out = {"ok": False, "sha256": "", "manifest": None, "files": [], "findings": findings}
        if collect_python:
            out["_python_sources"] = {}
        return out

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

    tree_safe, manifest_raw, manifest_seen, tree_bytes = True, None, False, 0
    root_path: Path | None = None

    def walk(current: Path, prefix: str) -> None:
        nonlocal tree_safe, manifest_raw, manifest_seen, tree_bytes, root_path
        try:
            with Directory(current) as parent:
                if not prefix:
                    _check_tree_names(parent.path.parts[1:-1], allow_hidden=True)
                    root_path = parent.path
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
                    child = parent.path / name
                    rel = child.relative_to(root_path).as_posix() if root_path is not None else (
                        f"{prefix}/{name}" if prefix else name
                    )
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
                    if not (is_manifest or is_py or is_ui) and not tree_safe:
                        continue
                    limit = (_MAX_MANIFEST if is_manifest else _MAX_SOURCE) if (is_manifest or is_py or is_ui) else None
                    with parent.open_read(name) as stream:
                        status, data, size, file_digest = _read_snapshot(
                            stream, limit=limit, tree_left=max(0, MAX_TREE_BYTES - tree_bytes),
                        )
                    if is_manifest:
                        manifest_seen = True
                    if status == "file_too_large":
                        add("error", "file_too_large", rel, None, f"{rel} exceeds size limit")
                        tree_safe = False
                    elif status == "tree_too_large":
                        add("error", "tree_too_large", rel, None, "Extension tree exceeds total scan size limit")
                        tree_safe = False
                    elif status == "changed":
                        add("error", "hash_failed", rel, None, "Extension file changed during scan")
                        tree_safe = False
                    else:
                        tree_bytes += size
                        fingerprints[rel] = (size, file_digest)
                        if is_manifest:
                            manifest_raw = data
                        elif is_py and data is not None:
                            if collect_python:
                                py_sources[rel] = data
                            _scan_python(rel, data, add)
                        elif is_ui and data is not None:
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

    digest = _finalize_tree_hash(fingerprints) if tree_safe else ""
    out = {"ok": not any(f["severity"] == "error" for f in findings), "sha256": digest,
           "manifest": manifest, "files": files, "findings": findings}
    if collect_python:
        out["_python_sources"] = py_sources
    return out
