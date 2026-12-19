"""Verify trusted HyperADE release candidates in fresh directories (imports execute bundle code)."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from time import sleep
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))
import audit_compliance as policy  # noqa: E402
import build_modules as builder  # noqa: E402
from hyperade_ops_dx import ext_cli  # noqa: E402
from hyperade_protocol import decode_json  # noqa: E402
from package_portable import _excluded as portable_excluded, _read as open_regular  # noqa: E402

PYTHON = [sys.executable, "-I", "-S", "-B", "-X", "utf8"]
NODE = "hyperade-node.pyz"
SUMS = "SHA256SUMS.txt"
# python312.zip inside the unmodified 3.12.10 AMD64 embed archive whose outer
# digest is pinned by Copy-EmbeddedPython. No other bytecode exception.
STDLIB_SHA256 = "fb131c0ef7e35cc5250a74c8cd18744bf4115fb8163710711f3758d7df3d1f88"
# Sorted "python/<filename> NUL hex-digest LF" rows from the same verified
# upstream ZIP. CPython binaries contain their publisher's PDB paths and
# docstring examples; accept only that exact, unmodified 35-file distribution.
EMBED_TREE_SHA256 = "6cd8cd7d7d204be2d5838b8718fbf3c754e5c2729c1daa0ef3b3f5c5954c55b9"
WIN_ROOT = "HyperADE-win-x64"
EXCLUDE = {".git", ".ssh", ".gnupg", ".aws", ".venv", "node_modules", "__pycache__", "tests",
           "peers.json", "workspaces.json", "agent-config.json", "extensions.state.json", ".gitconfig",
           ".npmrc", ".netrc", "id_rsa", "id_ed25519"}
# SystemRoot fallbacks are OS constants, not build-host paths.
LOCAL = re.compile(r"(?i)(?<!\w)[a-z]:[/\\]+(?!windows\b)[\w.]|(?<![\w.-])/(?:mnt/[a-z]|private/tmp|tmp|Volumes)/[\w.]")
# Match whole source lines in their original modules, never exempt a drive or path prefix.
PATH_EXAMPLES = {
    "packages/adapters/claude-code/README.md": r'adapter = ClaudeCodeAdapter(default_cwd=r"C:\work\project")',
    "hyperade_ops_dx/task_handoff.py":
        "    # so inputs like D:/api/private/report.txt can never masquerade as virtual API routes.",
}
PREACT = re.compile(r"(?im)^\s*(?:>\s*)?Copyright\s+(?:\(c\)|©)?\s*\d{4}[^\n]*(?:Jason Miller|Preact)\b")
ARCHIVES = (".zip", ".tar.gz", ".pyz")
# Check the actual PE signer and file identity in a single native Windows batch.
# The bundle's dependency graph nominates candidates; it is not a trust anchor.
VERIFY_RUNTIME = r"""
$ErrorActionPreference = 'Stop'
foreach ($file in ([Console]::In.ReadToEnd() | ConvertFrom-Json)) {
    $sig = Get-AuthenticodeSignature -LiteralPath $file.path
    if ($sig.Status -ne 'Valid') { continue }
    $subject = $sig.SignerCertificate.Subject
    $info = (Get-Item -LiteralPath $file.path).VersionInfo
    if ($file.version -and $file.version -ne $info.FileVersionRaw.ToString()) { continue }
    $name = [IO.Path]::GetFileNameWithoutExtension($file.path)
    if ($subject -match '^CN=\.NET( DAC)?, O=Microsoft Corporation,') {
        if ($info.ProductVersion -notmatch '^8[.,]0[.,]') { continue }
    } elseif ($subject -notmatch '^CN=Microsoft (Corporation|Windows Software Compatibility Publisher), O=Microsoft Corporation,' -or
              $name -notin 'Microsoft.DiaSymReader.Native.amd64','msquic','vcruntime140_cor3',
                           'Microsoft.Web.WebView2.Core','Microsoft.Web.WebView2.WinForms','Microsoft.Web.WebView2.Wpf') {
        continue
    }
    if ($name -match '^(PenImc|wpfgfx|PresentationNative|vcruntime140)_cor3$') { $name = $Matches[1] }
    $original = $info.OriginalFilename -replace '\.dll$', ''
    if ($original -eq $name -or
        ($name -match '^mscordaccore_amd64_amd64_[0-9.]+$' -and $original -eq 'mscordaccore') -or
        ($name -eq 'hostpolicy' -and $original -like '.NET Host Policy - 8.0.*') -or
        ($name -eq 'hostfxr' -and $original -like '.NET Host FX Resolver - 8.0.*') -or
        ($name -eq 'createdump' -and $original -eq 'FX_VER_INTERNALNAME_STR')) {
        $file.id
    }
}
"""
IMPORTS = """
import importlib, sys
from pathlib import Path
base = Path(sys.argv[2])
if sys.argv[1] == "node":
    paths = [base]
    names = ["hyperade_node_agent.__main__", "hyperade_protocol", "hyperade_adapter_codex"]
else:
    hub = base / "hub"
    packages = base / "packages"
    paths = [hub, hub / "adapters.zip"] if hub.is_dir() else [
        folder for parent in (packages, packages / "adapters") for folder in parent.iterdir() if folder.is_dir()]
    names = ["hyperade_hub_gateway.__main__", "hyperade_state_store.db", "hyperade_ops_dx.launcher",
             "hyperade_ops_dx.updater", "hyperade_ephemeral_worker", "hyperade_mcp_server.__main__",
             "hyperade_node_agent.__main__", "hyperade_adapter_codex"]
sys.path[:0] = list(map(str, paths))
for name in names:
    loaded = importlib.import_module(name)
    if not Path(loaded.__file__).resolve().is_relative_to(base):
        raise ImportError(name + " did not come from the extracted archive")
