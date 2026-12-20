using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Channels;
using Microsoft.Win32.SafeHandles;

namespace HyperADE.DesktopShell;

internal sealed class Backend(int port, bool demo, bool externalHubOnly = false, int externalHubWaitSeconds = 15) : IDisposable
{
    internal const string TokenHeader = "X-HyperADE-Token";
    internal const string SessionCookie = "hyperade_session";
    internal Uri Origin { get; } = new($"http://127.0.0.1:{port}/");
    private readonly HttpClient http = LocalClient(new SocketsHttpHandler());
    private Process? child;
    private HubJob? job;
    private HubDiagnostics? diagnostics;
    private Task errorDrain = Task.CompletedTask;
    private bool ownsHub;
    internal bool BrowserVerified { get; private set; }
    internal bool OwnsHub => ownsHub;
    internal bool ExternalHubOnly => externalHubOnly;
    internal bool OwnedHubExited => ownsHub && child?.HasExited != false;
    internal string? LastHubError => diagnostics?.LastError ??
        (child is { HasExited: true } exited ? $"Hub 已退出（退出码 {exited.ExitCode}）。" : null);
    internal event Action? HubExited;

    private static HttpClient LocalClient(SocketsHttpHandler handler)
    {
        handler.UseProxy = handler.AllowAutoRedirect = handler.UseCookies = false;
        return new HttpClient(handler) { Timeout = TimeSpan.FromMilliseconds(1500), MaxResponseContentBufferSize = 4096 };
    }

    internal async Task StartAsync(CancellationToken ct)
    {
        BrowserVerified = false;
        if (externalHubOnly)
        {
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
            deadline.CancelAfter(TimeSpan.FromSeconds(externalHubWaitSeconds));
            try
            {
                ct.ThrowIfCancellationRequested();
                while (await Healthy(http, deadline.Token) is null)
                    await Task.Delay(250, deadline.Token);
                deadline.Token.ThrowIfCancellationRequested();
                ownsHub = false;
                return;
            }
            catch (OperationCanceledException) when (deadline.IsCancellationRequested && !ct.IsCancellationRequested)
            {
                throw new InvalidOperationException($"等待本机外部 Hub（{Origin.Authority}）超时。请启动或检查外部 Hub 服务后重试。");
            }
        }
        // A browser retry must not turn our live child into an external Hub or start a second one.
        if (OwnsHub && !OwnedHubExited) { FindHub(); return; }
        if (child is not null || job is not null) await StopOwnedHubAsync();
        diagnostics = null;
        ct.ThrowIfCancellationRequested();
        bool ready = await Healthy(http, ct) is not null;
        ct.ThrowIfCancellationRequested();
        if (ready) { ownsHub = false; return; }
        try { await StartChildAsync(ct); }
        catch (Exception ex)
        {
            if (child is not null || job is not null) await StopOwnedHubAsync();
            if (ct.IsCancellationRequested || LastHubError is not { } detail) throw;
            throw new InvalidOperationException($"{ex.Message} {detail}", ex);
        }
        if (!ownsHub) diagnostics = null; // A verified external Hub won the port.
    }

