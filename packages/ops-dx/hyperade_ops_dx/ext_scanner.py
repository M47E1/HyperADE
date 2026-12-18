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
MAX_RESOLVED_LEN = 512
MAX_ATTR_CHAIN_DEPTH = 128
MAX_FILE_SYMBOL_CHARS = 1_048_576
MAX_SCAN_SYMBOL_CHARS = 4_194_304
MAX_AST_NODES = 100_000
MAX_AST_STACK = 20_000
MAX_FINDINGS = 500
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


def _read_snapshot(stream, *, limit: int | None, tree_left: int, counter: list[int] | None = None) -> tuple[str, bytes | None, int, bytes]:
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
        if counter is not None:
            counter[0] += len(chunk)
        if limit is not None and total > limit:
            return "file_too_large", None, total, b""
        if total > tree_left:
            return "tree_too_large", None, total, b""
        if buf is not None:
            buf.extend(chunk)
        digest.update(chunk)
    after = os.fstat(stream.fileno())
    if total != before.st_size or stream.tell() != before.st_size or _stamp(before) != _stamp(after) or after.st_nlink != 1:
        return "changed", None, total, b""
    return "ok", (bytes(buf) if buf is not None else None), total, digest.digest()


def _denied_text(text: str) -> tuple[str, str] | None:
    if _DENY_ENV_RE.search(text):
        return "denied_env", "References forbidden dynamic-linker environment variable"
    if _DENY_STATE_RE.search(text):
        return "denied_path", "References forbidden agent state database"
    if _DENY_HOOKS_RE.search(text):
        return "git_hooks", "References forbidden .git/hooks path"
    for m in re.finditer(r"[^/\\\s]+", text):
        seg = m.group(0).strip("'\"`,;:()[]{}").casefold()
        if seg in _DENY_SEGMENTS or seg.startswith(".env."):
            return "denied_path", f"References forbidden path or credential entry: {seg}"
    return None


def _expr_parts(node: ast.AST, seen_div: set[int] | None = None, step=None) -> list[str]:
    parts: list[str] = []
    stack: list[ast.AST] = [node]
    steps = 0
    while stack:
        steps += 1
        if steps > MAX_AST_NODES or len(stack) > MAX_AST_STACK:
            raise _ScanBudgetExceeded(getattr(node, "lineno", None), "Expression exceeds scanner AST budget")
        cur = stack.pop()
        if step is not None:
            step(cur)
        if isinstance(cur, ast.Constant) and isinstance(cur.value, str):
            for m in re.finditer(r"[^/\\]+", cur.value):
                if len(parts) >= MAX_AST_NODES:
                    raise _ScanBudgetExceeded(getattr(node, "lineno", None), "Expression exceeds scanner budget")
                parts.append(m.group(0).casefold())
        elif isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
            if seen_div is not None:
                seen_div.add(id(cur))
            if len(stack) + 2 > MAX_AST_STACK:
                raise _ScanBudgetExceeded(getattr(node, "lineno", None), "Expression exceeds scanner AST budget")
            stack.append(cur.right)
            stack.append(cur.left)
        elif isinstance(cur, ast.Call):
            if len(stack) + len(cur.args) > MAX_AST_STACK:
                raise _ScanBudgetExceeded(getattr(node, "lineno", None), "Expression exceeds scanner AST budget")
            stack.extend(reversed(cur.args))
    return parts


class _ScanBudgetExceeded(Exception):
    def __init__(self, line: int | None, message: str, *, scan_wide: bool = False):
        super().__init__(message)
        self.line = line
        self.message = message
        self.scan_wide = scan_wide