if sys.argv[1] == "loader":
    from contextlib import contextmanager
    import os
    from hyperade_hub_gateway import ssh_nodes
    archive = base / sys.argv[3]
    opened = set()
    open_read = ssh_nodes.Directory.open_read
    def reject_builder(path):
        if Path(path).name.casefold() == "build_node_pyz.py":
            raise ValueError("source builder used by packaged Hub")
    def observe(event, args):
        if event == "open" and isinstance(args[0], (str, bytes)):
            reject_builder(os.fsdecode(args[0]))
    @contextmanager
    def observed_read(folder, name, **kwargs):
        reject_builder(name)
        # Windows opens a native handle; POSIX may audit only a dir_fd-relative name.
        with open_read(folder, name, **kwargs) as stream:
            opened.add((folder.path / name).resolve())
            yield stream
    sys.addaudithook(observe)
    ssh_nodes.Directory.open_read = observed_read
    try:
        data, digest = ssh_nodes._build()
    finally:
        ssh_nodes.Directory.open_read = open_read
    if opened != {archive, archive.with_name(archive.name + ".sha256")}:
        raise ValueError("packaged Hub did not load the distributed node archive and digest")
    if digest != sys.argv[4] or data != archive.read_bytes():
        raise ValueError("packaged Hub returned different node bytes or digest")