    private async Task StartChildAsync(CancellationToken ct)
    {
        var (root, imports, webDist) = FindHub();
        var start = new ProcessStartInfo(FindPython(root))
        {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, StandardInputEncoding = new UTF8Encoding(false),
            RedirectStandardError = true, StandardErrorEncoding = new UTF8Encoding(false)
        };
        start.Environment["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false";
        // Stay inert until assigned to the job. If the shell dies before assignment,
        // closing its end of the stdin pipe exits the bootstrap without starting a Hub.
        // Embeddable Python ignores PYTHONPATH. Pass absolute import roots separately
        // from Hub arguments; consume the JSON before invoking the Hub entry point.
        const string bootstrap = """
            import sys
            if sys.stdin.buffer.readline() != b'go\n':
                raise SystemExit(0)

            import json, runpy
            imports = json.loads(sys.argv.pop(1))
            sys.path[:0] = imports
            if "--demo" not in sys.argv[1:]:
                import os
                from pathlib import Path
                from hyperade_ops_dx.crypto_env import resolve_hub_python

                data_dir = Path(sys.argv[sys.argv.index("--data-dir") + 1])
                py, flags = resolve_hub_python(data_dir)
                if "-S" not in flags or os.path.normcase(py) != os.path.normcase(sys.executable):
                    import subprocess
                    # The job already owns this process. Inherit stdin for EOF, not a second "go".
                    child_bootstrap = (
                        "import json, runpy, sys; sys.path[:0] = json.loads(sys.argv.pop(1)); "
                        "runpy.run_module('hyperade_ops_dx.launcher', run_name='__main__', alter_sys=True)"
                    )
                    proc = subprocess.run(
                        [py, *flags, "-X", "utf8", "-c", child_bootstrap, json.dumps(imports), *sys.argv[1:]],
                        shell=False,
                    )
                    raise SystemExit(proc.returncode)
            runpy.run_module('hyperade_ops_dx.launcher', run_name='__main__', alter_sys=True)
            """;
        foreach (string arg in new[] { "-I", "-S", "-B", "-X", "utf8", "-c", bootstrap, JsonSerializer.Serialize(imports),
            "--listen", Origin.Authority, "--parent-stdin", "--data-dir", Path.Combine(Program.DataDirectory, "hub-data") })
            start.ArgumentList.Add(arg);
        start.ArgumentList.Add("--web-dist");
        start.ArgumentList.Add(webDist);
        if (demo) start.ArgumentList.Add("--demo");
        job = new HubJob();
        child = Process.Start(start) ?? throw new InvalidOperationException("Could not start Python.");
        diagnostics = new HubDiagnostics();
        errorDrain = diagnostics.CaptureAsync(child.StandardError, Path.Combine(Program.DataDirectory, "hub-data"));
        job.Add(child);
        ownsHub = true;
        child.Exited += OnChildExited;
        child.EnableRaisingEvents = true;
        child.StandardInput.Write("go\n");
        child.StandardInput.Flush();

        var timer = Stopwatch.StartNew();
        bool ready;
        while (timer.Elapsed < TimeSpan.FromSeconds(12) && !child.HasExited)
        {
            ready = await Healthy(http, ct) is not null;
            ct.ThrowIfCancellationRequested();
            if (ready && !child.HasExited) return;
            await Task.Delay(150, ct);
        }
        string failure = child.HasExited ? $"Hub 已退出（退出码 {child.ExitCode}）。" : "等待 Hub 启动超时。";
        try
        {
            // An external Hub may have won the port while our child exited.
            ready = child.HasExited && await Healthy(http, ct) is not null;
            ct.ThrowIfCancellationRequested();
        }
        finally { await StopOwnedHubAsync(); }
        if (ready) return;
        throw new InvalidOperationException($"{failure}无法在 {Origin.Authority} 验证本机 Hub，请检查服务和端口。");
    }

    private void OnChildExited(object? sender, EventArgs args)
    {
        if (ReferenceEquals(child, sender)) HubExited?.Invoke();
    }

    internal async Task RestartAsync(CancellationToken ct)
    {
        if (!OwnsHub) throw new InvalidOperationException("An external Hub cannot be restarted by the shell.");
        await StopOwnedHubAsync();
        ct.ThrowIfCancellationRequested();
        await StartAsync(ct);
    }

    private HttpClient PinnedClient()
    {
        int opened = 0;
        // One HTTP/1.1 transport for proof and ticket. A dropped connection must
        // fail closed; an unverified replacement must never receive the token.
        return LocalClient(new SocketsHttpHandler
        {
            ConnectCallback = async (_, cancel) =>
            {
                if (Interlocked.Exchange(ref opened, 1) != 0)
                    throw new IOException("The verified Hub connection closed.");
                var socket = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp) { NoDelay = true };
                try
                {
                    await socket.ConnectAsync(IPAddress.Loopback, port, cancel);
                    return new NetworkStream(socket, ownsSocket: true);
                }
                catch { socket.Dispose(); throw; }
            }
        });
    }