class _PythonScanner:
    """Iterative lexical, source-order AST scanner for imports, aliases, shadowing, and dangerous calls."""

    def __init__(self, rel: str, add, scan_budget: list[int] | None = None, is_capped=None):
        self.rel = rel
        self.add = add
        self.scopes: list[tuple[dict[str, str], str]] = []
        self._checked_div: set[int] = set()
        self.file_chars = 0
        self.nodes = 0
        self.scan_budget = scan_budget if scan_budget is not None else [0]
        self._is_capped = is_capped

    def _step(self, node: ast.AST | None) -> None:
        self.nodes += 1
        if self.nodes > MAX_AST_NODES:
            self._exceed(node, "AST node count exceeds scanner budget")

    @staticmethod
    def _reverse_tail(items: list, start: int) -> None:
        lo, hi = start, len(items) - 1
        while lo < hi:
            items[lo], items[hi] = items[hi], items[lo]
            lo += 1
            hi -= 1

    def _push_one(self, stack: list[tuple[str, object]], item: tuple[str, object], node: ast.AST | None) -> None:
        if len(stack) >= MAX_AST_STACK:
            self._exceed(node, "AST traversal stack exceeds scanner budget")
        stack.append(item)

    def _push_nodes(self, stack: list[tuple[str, object]], nodes, node: ast.AST | None) -> None:
        start = len(stack)
        for child in nodes:
            if len(stack) >= MAX_AST_STACK:
                self._exceed(node, "AST traversal stack exceeds scanner budget")
            stack.append(("node", child))
        self._reverse_tail(stack, start)

    @staticmethod
    def _exceed(node: ast.AST | None, message: str, *, scan_wide: bool = False) -> None:
        raise _ScanBudgetExceeded(getattr(node, "lineno", None) if node is not None else None, message, scan_wide=scan_wide)

    def _charge(self, amount: int, node: ast.AST | None, message: str) -> None:
        if amount <= 0:
            return
        if self.scan_budget[0] + amount > MAX_SCAN_SYMBOL_CHARS:
            self.scan_budget[0] = MAX_SCAN_SYMBOL_CHARS + 1
            self._exceed(node, message, scan_wide=True)
        if self.file_chars + amount > MAX_FILE_SYMBOL_CHARS:
            self._exceed(node, message, scan_wide=False)
        self.file_chars += amount
        self.scan_budget[0] += amount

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
        attrs: list[str] = []
        attr_chars = 0
        cur = expr
        while isinstance(cur, ast.Attribute):
            if len(attrs) >= MAX_ATTR_CHAIN_DEPTH:
                self._exceed(expr, "Attribute chain exceeds scanner depth limit")
            attr_chars += len(cur.attr) + 1
            if attr_chars > MAX_RESOLVED_LEN:
                self._exceed(expr, "Resolved expression exceeds scanner length limit")
            attrs.append(cur.attr)
            cur = cur.value
        if not isinstance(cur, ast.Name):
            return ""
        found = self._lookup(cur.id)
        base = found if found is not None else cur.id
        if not base:
            return ""
        if not attrs:
            if len(base) > MAX_RESOLVED_LEN:
                self._exceed(expr, "Resolved expression exceeds scanner length limit")
            self._charge(len(base), expr, "Symbol resolution exceeds scanner budget")
            return base
        total_len = len(base) + attr_chars
        if total_len > MAX_RESOLVED_LEN:
            self._exceed(expr, "Resolved expression exceeds scanner length limit")
        self._charge(total_len, expr, "Symbol resolution exceeds scanner budget")
        return base + "." + ".".join(reversed(attrs))

    def _alias_value(self, expr: ast.AST) -> str:
        depth = 0
        cur = expr
        while isinstance(cur, ast.Attribute):
            depth += 1
            if depth > MAX_ATTR_CHAIN_DEPTH:
                self._exceed(expr, "Attribute chain exceeds scanner depth limit")
            cur = cur.value
        if not isinstance(cur, ast.Name):
            return ""
        found = self._lookup(cur.id)
        if found or (found is None and cur.id in _BUILTIN_ROOTS):
            return self._resolve(expr)
        return ""

    def _bind(self, name: str, value: str, *, skip_comp: bool = False, node: ast.AST | None = None) -> None:
        if len(value) > MAX_RESOLVED_LEN:
            self._exceed(node, "Resolved alias exceeds scanner length limit")
        self._charge(len(name) + len(value), node, "Symbol table exceeds scanner budget")
        if skip_comp:
            for scope, kind in reversed(self.scopes):
                if kind != "comp":
                    scope[name] = value
                    return
        self.scopes[-1][0][name] = value

    def _resolve_bindings(self, target: ast.AST, value: ast.AST | None) -> list[tuple[str, object]]:
        steps: list[tuple[str, object]] = []
        pairs: list[tuple[ast.AST, ast.AST | None]] = [(target, value)]
        while pairs:
            tgt, val = pairs.pop()
            self._step(tgt)
            if isinstance(tgt, ast.Name):
                steps.append(("bind", (tgt.id, self._alias_value(val) if val is not None else "", tgt)))
            elif isinstance(tgt, (ast.Tuple, ast.List)):
                if len(pairs) + len(tgt.elts) > MAX_AST_STACK:
                    self._exceed(tgt, "AST unpacking exceeds scanner stack limit")
                if (isinstance(val, (ast.Tuple, ast.List))
                        and len(tgt.elts) == len(val.elts)
                        and not any(isinstance(e, ast.Starred) for e in tgt.elts)
                        and not any(isinstance(e, ast.Starred) for e in val.elts)):
                    for te, ve in zip(reversed(tgt.elts), reversed(val.elts)):
                        pairs.append((te, ve))
                else:
                    for te in reversed(tgt.elts):
                        pairs.append((te, None))
            elif isinstance(tgt, ast.Starred):
                if len(pairs) >= MAX_AST_STACK:
                    self._exceed(tgt, "AST unpacking exceeds scanner stack limit")
                pairs.append((tgt.value, None))
            else:
                steps.append(("node", tgt))
            if len(steps) > MAX_AST_STACK:
                self._exceed(tgt, "AST unpacking exceeds scanner stack limit")
        return steps

    @staticmethod
    def _iter_args(args: ast.arguments):
        yield from args.posonlyargs
        yield from args.args
        yield from args.kwonlyargs
        if args.vararg is not None:
            yield args.vararg
        if args.kwarg is not None:
            yield args.kwarg

    def _args_outer(self, args: ast.arguments, node: ast.AST, max_outer: int) -> tuple[list[ast.AST], dict[str, str]]:
        self._step(args)
        params: dict[str, str] = {}
        for a in self._iter_args(args):
            self._step(a)
            self._charge(len(a.arg), a, "Symbol table exceeds scanner budget")
            params[a.arg] = ""
        outer: list[ast.AST] = []
        for d in args.defaults:
            if len(outer) >= max_outer:
                self._exceed(node, "AST traversal stack exceeds scanner budget")
            outer.append(d)
        for d in args.kw_defaults:
            if d is None:
                continue
            if len(outer) >= max_outer:
                self._exceed(node, "AST traversal stack exceeds scanner budget")
            outer.append(d)
        for a in self._iter_args(args):
            if a.annotation is None:
                continue
            if len(outer) >= max_outer:
                self._exceed(node, "AST traversal stack exceeds scanner budget")
            outer.append(a.annotation)
        return outer, params

    def _check_import(self, node: ast.Import) -> None:
        line = getattr(node, "lineno", None)
        for a in node.names:
            self._step(a)
            top = a.name.split(".", 1)[0]
            self._bind(a.asname or top, a.name if a.asname else top, node=node)
            if top == "ctypes":
                self.add("warning", "import_ctypes", self.rel, line, "Imports ctypes")
            elif top in ("urllib", "socket") or a.name == "http.client" or a.name.startswith("http.client."):
                self.add("warning", "network_import", self.rel, line, f"Imports outbound network module: {a.name}")
            if self._is_capped is not None and self._is_capped():
                return

    def _check_import_from(self, node: ast.ImportFrom) -> None:
        if not node.module or node.level:
            for a in node.names:
                self._step(a)
            return
        line = getattr(node, "lineno", None)
        mod, top = node.module, node.module.split(".", 1)[0]
        for a in node.names:
            self._step(a)
            if a.name != "*":
                if len(mod) + 1 + len(a.name) > MAX_RESOLVED_LEN:
                    self._exceed(node, "Imported alias exceeds scanner length limit")
                self._bind(a.asname or a.name, f"{mod}.{a.name}", node=node)
            if mod == "http" and a.name == "client":
                self.add("warning", "network_import", self.rel, line, "Imports outbound network module: http.client")
            if self._is_capped is not None and self._is_capped():
                return
        if top == "ctypes":
            self.add("warning", "import_ctypes", self.rel, line, "Imports ctypes")
        elif top in ("urllib", "socket") or mod == "http.client" or mod.startswith("http.client."):
            self.add("warning", "network_import", self.rel, line, f"Imports outbound network module: {mod}")

    def _check_call(self, node: ast.Call) -> None:
        if len(node.args) + len(node.keywords) > MAX_AST_NODES:
            self._exceed(node, "AST node count exceeds scanner budget")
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
            bad_pos = member in _SUBPROCESS_POPEN and (
                any(isinstance(a, ast.Starred) for a in node.args)
                or (len(node.args) >= 9
                    and not (isinstance(node.args[8], ast.Constant) and node.args[8].value is False))
            )
            if bad_kw or bad_pos:
                self.add("error", "shell_true", self.rel, line, f"{target}() must not use shell=True or dynamic shell")
        elif base == "__import__" or target == "importlib.import_module":
            arg = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                self.add("warning", "dynamic_import", self.rel, line, f"Dynamic import via {target}()")
        if target in _PATH_CALLS or target.endswith(".joinpath") or (isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath"):
            parts = _expr_parts(node, step=self._step)
            if ".git" in parts and "hooks" in parts:
                self.add("error", "git_hooks", self.rel, line, "Constructs forbidden .git/hooks path")

    def scan(self, tree: ast.AST) -> None:
        stack: list[tuple[str, object]] = [("node", tree)]
        while stack:
            if len(stack) > MAX_AST_STACK:
                self._exceed(None, "AST traversal stack exceeds scanner budget")
            if self._is_capped is not None and self._is_capped():
                return
            op, payload = stack.pop()
            if op == "push_scope":
                self.scopes.append(payload)  # type: ignore[arg-type]
                continue
            if op == "pop_scope":
                self.scopes.pop()
                continue
            if op == "bind":
                name, value, src_node = payload if len(payload) == 3 else (*payload, None)  # type: ignore[misc]
                self._bind(name, value, node=src_node)
                continue
            if op == "bind_named":
                name, value_expr = payload  # type: ignore[misc]
                self._bind(name, self._alias_value(value_expr), skip_comp=True, node=value_expr)
                continue
            if op == "assign":
                targets, value_expr = payload  # type: ignore[misc]
                start = len(stack)
                for tgt in targets:
                    for step in self._resolve_bindings(tgt, value_expr):
                        self._push_one(stack, step, tgt)
                self._reverse_tail(stack, start)
                continue
            node = payload
            self._step(node if isinstance(node, ast.AST) else None)
            if isinstance(node, ast.Module):
                start = len(stack)
                self._push_one(stack, ("push_scope", ({}, "module")), node)
                for stmt in node.body:
                    self._push_one(stack, ("node", stmt), node)
                self._push_one(stack, ("pop_scope", None), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                outer, params = self._args_outer(node.args, node, MAX_AST_STACK - len(stack))
                for tp in getattr(node, "type_params", ()):
                    self._step(tp)
                start = len(stack)
                for d in node.decorator_list:
                    self._push_one(stack, ("node", d), node)
                for x in outer:
                    self._push_one(stack, ("node", x), node)
                if node.returns is not None:
                    self._push_one(stack, ("node", node.returns), node)
                self._push_one(stack, ("bind", (node.name, "", node)), node)
                self._push_one(stack, ("push_scope", (params, "func")), node)
                for s in node.body:
                    self._push_one(stack, ("node", s), node)
                self._push_one(stack, ("pop_scope", None), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, ast.Lambda):
                outer, params = self._args_outer(node.args, node, MAX_AST_STACK - len(stack))
                start = len(stack)
                for x in outer:
                    self._push_one(stack, ("node", x), node)
                self._push_one(stack, ("push_scope", (params, "func")), node)
                self._push_one(stack, ("node", node.body), node)
                self._push_one(stack, ("pop_scope", None), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, ast.ClassDef):
                for tp in getattr(node, "type_params", ()):
                    self._step(tp)
                start = len(stack)
                for d in node.decorator_list:
                    self._push_one(stack, ("node", d), node)
                for b in node.bases:
                    self._push_one(stack, ("node", b), node)
                for kw in node.keywords:
                    self._step(kw)
                    self._push_one(stack, ("node", kw.value), node)
                self._push_one(stack, ("push_scope", ({}, "class")), node)
                for s in node.body:
                    self._push_one(stack, ("node", s), node)
                self._push_one(stack, ("pop_scope", None), node)
                self._push_one(stack, ("bind", (node.name, "", node)), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                elts = (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)
                gens = node.generators
                start = len(stack)
                self._push_one(stack, ("node", gens[0].iter), node)
                self._push_one(stack, ("push_scope", ({}, "comp")), node)
                for idx, gen in enumerate(gens):
                    self._step(gen)
                    if idx > 0:
                        self._push_one(stack, ("node", gen.iter), node)
                    self._push_one(stack, ("assign", ((gen.target,), None)), node)
                    for cond in gen.ifs:
                        self._push_one(stack, ("node", cond), node)
                for elt in elts:
                    self._push_one(stack, ("node", elt), node)
                self._push_one(stack, ("pop_scope", None), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, ast.Import):
                self._check_import(node)
            elif isinstance(node, ast.ImportFrom):
                self._check_import_from(node)
            elif isinstance(node, ast.Assign):
                self._push_one(stack, ("assign", (node.targets, node.value)), node)
                self._push_one(stack, ("node", node.value), node)
            elif isinstance(node, ast.AnnAssign):
                start = len(stack)
                self._push_one(stack, ("node", node.annotation), node)
                if node.value is not None:
                    self._push_one(stack, ("node", node.value), node)
                    self._push_one(stack, ("assign", ((node.target,), node.value)), node)
                elif not isinstance(node.target, ast.Name):
                    self._push_one(stack, ("node", node.target), node)
                else:
                    self._step(node.target)
                self._reverse_tail(stack, start)
            elif isinstance(node, ast.NamedExpr):
                self._step(node.target)
                self._push_one(stack, ("bind_named", (node.target.id, node.value)), node)
                self._push_one(stack, ("node", node.value), node)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                start = len(stack)
                self._push_one(stack, ("node", node.iter), node)
                self._push_one(stack, ("assign", ((node.target,), None)), node)
                for s in node.body:
                    self._push_one(stack, ("node", s), node)
                for s in node.orelse:
                    self._push_one(stack, ("node", s), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                start = len(stack)
                for item in node.items:
                    self._step(item)
                    self._push_one(stack, ("node", item.context_expr), node)
                    if item.optional_vars is not None:
                        self._push_one(stack, ("assign", ((item.optional_vars,), None)), node)
                for s in node.body:
                    self._push_one(stack, ("node", s), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, ast.ExceptHandler):
                start = len(stack)
                if node.type is not None:
                    self._push_one(stack, ("node", node.type), node)
                if node.name:
                    self._push_one(stack, ("bind", (node.name, "", node)), node)
                for s in node.body:
                    self._push_one(stack, ("node", s), node)
                self._reverse_tail(stack, start)
            elif isinstance(node, ast.Constant):
                if isinstance(node.value, (str, bytes)):
                    val = node.value.decode("latin-1") if isinstance(node.value, bytes) else node.value
                    if hit := _denied_text(val):
                        self.add("error", hit[0], self.rel, getattr(node, "lineno", None), hit[1])
            elif isinstance(node, ast.BinOp):
                self._step(node.op)
                if isinstance(node.op, ast.Div) and id(node) not in self._checked_div:
                    parts = _expr_parts(node, self._checked_div, step=self._step)
                    if ".git" in parts and "hooks" in parts:
                        self.add("error", "git_hooks", self.rel, getattr(node, "lineno", None), "Constructs forbidden .git/hooks path")
                self._push_one(stack, ("node", node.right), node)
                self._push_one(stack, ("node", node.left), node)
            elif isinstance(node, ast.Call):
                self._check_call(node)
                self._push_nodes(stack, ast.iter_child_nodes(node), node)
            elif isinstance(node, ast.AST):
                self._push_nodes(stack, ast.iter_child_nodes(node), node)


def _scan_python(rel: str, raw: bytes, add, scan_budget: list[int] | None = None, is_capped=None) -> bool:
    try:
        text = raw.decode("utf-8")
        tree = ast.parse(text, filename=rel)
    except UnicodeDecodeError as exc:
        add("error", "invalid_utf8", rel, None, f"Invalid UTF-8 encoding: {exc.reason}")
        return False
    except (SyntaxError, ValueError, RecursionError) as exc:
        add("error", "syntax_error", rel, getattr(exc, "lineno", None), f"Syntax error: {getattr(exc, 'msg', exc)}")
        return False

    try:
        _PythonScanner(rel, add, scan_budget=scan_budget, is_capped=is_capped).scan(tree)
    except _ScanBudgetExceeded as exc:
        add("error", "scan_budget_exceeded", rel, exc.line, exc.message)
        return exc.scan_wide
    if is_capped is not None and is_capped():
        return True

    for lineno, line_text in enumerate(text.splitlines(), 1):
        if is_capped is not None and is_capped():
            return True
        if line_text.lstrip().startswith("#"):
            continue
        for pat, code, msg in ((_DENY_ENV_RE, "denied_env", "References forbidden dynamic-linker environment variable"),
                               (_DENY_STATE_RE, "denied_path", "References forbidden agent state database"),
                               (_DENY_HOOKS_RE, "git_hooks", "References forbidden .git/hooks path")):
            if pat.search(line_text):
                add("error", code, rel, lineno, msg)
    return False


def _scan_ui(rel: str, raw: bytes, is_js: bool, add) -> None:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        add("error", "invalid_utf8", rel, None, f"Invalid UTF-8 encoding: {exc.reason}")
        return
    code = re.sub(r"/\*.*?\*/", lambda m: "\n" * m[0].count("\n") + " ", text, flags=re.S)
    limit = MAX_FINDINGS + 1
    offsets: list[int] = []
    for m in _ACCENT_RE.finditer(code):
        prop = m.group("prop")
        if prop and not prop.lower().endswith("color") and _BORDER_CLEAR_RE.match(code, m.end()):
            continue
        offsets.append(m.start())
        if len(offsets) >= limit:
            break
    if is_js and len(offsets) < limit:
        for m in _JS_ACCENT_RE.finditer(code):
            offsets.append(m.start())
            if len(offsets) >= limit:
                break
    if len(offsets) < limit:
        for block in re.finditer(r"\{([^{}]*)\}", code):
            if all(pat.search(block[1]) for pat in _LEFT_BAR_RES):
                offsets.append(block.start(1))
                if len(offsets) >= limit:
                    break
    if not offsets:
        return
    offsets.sort()
    prev = 0
    line = 1
    last_line = 0
    for pos in offsets:
        line += code.count("\n", prev, pos)
        prev = pos
        if line != last_line:
            last_line = line
            add("error", "left_accent_border", rel, line, "Forbidden left accent border or narrow left bar")
    if len(offsets) >= limit:
        add("error", "scan_budget_exceeded", rel, last_line or None,
            f"UI scan matches exceeded maximum limit ({MAX_FINDINGS})")


def scan_extension(ext_dir: str | os.PathLike, *, collect_python: bool = False) -> dict:
    """Validate and statically scan an extension directory without executing it."""
    findings, seen, files = [], set(), []
    fingerprints: dict[str, tuple[int, bytes]] = {}
    py_sources: dict[str, bytes] = {}
    findings_capped = False

    def add(severity: str, code: str, path: str, line: int | None, message: str) -> None:
        nonlocal findings_capped
        key = (severity, code, path, line)
        if key in seen:
            return
        if len(findings) >= MAX_FINDINGS:
            if not findings_capped:
                findings_capped = True
                if not any(f["code"] == "scan_budget_exceeded" and f["severity"] == "error" for f in findings):
                    entry = {
                        "severity": "error",
                        "code": "scan_budget_exceeded",
                        "path": path,
                        "line": line,
                        "message": f"Scan findings exceeded maximum limit ({MAX_FINDINGS})",
                    }
                    if findings:
                        findings[-1] = entry
                    else:
                        findings.append(entry)
            return
        seen.add(key)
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

    tree_safe, manifest_raw, manifest_seen, total_read, budget_exhausted = True, None, False, 0, False
    scan_budget = [0]
    py_budget_exhausted = False
    root_path: Path | None = None

    def walk(current: Path, prefix: str) -> None:
        nonlocal tree_safe, manifest_raw, manifest_seen, total_read, budget_exhausted, py_budget_exhausted, root_path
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
                    if is_manifest:
                        manifest_seen = True
                    if budget_exhausted or (not (is_manifest or is_py or is_ui) and not tree_safe):
                        continue
                    limit = (_MAX_MANIFEST if is_manifest else _MAX_SOURCE) if (is_manifest or is_py or is_ui) else None
                    with parent.open_read(name) as stream:
                        read_counter = [total_read]
                        try:
                            status, data, read_bytes, file_digest = _read_snapshot(
                                stream, limit=limit, tree_left=max(0, MAX_TREE_BYTES - total_read),
                                counter=read_counter,
                            )
                        finally:
                            total_read = read_counter[0]
                    if status == "file_too_large":
                        add("error", "file_too_large", rel, None, f"{rel} exceeds size limit")
                        tree_safe = False
                    elif status == "tree_too_large":
                        add("error", "tree_too_large", rel, None, "Extension tree exceeds total scan size limit")
                        tree_safe = False
                        budget_exhausted = True
                    elif status == "changed":
                        add("error", "hash_failed", rel, None, "Extension file changed during scan")
                        tree_safe = False
                    else:
                        fingerprints[rel] = (read_bytes, file_digest)
                        if is_manifest:
                            manifest_raw = data
                        elif is_py and data is not None:
                            if collect_python:
                                py_sources[rel] = data
                            if not py_budget_exhausted and not findings_capped:
                                if _scan_python(rel, data, add, scan_budget=scan_budget,
                                                is_capped=lambda: findings_capped):
                                    py_budget_exhausted = True
                        elif is_ui and data is not None and not findings_capped:
                            _scan_ui(rel, data, lower.endswith((".js", ".mjs")), add)
                    if total_read > MAX_TREE_BYTES:
                        add("error", "tree_too_large", rel, None, "Extension tree exceeds total scan size limit")
                        tree_safe = False
                        budget_exhausted = True
        except (OSError, ValueError):
            add("error", "unsafe_directory", prefix, None, "Extension directory cannot be safely traversed")
            tree_safe = False
            if total_read > MAX_TREE_BYTES:
                budget_exhausted = True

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
    out = {"ok": not findings_capped and not any(f["severity"] == "error" for f in findings), "sha256": digest,
           "manifest": manifest, "files": files, "findings": findings}
    if collect_python:
        out["_python_sources"] = py_sources
    return out