"""


def require(value, message):
    if not value:
        raise ValueError(message)


def check_components(path, label):
    for part in path.parts[1:]:
        require(builder.plain_segment(part) and not policy.SECRET.fullmatch(part)
                and part.casefold() not in EXCLUDE, f"unsafe {label} component")
        builder._reject_sensitive_filename(part, label)


@contextmanager
def input_root(raw):
    """Pin the supplied spelling before any realpath or lexical normalization."""
    if isinstance(raw, builder.Directory):
        raw.same_location()
        yield raw
        return
    path = Path(raw)
    require(".." not in path.parts and (path.is_absolute() or not path.anchor), "unsafe input root")
    path = Path.cwd() / path
    check_components(path, "input")
    # Directory opens each ancestor with O_NOFOLLOW or OPEN_REPARSE_POINT.
    # Its Windows handle path also expands short names under the pinned parent.
    with builder.Directory(path) as folder:
        require(folder.path == path, "input directory alias")
        builder._reject_protected_path(folder.path, "input")
        folder.same_location()
        yield folder


def validate_output(path, inputs=()):
    """Shared preflight for CLI reports and screenshots, repeated at commit time."""
    path = builder._no_parent_parts(path, "output")
    builder._reject_protected_path(path, "output")
    builder._reject_sensitive_path(path, "output")
    check_components(path, "output")
    require(path.name.casefold() not in {SUMS.casefold(), "registry.json", "manifest.json", "package.json"},
            "reserved output name")
    builder._expand_existing_prefix(path.parent)
    if os.path.lexists(path):
        info = path.lstat()
        require(not builder._is_link_or_reparse(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                "linked or non-regular output")
    actual = Path(builder._canon_path(path))
    require(actual == path, "output alias")
    require(not actual.is_relative_to(ROOT) or actual.is_relative_to(ROOT / "dist") and actual != ROOT / "dist",
            "output would overwrite repository sources")
    for source in inputs:
        if source is not None:
            # The CDP entry point supplies its Web UI root as a string.
            with input_root(source) as folder:
                require(not actual.is_relative_to(folder.path) and not folder.path.is_relative_to(actual),
                        "output overlaps input")
    return path


def write_report(path, report, inputs=()):
    builder._atomic_write(validate_output(path, inputs), (json.dumps(report, indent=2) + "\n").encode())


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def private_text(text):
    return policy.PRIVATE.search(text) or policy.FORBIDDEN_WORD.search(text) or LOCAL.search(text)


def safe_name(name):
    # Use the same rules on all hosts, including NTFS aliases, alternate streams and device names.
    parts = name.split("/")
    for part in parts:
        lower = part.casefold()
        require(builder.plain_segment(part) and part.isprintable(), "unsafe archive or checksum path")
        require(lower not in EXCLUDE and not policy.SECRET.fullmatch(part) and not policy.ASSET.fullmatch(part)
                and ".sqlite" not in lower and not lower.endswith((".pyc", ".pyo", ".db", ".db-wal", ".db-shm")),
                "forbidden file/directory: " + part)
    require(not private_text(name), "machine-local or private path")
    return Path(*parts)


class WindowsVerificationBlocked(Exception):
    """The host cannot complete the Windows runtime checks for this edition."""

    def __init__(self, edition, commercial):
        self.edition = edition
        self.commercial = bool(commercial)
        detail = ("of signed WebView2 DLLs" if edition == "lite"
                  else "and execution of the bundled python/python.exe")
        super().__init__(f"Windows {edition.title()} requires Windows for Authenticode verification {detail}")


class WindowsLiteTooLarge(ValueError):
    """The packager measured the staged files and stopped before producing a ZIP."""

    def __init__(self, match, commercial):
        self.commercial = commercial
        self.extracted_bytes = int(match[1])
        variant = "Commercial" if commercial else "Standard"
        super().__init__(f"package-win.ps1 ({variant}): {match[0]}")


def windows_layout(name):
    match = re.fullmatch(r"HyperADE-(?:v[^/]+-)?win-x64-(commercial-)?(lite|full)\.zip", name)
    if not match:
        return None, None
    commercial, edition = match.groups()
    if os.name != "nt":
        raise WindowsVerificationBlocked(edition, commercial)
    kind = (commercial or "") + edition
    return (WIN_ROOT if kind == "lite" else WIN_ROOT + "-" + kind), edition


def runtime_declarations(root):
    options = decode_json((root / "HyperADEShell.runtimeconfig.json").read_bytes())["runtimeOptions"]
    deps = decode_json((root / "HyperADEShell.deps.json").read_bytes(), max_bytes=8 << 20)
    target = ".NETCoreApp,Version=v8.0/win-x64"
    if options["tfm"] != "net8.0" or deps["runtimeTarget"]["name"] != target:
        return {}
    declared = {}
    for framework in options.get("includedFrameworks", []):
        name, version = framework["name"], framework["version"]
        if name not in {"Microsoft.NETCore.App", "Microsoft.WindowsDesktop.App"} or not re.fullmatch(r"8\.0\.\d+", version):
            continue
        key = f"runtimepack.{name}.Runtime.win-x64/{version}"
        pack = deps["targets"][target].get(key, {})
        for group in ("runtime", "native", "resources"):
            for asset, metadata in pack.get(group, {}).items():
                if group == "resources":
                    locale, sep, file = asset.partition("/")
                    if not sep or "/" in file or not file.endswith(".resources.dll") or locale != metadata.get("locale"):
                        continue
                elif "/" in asset:
                    continue  # Runtime files are at the app root, never inside project subtrees.
                declared[asset] = metadata.get("fileVersion")
    for key, pkg in deps["targets"][target].items():
        name, sep, version = key.partition("/")
        if not sep or name not in {"Microsoft.Web.WebView2.Core", "Microsoft.Web.WebView2.WinForms",
                                   "Microsoft.Web.WebView2.Wpf"} or not re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
            continue
        asset = f"{name}.dll"
        metadata = pkg.get("runtime", {}).get(asset)
        if isinstance(metadata, dict) and metadata.get("fileVersion"):
            declared[asset] = metadata["fileVersion"]
    return declared


def runtime_assets(root, binaries):
    """Identify signed win-x64 runtime-pack files, never project or NuGet assets."""
    try:
        declared = runtime_declarations(root)
    except (ValueError, TypeError, KeyError, AttributeError):
        # Missing or unrecognizable metadata cannot grant any scanner exceptions.
        return set()
    candidates = []
    for index, path in enumerate(binaries):
        relative = path.relative_to(root).as_posix()
        if relative in declared and not path.name.casefold().startswith("hyperadeshell"):
            candidates.append(dict(id=index, path=str(path), version=declared[relative]))
    if not candidates:
        return set()
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    with tempfile.TemporaryDirectory(prefix="signatures-") as home:
        ids = run([shell, "-NoProfile", "-NonInteractive", "-Command", VERIFY_RUNTIME],
                  home, isolated_env(home), stdin_data=json.dumps(candidates))
    return {binaries[int(i)] for i in ids.splitlines()}


API_FRAGMENT = re.compile(r"(?i)(?<=\w)tab[l]et|tab[l]et(?=\w)")
UPSTREAM_SOURCE = re.compile(
    r"(?i)(?:d:\\a\\_work\\\d+\\s\\(?:artifacts\\(?:bin|obj)|src\\(?:coreclr|Microsoft\.DotNet\.Wpf|vctools)"
    r"|third_party\\edge_webview2\\win\\[^:]+|binaries\\amd64ret)|c:\\__w\\\d+\\s\\msquic\\(?:src|artifacts))\\[^:]+\.(?:pdb|c|cpp|h|hxx)")
CREDENTIAL = re.compile(
    r"(?i)\b(?:sk-[\w-]{12,}|gh[pousr]_\w{16,}|github_pat_\w+|AKIA[A-Z0-9]{16}|bearer\s+[\w.-]{12,})"
    r"|://[^:/\s@]+:[^/\s@]+@|\b(?:password|api[_-]?key|(?:access[_-]?)?token|secret)\s*[:=]\s*[\w.-]{8,}")


_APPHOST_PDB = re.compile(
    r"(?i)d:\\a\\_work\\\d+\\s\\artifacts\\obj\\win-x64\.Release\\corehost\\apphost\\standalone\\apphost\.pdb")


def binary_private(text, runtime, *, apphost=False):
    if CREDENTIAL.search(text):
        return True
    if apphost and _APPHOST_PDB.fullmatch(text):
        return False
    flagged = private_text(text)
    if not runtime or not flagged:
        return bool(flagged)
    # Signed framework metadata includes WPF pen APIs and incidental camel-case
    # fragments. Never normalize the device word in a URL, path or on its own.
    if not re.search(r"[:\\/]", text.removesuffix("/>")):
        text = API_FRAGMENT.sub("<api>", text)
    text = re.sub(r"(?<=>)F[0-9A-F]{64}(?=__Interface)", "<generated>", text)
    if policy.PRIVATE.search(text) or policy.FORBIDDEN_WORD.search(text):
        return True
    # Microsoft embeds its public CI source/PDB names. Do not mistake short
    # binary fragments, WPF pack URIs or escaped line endings for disk paths.
    for match in LOCAL.finditer(text):
        tail = text[match.start():]
        if not (UPSTREAM_SOURCE.fullmatch(tail) or tail.startswith(("k://application:,,,/", "k://siteoforigin:,,,/"))
                or re.fullmatch(r"[a-z]:\\[rn](?:\\n)?\s*\{\d+\}", tail)
                or len(text) <= 10 and re.fullmatch(r"[a-zA-Z]:[/\\]\w[\w+]?(?:\|\w{4})?", tail)):
            return True
    return False


def scan(path, problems=None, label="", *, runtime=False):
    if path.name.lower().endswith(ARCHIVES):
        return
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif b"\0" in raw and path.suffix.lower() in {".exe", ".dll", ".pyd", ".webp", ".png", ".ico", ".woff2"}:
        # Inspect string literals rather than interpreting random bytes as file paths.
        is_apphost = path.name.casefold() == "hyperadeshell.exe"
        for pattern, encoding in ((rb"[ -~]{5,}", "ascii"), (rb"(?:[ -~]\x00){5,}", "utf-16-le")):
            for match in re.finditer(pattern, raw):
                require(not binary_private(match[0].decode(encoding), runtime, apphost=is_apphost),
                        f"local or private text in {path.name}")
        return
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    # A sequence of digits inside a SHA-256 is not a machine name.
    text = re.sub(r"(?i)\b[0-9a-f]{64}\b", "<sha256>", text)
    require(not (policy.PRIVATE.search(text) or policy.FORBIDDEN_WORD.search(text)), f"private text in {path.name}")
    if LOCAL.search(text):
        for suffix, example in PATH_EXAMPLES.items():
            if path.match(suffix) and not any(LOCAL.search(line) for line in text.splitlines() if line != example):
                return
        if problems is None:
            raise ValueError(f"machine path in {path.name}")
        problems.append(f"absolute path in {label}")


def module_stream(path, entry):
    """Apply the installer's download and extraction limits before our independent audit."""
    with open_regular(path) as source:
        data = source.read(ext_cli.MAX_ARCHIVE_BYTES + 1)
    require(len(data) <= ext_cli.MAX_ARCHIVE_BYTES,
            f"module exceeds compressed archive size limit ({ext_cli.MAX_ARCHIVE_BYTES} bytes)")
    require(hashlib.sha256(data).hexdigest() == entry["sha256"], "module SHA-256 differs from registry")
    with tempfile.TemporaryDirectory(prefix="module-") as tmp:
        dest = Path(tmp).resolve()
        try:
            ext_cli.safe_extract(data, path.name, dest, ext_id=entry["id"])
        except ext_cli.ExtCliError as exc:
            raise ValueError(f"module extraction: {exc.code}: {exc}") from exc
        require((dest / "extension.json").is_file(), "missing installed extension.json")
    return io.BytesIO(data)  # Inspect the exact bytes consumed above, including the original wrapper.