    internal async Task<UpdateOffer> PrepareUpdateAsync(string version, CancellationToken ct)
    {
        if (!OwnsHub || OwnedHubExited || demo) throw new InvalidOperationException("只有本窗口托管的真实 Hub 可以执行更新。");
        using var client = PinnedClient();
        client.Timeout = TimeSpan.FromSeconds(150);
        using var proofTimeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        proofTimeout.CancelAfter(5000);
        string token = await Healthy(client, proofTimeout.Token) ?? throw new InvalidOperationException("无法验证本机 Hub。");
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(Origin, "/api/system/update/apply"));
        request.Headers.Add(TokenHeader, token);
        request.Content = new StringContent(JsonSerializer.Serialize(new { target_version = version }), Encoding.UTF8, "application/json");
        using var response = await client.SendAsync(request, ct);
        if (response.StatusCode != HttpStatusCode.OK)
        {
            using var problem = JsonDocument.Parse(await response.Content.ReadAsByteArrayAsync(ct));
            string code = problem.RootElement.TryGetProperty("error", out var value) ? value.GetString() ?? "" : "";
            throw new InvalidOperationException(code switch
            {
                "update_origin_denied" => "GitHub 下载跳转不在允许的域名内，已停止。",
                "update_checksum_mismatch" => "SHA-256 校验不通过，已停止。",
                "check_update_first" => "更新信息已过期，请重新检查。",
                "source_update_manual_only" => "源码工作区不支持自动覆盖。",
                _ => "更新文件未完成下载或校验，当前版本未改变。",
            });
        }
        var result = UpdateCoordinator.DecodeOffer(await response.Content.ReadAsByteArrayAsync(ct));
        if (result?.Version != version || result.Status != "ready_for_shell") throw new InvalidDataException("更新回执无效。");
        return result;
    }

    internal async Task<string> BrowserSessionAsync(CancellationToken ct)
    {
        using var client = PinnedClient();
        string token = await Healthy(client, ct) ?? throw new InvalidOperationException("The Hub could not be verified for browser sign-in.");
        using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(Origin, "/api/browser/ticket"));
        request.Headers.Add(TokenHeader, token);
        using var response = await client.SendAsync(request, ct);
        string ticket = await response.Content.ReadAsStringAsync(ct);
        if (response.StatusCode != HttpStatusCode.OK || !IsHexCredential(ticket))
            throw new InvalidOperationException("The Hub did not issue a valid browser ticket.");
        // Claim on the same pinned, verified socket, not from page JavaScript.
        using var claim = await client.GetAsync(new Uri(Origin, "/?ticket=" + ticket), ct);
        if (claim.StatusCode != HttpStatusCode.Found || !claim.Headers.TryGetValues("Set-Cookie", out var cookies) ||
            cookies.ToArray() is not [var raw] || !raw.StartsWith(SessionCookie + "=", StringComparison.Ordinal))
            throw new InvalidOperationException("The Hub did not confirm browser sign-in.");
        string session = raw[(SessionCookie.Length + 1)..].Split(';', 2)[0];
        if (!IsHexCredential(session)) throw new InvalidOperationException("Invalid Hub session receipt.");
        if (OwnedHubExited)
        {
            await StopOwnedHubAsync();
            diagnostics = null;
            ownsHub = false;
        }
        BrowserVerified = true;
        return session;
    }

    private async Task<string?> Healthy(HttpClient client, CancellationToken ct)
    {
        try
        {
            var token = ReadToken(Path.Combine(Program.DataDirectory, "loopback.token"));
            if (token is null) return null;
            string nonce = Convert.ToHexString(RandomNumberGenerator.GetBytes(24)).ToLowerInvariant();
            using var request = new HttpRequestMessage(HttpMethod.Get, new Uri(Origin, "/api/health"));
            request.Headers.Add("X-HyperADE-Nonce", nonce);
            using var response = await client.SendAsync(request, ct);
            if (response.StatusCode != HttpStatusCode.OK ||
                !response.Headers.TryGetValues("X-HyperADE-Proof", out var values) ||
                values.ToArray() is not [var proof] || proof.Length != 64 || !proof.All(Uri.IsHexDigit)) return null;
            byte[] expected = HMACSHA256.HashData(Encoding.ASCII.GetBytes(token), Encoding.ASCII.GetBytes("hyperade-health:" + nonce));
            if (!CryptographicOperations.FixedTimeEquals(expected, Convert.FromHexString(proof))) return null;
            using var json = JsonDocument.Parse(await response.Content.ReadAsByteArrayAsync(ct));
            var body = json.RootElement;
            return body.ValueKind == JsonValueKind.Object &&
                body.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True &&
                body.TryGetProperty("service", out var service) && service.ValueKind == JsonValueKind.String &&
                service.GetString() == "hyperade-hub" &&
                body.TryGetProperty("shell_protocol", out var protocol) && protocol.ValueKind == JsonValueKind.Number &&
                protocol.TryGetInt32(out int version) && version == 1 ? token : null;
        }
        catch (Exception ex) when (!ct.IsCancellationRequested &&
            ex is IOException or UnauthorizedAccessException or HttpRequestException or OperationCanceledException or JsonException)
        { return null; }
    }

    internal static string? ReadToken(string path)
    {
        using var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
        Span<byte> bytes = stackalloc byte[65];
        if (file.ReadAtLeast(bytes, bytes.Length, throwOnEndOfStream: false) != 64) return null;
        string token = Encoding.ASCII.GetString(bytes[..64]);
        return IsHexCredential(token) ? token : null;
    }

    private static bool IsHexCredential(string value) => value.Length == 64 && value.All(Uri.IsHexDigit);

    private static string FindPython(string root)
    {
        string? configured = Environment.GetEnvironmentVariable("HYPERADE_PYTHON");
        if (configured is not null && Path.IsPathFullyQualified(configured) && File.Exists(configured)) return configured;
        string bundled = Path.Combine(root, "python", "python.exe");
        if (File.Exists(bundled)) return bundled;
        foreach (var entry in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            string folder = entry.Trim().Trim('"');
            if (!Path.IsPathFullyQualified(folder)) continue;
            string candidate = Path.Combine(folder, "python.exe");
            if (CanRunPython(candidate)) return candidate;
        }
        string installs = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Python");
        if (Directory.Exists(installs))
        {
            string? latest = Directory.EnumerateDirectories(installs, "Python3*")
                .Select(dir => (Exe: Path.Combine(dir, "python.exe"), Minor: PythonMinor(dir)))
                .Where(item => item.Minor >= 10 && File.Exists(item.Exe))
                .OrderByDescending(item => item.Minor).ThenBy(item => item.Exe.Length)
                .Select(item => item.Exe).FirstOrDefault(CanRunPython);
            if (latest is not null) return latest;
        }
        throw new InvalidOperationException("找不到 Python。请从 GitHub Releases 下载免装 Python 和 .NET 的 Full 完整包，或安装 Python 3.10 及以上版本后重试。");
    }

    internal static bool CanRunPython(string candidate)
    {
        if (!File.Exists(candidate)) return false;
        try
        {
            var probe = new ProcessStartInfo(candidate) { UseShellExecute = false, CreateNoWindow = true };
            probe.Environment["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false";
            // Store aliases and App Installer placeholders can both be zero-byte
            // entries. With arguments the placeholder exits without opening Store.
            foreach (string arg in new[] { "-I", "-S", "-B", "-c",
                "import sys; raise SystemExit(73 if sys.version_info >= (3, 10) else 1)" })
                probe.ArgumentList.Add(arg);
            using var process = Process.Start(probe);
            if (process is null) return false;
            if (process.WaitForExit(900)) return process.ExitCode == 73;
            try { process.Kill(entireProcessTree: true); }
            catch (InvalidOperationException) { } // Exited after the timeout.
        }
        catch (Exception ex) when (ex is Win32Exception or InvalidOperationException or UnauthorizedAccessException) { }
        return false;
    }

    private static int PythonMinor(string folder)
    {
        string name = Path.GetFileName(folder);
        if (!name.StartsWith("Python3", StringComparison.OrdinalIgnoreCase)) return 0;
        return int.TryParse(new string(name.Skip(7).TakeWhile(char.IsAsciiDigit).ToArray()), out int minor) ? minor : 0;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileInfoByHandle
    {
        public FileAttributes Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Created, Accessed, Written;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        nint security, FileMode mode, uint flags, nint template);

    [DllImport("kernel32.dll", ExactSpelling = true)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle file, out FileInfoByHandle info);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint GetFinalPathNameByHandleW(SafeFileHandle file, StringBuilder path, int capacity, uint flags);

    private static SafeFileHandle OpenPlain(string path, bool directory)
    {
        // OPEN_REPARSE_POINT | BACKUP_SEMANTICS: inspect the entry itself, never its target.
        string expected = @"\\?\" + path;
        var actual = new StringBuilder(expected.Length + 1);
        var file = CreateFileW(expected, directory ? 0u : 0x80000000u,
            directory ? FileShare.ReadWrite : FileShare.Read, 0, FileMode.Open, 0x02200000, 0);
        if (!file.IsInvalid && GetFileInformationByHandle(file, out var info) &&
            (info.Attributes & (FileAttributes.ReparsePoint | FileAttributes.Device | FileAttributes.Directory)) ==
                (directory ? FileAttributes.Directory : 0) && (directory || info.Links == 1) &&
            GetFinalPathNameByHandleW(file, actual, actual.Capacity, 0) == expected.Length &&
            expected.Equals(actual.ToString(), StringComparison.OrdinalIgnoreCase)) return file;
        file.Dispose();
        throw new InvalidDataException();
    }

    internal static string[] ValidateWebDist(string webDist)
    {
        // Keep parents open without FILE_SHARE_DELETE through the reads, including the dist ancestors.
        var parents = new Dictionary<string, SafeFileHandle>();
        void Pin(string path)
        {
            if (!parents.ContainsKey(path)) parents.Add(path, OpenPlain(path, true));
        }
        static bool Unreadable(Exception ex) => ex is IOException or UnauthorizedAccessException or ArgumentException
            or InvalidDataException or NotSupportedException;
        try
        {
            if (webDist.Split('/', '\\').Contains("..")) throw new InvalidDataException();
            string root = Path.GetFullPath(webDist);
            string path = Path.GetPathRoot(root)!;
            if (path.Length != 3 || path[1] != ':') throw new InvalidDataException();
            Pin(path);
            foreach (string part in root[path.Length..].Split('\\', StringSplitOptions.RemoveEmptyEntries))
            {
                path = Path.Combine(path, part);
                Pin(path);
            }
            using var index = new FileStream(OpenPlain(Path.Combine(root, "index.html"), false), FileAccess.Read);
            using var reader = new StreamReader(index, new UTF8Encoding(false, true));
            var missing = new List<string>();
            foreach (string name in EntryScripts(reader.ReadToEnd()).Distinct())
            {
                try
                {
                    if (name.Contains(':') || name.Contains('\\') || name.EndsWith('/')) throw new InvalidDataException();
                    string parent = root;
                    var parts = name.Split('/', StringSplitOptions.RemoveEmptyEntries);
                    if (parts.Length == 0 || parts.Contains("..")) throw new InvalidDataException();
                    foreach (string part in parts[..^1])
                    {
                        if (part == ".") continue;
                        parent = Path.Combine(parent, part);
                        Pin(parent);
                    }
                    using var file = new FileStream(OpenPlain(Path.Combine(parent, parts[^1]), false), FileAccess.Read);
                    if (file.ReadByte() < 0) throw new InvalidDataException();
                }
                catch (Exception ex) when (Unreadable(ex)) { missing.Add(name.Length == 0 ? "index.html" : name); }
            }
            return missing.ToArray();
        }
        catch (Exception ex) when (Unreadable(ex)) { return ["index.html"]; }
        finally { foreach (var parent in parents.Values) parent.Dispose(); }
    }

    private static IEnumerable<string> EntryScripts(string html)
    {
        // Consume whole tags and quoted values so comments, data-src and attribute text aren't scripts.
        const RegexOptions options = RegexOptions.IgnoreCase | RegexOptions.CultureInvariant |
            RegexOptions.Singleline | RegexOptions.NonBacktracking;
        const string tags = """<!--.*?-->|<(?<tag>[a-z][\w:.-]*)(?<attrs>(?:"[^"]*"|'[^']*'|[^"'<>])*)>""";
        const string attrs = """(?:"[^"]*"|'[^']*')|\ssrc\s*=\s*(?:"(?<src>[^"]*)"|'(?<src>[^']*)'|(?<src>[^\s"'<>]+))""";
        var openings = new Regex(tags, options);
        int offset = 0;
        while (openings.Match(html, offset) is { Success: true } tag)
        {
            offset = tag.Index + tag.Length;
            string element = tag.Groups["tag"].Value.ToLowerInvariant();
            if (element is not ("script" or "noscript" or "style")) continue;
            // Ignore raw text (including tag-like JS strings) and the no-JS fallback.
            var end = new Regex($@"</{element}\s*>", options).Match(html, offset);
            offset = end.Success ? end.Index + end.Length : html.Length;
            if (element != "script") continue;
            foreach (Match attr in Regex.Matches(tag.Groups["attrs"].Value, attrs, options))
            {
                string src = WebUtility.HtmlDecode(attr.Groups["src"].Value).Trim();
                if (src.Length == 0 || Regex.IsMatch(src, @"^(?:https?:|data:|blob:|//)", options)) continue;
                yield return Uri.UnescapeDataString(src.Split('?', '#')[0]).TrimStart('/');
            }
        }
    }

    private static (string Root, string[] Imports, string WebDist) FindHub()
    {
        static bool IsHub(string dir) => Directory.Exists(Path.Combine(dir, "hyperade_hub_gateway"));
        static string RequireWebDist(string path)
        {
            var missing = ValidateWebDist(path);
            if (missing.Length != 0)
                throw new InvalidDataException($"前端入口文件缺失、不可读或路径不安全：{string.Join("、", missing)}。请重新构建前端或恢复完整安装包。");
            return path;
        }
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir is not null; dir = dir.Parent)
        {
            string packages = Path.Combine(dir.FullName, "packages");
            string hub = Path.Combine(dir.FullName, "hub");
            if (IsHub(hub))
            {
                string webDist = RequireWebDist(Path.Combine(dir.FullName, "web-dist"));
                string adapters = Path.Combine(hub, "adapters.zip");
                return (dir.FullName, File.Exists(adapters) ? [hub, adapters] : [hub], webDist);
            }
            if (!IsHub(Path.Combine(packages, "hub-gateway"))) continue;
            string[] roots = ["protocol", "loopback-auth", "mesh-auth", "drop-v2", "artifact-sandbox", "adapters/base",
                "adapters/codex", "adapters/acp", "adapters/agy-acp", "adapters/claude-code", "adapters/pi-rpc",
                "adapters/dsh", "node-agent", "hub-gateway", "notify", "git-diff", "git-ops", "state-store", "qr-svg", "ops-dx", "ephemeral-worker"];
            string web = Path.Combine(packages, "web-ui", "dist");
            return (dir.FullName, roots.Select(name => Path.Combine(packages, name)).ToArray(), RequireWebDist(web));
        }
        throw new DirectoryNotFoundException("No packages/hub-gateway or bundled hub directory was found above HyperADEShell.exe.");
    }

    private async Task StopOwnedHubAsync()
    {
        var owned = child;
        var ownedJob = job;
        var drain = errorDrain;
        errorDrain = Task.CompletedTask;
        child = null;
        job = null;
        ownsHub = false;
        try
        {
            if (owned is null) return;
            using (owned)
            {
                owned.Exited -= OnChildExited;
                try { owned.StandardInput.Close(); }
                catch (IOException) { }
                await Task.Run(() => owned.WaitForExit(1800)).ConfigureAwait(false);
                // The job only contains our own process tree. Never locate or stop a Hub by port.
                ownedJob?.Dispose();
                await Task.Run(() => owned.WaitForExit(1800)).ConfigureAwait(false);
            }
        }
        finally
        {
            ownedJob?.Dispose();
            await drain.ConfigureAwait(false);
        }
    }

    public void Dispose()
    {
        BrowserVerified = false;
        http.Dispose();
        StopOwnedHubAsync().GetAwaiter().GetResult();
    }
}