@contextmanager
def extract(archive, problems=None, *, module: dict | None = None):
    """Audit raw archive members independently of the module installer's extraction."""
    folder, edition = windows_layout(archive.name)
    with tempfile.TemporaryDirectory(prefix="extract-") as tmp:
        dest = Path(tmp).resolve()
        seen = set()
        total = 0
        zipped = archive.suffix.lower() in {".zip", ".pyz"}
        full = edition == "full"
        win_auth = edition in {"lite", "full"} and os.name == "nt"
        embedded = {}
        binaries = []
        if full or win_auth:
            app = dest / folder
        stream = module_stream(archive, module) if module is not None else None
        with (zipfile.ZipFile(archive) if zipped else tarfile.open(archive, "r:gz", fileobj=stream)) as src:
            for item in (src.infolist() if zipped else src):
                if zipped:
                    name, directory, size = item.orig_filename.replace("\\", "/"), item.is_dir(), item.file_size
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    require(mode in (0, stat.S_IFDIR if directory else stat.S_IFREG), "non-regular ZIP entry")
                else:
                    name, directory, size = item.name, item.isdir(), item.size
                    require("\\" not in name, "backslash in tar member name")
                    # install.sh accepts only files. Only catalog modules publish directory entries.
                    require(item.isfile() or (module is not None and directory), "non-regular tar entry")
                rel = safe_name(name.rstrip("/") if directory else name)
                key = rel.as_posix().casefold()
                require(key not in seen, f"duplicate archive entry: {rel}")
                seen.add(key)
                total += size
                require(0 <= size <= 256 << 20 and total <= 2 << 30 and len(seen) <= 50000,
                        "archive exceeds clean-room limits")
                path = dest / rel
                if directory:
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with (src.open(item) if zipped else src.extractfile(item)) as reader, path.open("xb") as writer:
                    shutil.copyfileobj(reader, writer)
                require(path.stat().st_size == size, f"unexpected extracted size: {rel}")
                if full and path.parent == app / "python":
                    embedded[Path(*rel.parts[1:]).as_posix()] = sha(path)
                elif (full or win_auth) and path.is_relative_to(app) and path.suffix.lower() in {".dll", ".exe"}:
                    binaries.append(path)  # Wait for the complete graph, independent of ZIP order.
                else:
                    scan(path, problems, f"{archive.name}/{rel.as_posix()}")
        if full:
            rows = "".join(f"{key}\0{digest}\n" for key, digest in sorted(embedded.items()))
            require(hashlib.sha256(rows.encode()).hexdigest() == EMBED_TREE_SHA256,
                    "not the official embedded Python 3.12.10 distribution")
        if full or win_auth:
            verified = runtime_assets(app, binaries)
            for path in binaries:
                scan(path, runtime=path in verified)
        require(total, "empty archive")
        yield dest, total


def isolated_env(home):
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "ProgramFiles",
                                     "ProgramFiles(x86)", "ProgramW6432", "DOTNET_ROOT") if k in os.environ}
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_STATE_HOME",
                "XDG_CONFIG_HOME", "TEMP", "TMP", "TMPDIR", "DOTNET_CLI_HOME", "npm_config_cache"):
        env[key] = str(home)
    env.update(DOTNET_CLI_TELEMETRY_OPTOUT="1", npm_config_offline="true", npm_config_update_notifier="false",
               MSBUILDDISABLENODEREUSE="1", DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER="1",
               UseSharedCompilation="false", DOTNET_EnableWriteXorExecute="0")
    return env


def run(cmd, cwd, env, timeout=120, *, stdin_data=None):
    result = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL if stdin_data is None else None,
                            input=stdin_data, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        if "scripts/package-win.ps1" in cmd:
            # PowerShell appends error metadata after the actual throw. Keep its measured byte count.
            size = re.search(r"Uncompressed Lite package must be smaller than \d+ MiB:\s+(\d+)\s+bytes\.",
                             result.stderr + "\n" + result.stdout)
            if size:
                raise WindowsLiteTooLarge(size, "-Commercial" in cmd)
        tail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(f"{Path(cmd[0]).name} exit {result.returncode}: {tail[-1] if tail else 'no output'}")
    return result.stdout


def cold_start(root, kind, *args, embedded=None):
    with tempfile.TemporaryDirectory(prefix="import-") as home:
        # A loader that accidentally looks in cwd must not pass.
        cwd = home if kind == "loader" else root
        python, code = PYTHON, IMPORTS
        if embedded is not None:
            python = [embedded, *PYTHON[1:]]
            code = "import sys\nif sys.version_info[:3] != (3, 12, 10): raise RuntimeError('wrong embedded Python')\n" + code
        run([*python, "-c", code, kind, root, *args], cwd, isolated_env(home), 30)


def build_input(rel):
    require(not rel.anchor and all(builder.plain_segment(p) for p in rel.parts), "unsafe build path")
    path = ROOT / rel
    require(not policy._is_secret_parts(rel.parts) and not policy._is_linked(path, len(rel.parts)),
            "sensitive or indirect build input")
    require(not policy._is_secret_disk(path) and Path(builder._canon_path(path)) == path, "build path alias")
    for part in rel.parts:
        if part != "node_modules":
            builder._reject_sensitive_filename(part, "build input")
            require(part.casefold() not in EXCLUDE - {"tests"}, "forbidden build input")
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            "non-plain build input")
    return path


def stage_windows(work, dest, env):
    require(os.name == "nt", "--include-win requires a Windows build host")
    # package-win.ps1 writes dist/, web-ui/dist and obj/ relative to itself.
    # Run a copy, never the live script in the working tree.
    copy = work / "build"
    deps = build_input(Path("packages/web-ui/node_modules"))
    require(deps.is_dir(), "Windows staging requires existing Web UI build dependencies")
    tracked = subprocess.check_output(["git", "ls-files", "-z", "scripts", "packages", "packaging",
                                       "LICENSE", "THIRD_PARTY_NOTICES.md", "pyproject.toml"], cwd=ROOT)
    # Validate the entire copy set before the first write. Never follow a junction
    # during discovery or let copytree pick up an unvalidated dependency.
    files = [build_input(Path(os.fsdecode(item))) for item in tracked.split(b"\0") if item]
    pending = [deps]
    while pending:
        for child in pending.pop().iterdir():
            path = build_input(child.relative_to(ROOT))
            (pending if path.is_dir() else files).append(path)
    for path in files:
        target = copy / path.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open_regular(path) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
    for commercial in (False, True):
        name = WIN_ROOT + ("-commercial-lite" if commercial else "-lite")
        folder = name if commercial else WIN_ROOT
        run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", "scripts/package-win.ps1",
             "-OutputName", folder, *(["-Commercial"] if commercial else [])], copy, env, 600)
        shutil.make_archive(str(dest / name), "zip", copy / "dist", folder)


def stage(work, args, report, web=None):
    dest = work / "release"
    dest.mkdir()
    env = isolated_env(work)
    if args.include_win:
        stage_windows(work, dest, env)
        web = work / "build/dist" / WIN_ROOT / "web-dist"
    portable = work / "portable"
    cmd = [*PYTHON, ROOT / "scripts/package_portable.py", portable, "--archive", "tar.gz"]
    if web is not None:
        with input_root(web) as source:
            inventory(source, web=True)
            require(builder.is_plain_local(source.path / "index.html", file=True), "missing plain Web UI index.html")
            run([*cmd, "--web-dist", source.path], work, env)
    else:
        if args.allow_demo_only:
            cmd.append("--allow-demo-only")
        run(cmd, work, env)
    shutil.copyfile(portable / "HyperADE-portable.tar.gz", dest / "HyperADE-portable.tar.gz")
    catalog = work / "modules"
    run([*PYTHON, ROOT / "scripts/build_modules.py", "--modules-dir", ROOT / "modules",
         "--out-dir", catalog, "--registry-out", catalog / "registry.json"], work, env)
    if read_catalog(catalog / "registry.json") != read_catalog(ROOT / "modules/registry.json"):
        report["errors"].append("staged registry differs from modules/registry.json")
    # Keep the packager's own hash. Never replace it with a freshly computed expected value.
    sums = (portable / SUMS).read_text(encoding="ascii")
    for path in sorted(dest.iterdir()):
        if path.name != "HyperADE-portable.tar.gz":
            sums += f"{sha(path)}  {path.name}\n"
    (dest / SUMS).write_text(sums, encoding="ascii")
    return dest, catalog


def inventory(root, *, web=False):
    files = {}

    def walk(folder, prefix):
        with os.scandir(folder.scan_path) as entries:
            for entry in entries:
                name = prefix + entry.name
                safe_name(name)
                if web:
                    # Reject even entries that the portable packager would silently omit.
                    builder._reject_sensitive_filename(entry.name, "Web UI input")
                    require(not portable_excluded(entry.name), f"excluded Web UI input: {name}")
                info = folder.file_stat(entry.name)
                require(not builder._is_link_or_reparse(info), f"linked input entry: {name}")
                path = folder.path / entry.name
                if stat.S_ISDIR(info.st_mode):
                    with builder.Directory(path) as child:
                        walk(child, name + "/")
                else:
                    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"not a plain single-link file: {name}")
                    files[name] = path
        folder.same_location()

    with input_root(root) as folder:
        walk(folder, "")
    return files


def checksums(files, partial):
    if SUMS not in files:
        require(partial, f"missing {SUMS}")
        return None
    checked = set()
    for line in files[SUMS].read_bytes().decode("ascii").splitlines():
        entry = re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+\*?([A-Za-z0-9.+_-]+)", line)
        require(entry, "malformed SHA256SUMS entry")
        name = safe_name(entry[2]).as_posix()
        require(name != SUMS and name not in checked and name in files, f"missing or duplicate checksum target: {name}")
        require(sha(files[name]) == entry[1].lower(), "SHA-256 mismatch: " + name)
        checked.add(name)
    missing = sorted(set(files) - {SUMS} - checked)
    require(checked and not missing, f"incomplete SHA256SUMS: {missing[:4]}")
    return len(checked)


def read_catalog(path):
    # Pin the official origin even when the host has configured a private mirror.
    url = ext_cli.RELEASES + "/latest/download/registry.json"
    with open_regular(path) as source:
        try:
            return ext_cli.fetch_catalog(registry_url=url, fetch=lambda _url, limit: source.read(limit + 1))
        except ext_cli.ExtCliError as exc:
            raise ValueError(f"registry.json: {exc.code}") from exc