internal sealed class HubDiagnostics
{
    // Only emit fixed labels. Tracebacks can contain source, absolute paths, headers
    // or entire environments, including secrets with no recognizable prefix.
    private static readonly string[] Labels =
    [
        "Hub database is corrupt or invalid; check state.db.", "cannot open Hub database; check state.db.",
        "database is locked", "database disk image is malformed", "unable to open database file",
        "Web UI unavailable", "Web UI is not built", "Cannot verify the existing listener",
        "denied by Hub ingress", "Hub data directory changed", "Cannot verify Hub data directory",
        "WinError 10048", "WinError 10013", "Address already in use",
        "Permission denied", "Access is denied", "No space left on device", "No such file or directory",
        "Fatal Python error", "ModuleNotFoundError", "ImportError", "SyntaxError", "PermissionError",
        "FileNotFoundError", "MemoryError", "TimeoutError", "OperationalError", "RuntimeError",
        "ValueError", "TypeError", "OSError"
    ];
    private volatile string? lastError;
    internal string? LastError => lastError;

    internal Task CaptureAsync(StreamReader reader, string directory) => Task.Run(async () =>
    {
        // A full disk or slow log writer must not back-pressure the child's pipe.
        var lines = Channel.CreateBounded<string>(new BoundedChannelOptions(32)
        {
            FullMode = BoundedChannelFullMode.DropOldest, SingleReader = true, SingleWriter = true
        });
        var log = WriteLogAsync(lines.Reader, directory);
        var buffer = new char[2048];
        var line = new StringBuilder();
        void FinishLine()
        {
            if (line.Length == 0) return;
            string raw = line.ToString();
            line.Clear();
            if (string.IsNullOrWhiteSpace(raw)) return;
            string? label = Labels.FirstOrDefault(value => raw.Contains(value, StringComparison.OrdinalIgnoreCase));
            if (label is null && lastError is not null) return;
            lastError = label switch
            {
                "WinError 10048" or "Address already in use" => "本机 Hub 端口已被占用，请检查其他服务。",
                "WinError 10013" => "系统拒绝绑定本机 Hub 端口（WinError 10013）。",
                "ModuleNotFoundError" => "Python 缺少模块（ModuleNotFoundError），请检查安装包是否完整。",
                "denied by Hub ingress" => "Hub 拒绝回环地址，请检查 allowed_cidrs 配置。",
                null => "Hub 输出了未识别的诊断信息，原文已隐藏。",
                _ => label
            };
            lines.Writer.TryWrite(lastError);
        }
        try
        {
            using (reader)
            {
                int count;
                while ((count = await reader.ReadAsync(buffer)) != 0)
                    for (int i = 0; i < count; i++)
                        if (buffer[i] == '\n') FinishLine();
                        else if (line.Length < 2048) line.Append(buffer[i]);
                FinishLine(); // A crash need not end in a newline.
            }
        }
        catch (IOException) { }
        finally { lines.Writer.Complete(); }
        await log;
    });

    private static async Task WriteLogAsync(ChannelReader<string> lines, string directory)
    {
        const int limit = 256 * 1024;
        try
        {
            string path = Path.Combine(directory, "hub-shell.log");
            await foreach (string line in lines.ReadAllAsync())
            {
                if (Directory.CreateDirectory(directory).Attributes.HasFlag(FileAttributes.ReparsePoint)) return;
                string entry = $"{DateTime.UtcNow:O} {line}\n";
                var file = new FileInfo(path);
                if (file.Exists && file.Attributes.HasFlag(FileAttributes.ReparsePoint)) return;
                if (file.Exists && file.Length + Encoding.UTF8.GetByteCount(entry) > limit)
                    File.Move(path, path + ".1", overwrite: true);
                await File.AppendAllTextAsync(path, entry);
            }
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
    }
}