def registry(files):
    paths = [p for p in files.values() if p.name == "registry.json"]
    require(len(paths) == 1, "expected exactly one registry.json")
    raw = read_catalog(paths[0])
    require(len(raw["modules"]) == 11, "expected 11 registry modules")
    expected = {p.parent.name for p in (ROOT / "modules").glob("*/extension.json")}
    entries = {}
    for row in raw["modules"]:
        mid, version = row["id"], row["version"]
        url = urlsplit(row["url"])
        name = f"hyperade-mod-{mid}-{version}.tar.gz"
        require(mid in expected and url.scheme == "https" and url.hostname and not url.username
                and not url.query and not url.fragment and url.path.endswith("/" + name),
                "invalid module ID or URL")
        entries[name] = row
        expected.remove(mid)
    actual = [p.name for p in files.values() if p.name.startswith("hyperade-mod-")]
    require(not expected and sorted(actual) == sorted(entries), "module set differs from registry")
    return entries


def check_module(path, root, row):
    reject_nested_archives(root)
    directory = root / row["id"]
    require(list(root.iterdir()) == [directory], "module root mismatch")
    files = {p.relative_to(directory).as_posix(): b"" for p in directory.rglob("*") if p.is_file()}
    files["extension.json"] = (directory / "extension.json").read_bytes()
    # Same schema, backend, UI entry and optional style contract as the producer.
    manifest, filename = builder._validate_module(row["id"], files)
    require(path.name == filename, "module filename differs from manifest")
    for field in ("id", "name", "version", "description", "author"):
        require(manifest.get(field, "") == row.get(field, ""), f"registry mismatch: {field}")
    slots = list(dict.fromkeys(slot["kind"] for slot in manifest.get("ui", {}).get("slots", [])))
    require(slots == row.get("slots", []), "registry mismatch: slots")
    require((directory / "LICENSE").is_file() and (directory / "LICENSE").read_bytes().strip(), "missing LICENSE")


def reject_nested_archives(root):
    require(not any(p.is_file() and p.name.lower().endswith(ARCHIVES) for p in root.rglob("*")),
            "unexpected deeper archive nesting")


def check_node(root, path, problems, *, embedded=None):
    sidecar = path.with_name(NODE + ".sha256")
    digest = sha(path)
    require(sidecar.is_file() and sidecar.read_text(encoding="ascii").strip() == digest,
            f"missing or mismatched {NODE}.sha256")
    with extract(path, problems) as (inner, _):
        reject_nested_archives(inner)
        require((inner / "__main__.py").is_file(), "missing node entry point")
        cold_start(inner, "node", embedded=embedded)
    with tempfile.TemporaryDirectory(prefix="zipimport-") as home:
        output = run([*PYTHON, path, "--help"], root, isolated_env(home), 30)
        require("usage:" in output.lower(), "node zipapp did not render CLI help")
    # The installed loader, not a recursive filename match, defines placement.
    # It must open this exact pair without the source builder.
    cold_start(root, "loader", str(path.relative_to(root)), digest, embedded=embedded)


def app_root(name, directory):
    if name.endswith(".tar.gz"):
        require({"manifest.json", "hyperade", "hyperade.py"} <= {p.name for p in directory.iterdir() if p.is_file()},
                "portable root must contain manifest.json, hyperade and hyperade.py")
        return directory, "portable"
    folder, edition = windows_layout(name)
    require(folder, "unexpected Windows archive name")
    require([p.name for p in directory.iterdir()] == [folder] and (directory / folder).is_dir(),
            f"expected exactly one Windows root: {folder}/")
    return directory / folder, edition


def read_manifest(root, edition):
    # Production decode_json rejects duplicate keys at every nesting level.
    limit = 32 << 20 if edition == "portable" else 1024
    with (root / "manifest.json").open("rb") as source:
        marker = decode_json(source.read(limit + 1), max_bytes=limit)
    require(isinstance(marker, dict) and marker.get("edition") == edition
            and type(marker.get("commercial")) is bool, "invalid artifact edition marker")
    if edition == "portable":
        require(type(marker.get("file_count")) is int and type(marker.get("total_bytes")) is int
                and isinstance(marker.get("files"), list), "invalid portable manifest totals")
    else:
        require(marker.keys() == {"edition", "commercial"}, "unexpected Windows edition marker fields")
    return marker


def check_sprites(root, commercial):
    folders = [p for p in root.rglob("*") if p.name.casefold() == "sprites" and p.parent.name.casefold() == "theme"]
    if commercial:
        require(not folders, "commercial distribution contains non-commercial sprites")
    else:
        sprites = root / "web-dist/theme/sprites"
        require(folders == [sprites] and (sprites / "LICENSE.md").is_file()
                and len([p for p in sprites.glob("*.webp") if p.is_file()]) == 28
                and len(list(sprites.rglob("*.webp"))) == 28, "expected 28 Standard sprites and LICENSE.md")


def check_windows(root, edition):
    def required(names):
        for filename in names:
            require((root / filename).is_file() and (root / filename).stat().st_size, "missing Windows " + filename)

    required(["HyperADEShell.exe", "HyperADEShell.dll", "HyperADEShell.deps.json", "HyperADEShell.runtimeconfig.json",
              "Microsoft.Web.WebView2.Core.dll", "Microsoft.Web.WebView2.Wpf.dll"])
    loaders = [root / "WebView2Loader.dll", root / "runtimes/win-x64/native/WebView2Loader.dll"]
    require(any(p.is_file() and p.stat().st_size for p in loaders), "missing WebView2Loader.dll")
    if edition == "lite":
        required(["hub/adapters.zip"])
        runtime = re.compile(r"python(?:w|\d+)?(?:\.(?:exe|dll|zip|_pth))?|dotnet(?:\.exe)?|"
                             r"(?:coreclr|clrjit|hostfxr|hostpolicy|PresentationFramework|System\.Private\.CoreLib)\.dll",
                             re.I)
        require(not any(runtime.fullmatch(p.name) for p in root.rglob("*")), "Lite includes Python or .NET runtime")
    else:
        required(["coreclr.dll", "PresentationFramework.dll", "python/python.exe", "python/python312.dll",
                  "python/python312.zip", "python/python312._pth", "python/LICENSE.txt", "python/_sqlite3.pyd",
                  "python/sqlite3.dll"])
        python = root / "python"
        lines = (python / "python312._pth").read_text(encoding="utf-8-sig").splitlines()
        require([s.strip() for s in lines if s.strip() and not s.lstrip().startswith("#")] == ["python312.zip", "."]
                and not any(p.is_dir() for p in python.iterdir()), "invalid embedded Python search path")
        require(sha(python / "python312.zip") == STDLIB_SHA256, "not the official embedded Python 3.12.10 stdlib")


def verify_app(name, root, row, problems, demo_only):
    def check(condition, diagnostic):
        if not condition:
            problems.append(name + ": " + diagnostic)

    root, edition = app_root(name, root)
    manifest = read_manifest(root, edition)
    commercial = manifest["commercial"]
    if name != "HyperADE-portable.tar.gz":
        require(("-commercial-" in name) == commercial, "artifact name differs from commercial marker")
    row.update(edition=edition, commercial=commercial)
    if edition == "portable" and demo_only and not (root / "web-dist").exists():
        row["demo_only"] = True
        if commercial:
            check_sprites(root, commercial)
    else:
        check((root / "web-dist/index.html").is_file(), "missing web-dist/index.html")
        check_sprites(root, commercial)
    check((root / "LICENSE").is_file(), "missing LICENSE")
    notices = root / "THIRD_PARTY_NOTICES.md"
    check(notices.is_file() and PREACT.search(notices.read_text(encoding="utf-8-sig")),
          "missing Preact copyright text in THIRD_PARTY_NOTICES.md")
    if edition == "portable":
        members = {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file()}
        members.pop("manifest.json")
        require(len(members) == manifest["file_count"] == len(manifest["files"])
                and sum(p.stat().st_size for p in members.values()) == manifest["total_bytes"],
                "portable manifest totals differ")
        for entry in manifest["files"]:
            path = members.pop(entry["path"])
            require(type(entry["size"]) is int and entry["size"] == path.stat().st_size and entry["sha256"] == sha(path),
                    "portable manifest hash or size mismatch: " + path.name)
    else:
        check_windows(root, edition)
    nodes = list(root.rglob(NODE))
    sides = list(root.rglob(NODE + ".sha256"))
    check(len(nodes) == len(sides) == 1, f"expected one prebuilt {NODE} with {NODE}.sha256, found {len(nodes)} node archives")
    for nested in root.rglob("*"):
        if edition == "full" and nested.relative_to(root).as_posix() == "python/python312.zip":
            continue  # Already authenticated by check_windows, including every stdlib .pyc.
        if nested.is_file() and nested.name != NODE and nested.name.lower().endswith(ARCHIVES):
            require(edition == "lite" and nested == root / "hub/adapters.zip", "unexpected nested application archive")
            with extract(nested, problems) as (inner, _):
                reject_nested_archives(inner)
                require(all(p.suffix == ".py" for p in inner.rglob("*") if p.is_file()), "non-source Lite adapter")
    embedded = root / "python/python.exe" if edition == "full" else None
    cold_start(root, "hub", embedded=embedded)
    row["imports"] = "PASS"
    if len(nodes) == 1:
        check_node(root, nodes[0], problems, embedded=embedded)
        row["node"] = "PASS"


def release_assets(files):
    installers = [name for name in files if name.endswith("-Setup.exe")]
    require(len(installers) == 2, "expected both Windows installers")
    match = re.fullmatch(r"HyperADE-([0-9][\w.+-]*)-win-x64-(Full|Lite)-Setup\.exe", installers[0])
    require(match, "invalid installer name")
    version = match[1]
    prefix = f"HyperADE-v{version}-"
    expected = {prefix + "win-x64-" + kind + ".zip" for kind in ("lite", "full", "commercial-lite", "commercial-full")}
    expected.update(prefix + kind + ".tar.gz" for kind in ("portable", "commercial-portable"))
    expected.update(f"HyperADE-{version}-win-x64-{kind}-Setup.exe" for kind in ("Full", "Lite"))
    expected.add("hyperade.rb")
    require(set(files) == expected | {SUMS}, "asset set differs from release.yml")
    template = (ROOT / "packaging/homebrew/hyperade.rb.tmpl").read_bytes()
    digest = sha(files[prefix + "commercial-portable.tar.gz"])
    formula = template.replace(b"{{VERSION}}", version.encode()).replace(b"{{SHA256}}", digest.encode())
    actual = files["hyperade.rb"].read_bytes()
    require(b"{{" not in actual and actual.replace(b"\r\n", b"\n") == formula.replace(b"\r\n", b"\n"),
            "hyperade.rb differs from rendered Homebrew template")
    for name in installers:
        with files[name].open("rb") as stream:
            require(stream.read(2) == b"MZ" and stream.read(1), "invalid Windows installer")


def verify(root, catalog, args, report):
    files = inventory(root)
    report["checksums"] = checksums(files, args.allow_partial)
    if report["checksums"] is None:
        report["notes"].append("No SHA256SUMS.txt supplied (partial mode).")
    # A combined directory has one exhaustive checksum file. An independent
    # catalog is authenticated by registry.json plus its own sums if supplied.
    modules = {key: p for key, p in files.items() if p.name == "registry.json" or p.name.startswith("hyperade-mod-")}
    if not args.allow_partial and not args.stage_isolated:
        release_assets({key: path for key, path in files.items() if key not in modules})
    if catalog:
        require(not modules, "catalog supplied twice")
        modules = inventory(catalog)
        if SUMS in modules:
            report["module_checksums"] = checksums(modules, False)
            modules.pop(SUMS)
        require(modules, "empty module directory")
    if not args.allow_partial and not args.stage_isolated:
        require(modules, "missing module catalog in full release")
    entries = registry(modules) if modules else {}
    if modules:
        require(len(modules) == len(entries) + 1, "unexpected files in module catalog")
        report["modules"] = len(entries)
        if catalog:
            files.update({"modules/" + key: path for key, path in modules.items()})
    for path in files.values():
        if not path.name.lower().endswith(ARCHIVES):
            scan(path)
    problems = report["errors"]
    for name, path in sorted(files.items()):
        if not name.lower().endswith(ARCHIVES):
            continue
        row = {"archive": name, "archive_bytes": path.stat().st_size}
        report["artifacts"].append(row)
        prior = len(problems)
        try:
            entry = entries.get(path.name)
            with extract(path, problems, module=entry) as (directory, size):
                row["extracted_bytes"] = size
                if entry is not None:
                    row["edition"] = "module"
                    check_module(path, directory, entry)
                else:
                    verify_app(name, directory, row, problems, args.allow_demo_only)
        except WindowsVerificationBlocked as exc:
            row.update(status="BLOCKED", edition=exc.edition, commercial=exc.commercial, reason=str(exc))
            continue
        except (ValueError, OSError, KeyError, TypeError, tarfile.TarError, zipfile.BadZipFile,
                subprocess.SubprocessError) as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
        row["status"] = "FAIL" if len(problems) != prior else "DEMO_ONLY" if row.get("demo_only") else "PASS"
        if row.get("demo_only"):
            report["demo_only"] = True
            report["notes"].append(f"DEMO_ONLY: {name} has no Web UI; not a release candidate.")
    apps = report["artifacts"]
    if not any(row.get("edition") == "portable" for row in apps):
        problems.append("missing portable archive")
    for commercial in (False, True):
        kind = "Commercial" if commercial else "Standard"
        lite = [row for row in apps if row.get("edition") == "lite" and row["commercial"] == commercial]
        if not lite and (not args.allow_partial or args.include_win):
            problems.append(f"missing Windows {kind} Lite ZIP")
        for row in lite:
            if "extracted_bytes" in row:
                print(f"Windows {kind} Lite: {row['extracted_bytes']} extracted bytes; "
                      f"{row['archive_bytes']} ZIP bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bundle-dir", type=Path, help="Trusted release assets, not an unpacked installation")
    mode.add_argument("--stage-isolated", action="store_true")
    parser.add_argument("--modules-dir", type=Path, help="Separate registry.json and 11 module archives")
    parser.add_argument("--web-dist", type=Path, help="Prebuilt Web UI for isolated portable staging")
    parser.add_argument("--include-win", action="store_true", help="Build both Windows Lite editions in a temporary copy")
    parser.add_argument("--allow-partial", action="store_true", help="Permit a portable subset and absent checksum file")
    parser.add_argument("--allow-demo-only", action="store_true", help="Explicitly allow a non-release portable without Web UI")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if args.include_win and not args.stage_isolated:
        parser.error("--include-win requires --stage-isolated")
    if args.modules_dir and args.stage_isolated:
        parser.error("--stage-isolated builds its own module catalog")
    if args.web_dist and (not args.stage_isolated or args.include_win):
        parser.error("--web-dist requires --stage-isolated without --include-win")
    with ExitStack() as opened:
        try:
            inputs = tuple(opened.enter_context(input_root(path)) if path is not None else None
                           for path in (args.bundle_dir, args.modules_dir, args.web_dist))
            if args.json:
                validate_output(args.json, inputs)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        return check_release(args, inputs)


@contextmanager
def release_workspace(include_win, report):
    work = tempfile.TemporaryDirectory(prefix="release-")
    try:
        yield Path(work.name).resolve()
    finally:
        # A lingering Roslyn handle must not replace the staging or verification exception.
        for delay in (0.2, 0.5, None):
            try:
                work.cleanup()
                break
            except OSError as exc:
                if not include_win or getattr(exc, "winerror", None) not in (5, 32, 33, 145):
                    report["errors"].append(f"release cleanup: {exc}")
                    break
                if delay is None:
                    report["notes"].append(f"Windows build temp cleanup still blocked (WinError {exc.winerror})")
                else:
                    sleep(delay)


def check_release(args, inputs):
    root, catalog, web = inputs
    report = dict(artifacts=[], errors=[], notes=[])
    try:
        with release_workspace(args.include_win, report) as work:
            if args.stage_isolated:
                root, catalog = stage(work, args, report, web)
            verify(root, catalog, args, report)
    except WindowsLiteTooLarge as exc:
        report["windows_build"] = dict(status="FAIL", edition="lite", commercial=exc.commercial,
                                        extracted_bytes=exc.extracted_bytes, limit_bytes=6 << 20)
        report["errors"].append(str(exc))
    except (ValueError, OSError, KeyError, TypeError, tarfile.TarError, zipfile.BadZipFile,
            subprocess.SubprocessError) as exc:
        report["errors"].append(f"{type(exc).__name__}: {exc}")
    for note in report["notes"]:
        print("NOTE:", note)
    for problem in report["errors"]:
        print("FAIL:", problem)
    blocked = [row for row in report["artifacts"] if row.get("status") == "BLOCKED"]
    for row in blocked:
        print(f"BLOCKED: {row['archive']}: {row['reason']}")
    if report["errors"]:
        report["status"] = "FAIL"
    elif blocked:
        report["status"] = "BLOCKED"
    else:
        report["status"] = "DEMO_ONLY" if report.get("demo_only") else "PASS"
    print(f"{report['status']}: {len(report['artifacts'])} archives, {report.get('checksums') or 0} checksums, "
          f"{len(report['errors'])} errors, {len(blocked)} blocked")
    if args.json:
        write_report(args.json, report, inputs)
    return int(report["status"] in {"FAIL", "BLOCKED"})


if __name__ == "__main__":
    raise SystemExit(main())
