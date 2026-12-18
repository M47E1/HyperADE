using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace HyperADE.DesktopShell;

internal sealed class Backend(int port, bool demo) : IDisposable
{
    internal const string TokenHeader = "X-HyperADE-Token";
    internal const string SessionCookie = "hyperade_session";
    internal Uri Origin { get; } = new($"http://127.0.0.1:{port}/");
    private readonly HttpClient http = LocalClient(new SocketsHttpHandler());
    private Process? child;
    private HubJob? job;
    private bool ownsHub;
    internal bool BrowserVerified { get; private set; }
    internal bool OwnsHub => ownsHub;
    internal bool OwnedHubExited => ownsHub && child?.HasExited != false;
    internal event Action? HubExited;

    private static HttpClient LocalClient(SocketsHttpHandler handler)
    {
        handler.UseProxy = handler.AllowAutoRedirect = handler.UseCookies = false;
        return new HttpClient(handler) { Timeout = TimeSpan.FromMilliseconds(1500), MaxResponseContentBufferSize = 4096 };
    }

    internal async Task StartAsync(CancellationToken ct)
    {
        bool ready = await Healthy(http, ct) is not null;
        ct.ThrowIfCancellationRequested();
        if (ready) { ownsHub = false; return; }
        var (root, imports, webDist) = FindHub();
        var start = new ProcessStartInfo(FindPython(root))
        {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, StandardInputEncoding = new UTF8Encoding(false)
        };
        start.Environment["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false";
        // Stay inert until assigned to the job. If the shell dies before assignment,
        // closing its end of the stdin pipe exits the bootstrap without starting a Hub.
        // Embeddable Python ignores PYTHONPATH. Pass absolute import roots separately
        // from Hub arguments; consume the JSON before invoking the Hub entry point.
        const string bootstrap = "import sys;\nif sys.stdin.buffer.readline() == b'go\\n':\n import json, runpy; sys.path[:0] = json.loads(sys.argv.pop(1)); runpy.run_module('hyperade_ops_dx.launcher', run_name='__main__', alter_sys=True)";
        foreach (string arg in new[] { "-I", "-S", "-B", "-X", "utf8", "-c", bootstrap, JsonSerializer.Serialize(imports),
            "--listen", Origin.Authority, "--parent-stdin", "--data-dir", Path.Combine(Program.DataDirectory, "hub-data") })
            start.ArgumentList.Add(arg);
        if (webDist is not null)
        {
            start.ArgumentList.Add("--web-dist");
            start.ArgumentList.Add(webDist);
        }
        if (demo) start.ArgumentList.Add("--demo");
        job = new HubJob();
        child = Process.Start(start) ?? throw new InvalidOperationException("Could not start Python.");
        job.Add(child);
        ownsHub = true;
        child.EnableRaisingEvents = true;
        child.Exited += OnChildExited;
        child.StandardInput.Write("go\n");
        child.StandardInput.Flush();

        var timer = Stopwatch.StartNew();
        while (timer.Elapsed < TimeSpan.FromSeconds(12) && !child.HasExited)
        {
            ready = await Healthy(http, ct) is not null;
            ct.ThrowIfCancellationRequested();
            if (ready && !child.HasExited) return;
            await Task.Delay(150, ct);
        }
        if (child.HasExited)
        {
            ready = await Healthy(http, ct) is not null;
            ct.ThrowIfCancellationRequested();
            if (ready)
            {
                await StopOwnedHubAsync();
                ownsHub = false; // A healthy external Hub won the port.
                return;
            }
        }
        throw new InvalidOperationException($"No verified HyperADE hub appeared at {Origin.Authority}. Check the hub and port.");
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

    private static (string Root, string[] Imports, string? WebDist) FindHub()
    {
        static bool IsHub(string dir) => Directory.Exists(Path.Combine(dir, "hyperade_hub_gateway"));
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir is not null; dir = dir.Parent)
        {
            string packages = Path.Combine(dir.FullName, "packages");
            string hub = Path.Combine(dir.FullName, "hub");
            if (IsHub(hub))
            {
                string webDist = Path.Combine(dir.FullName, "web-dist");
                if (!File.Exists(Path.Combine(webDist, "index.html")))
                    throw new FileNotFoundException("The portable HyperADE web build is missing.");
                string adapters = Path.Combine(hub, "adapters.zip");
                return (dir.FullName, File.Exists(adapters) ? [hub, adapters] : [hub], webDist);
            }
            if (!IsHub(Path.Combine(packages, "hub-gateway"))) continue;
            string[] roots = ["protocol", "loopback-auth", "mesh-auth", "drop-v2", "artifact-sandbox", "adapters/base",
                "adapters/codex", "adapters/acp", "adapters/agy-acp", "adapters/claude-code", "adapters/pi-rpc",
                "adapters/dsh", "node-agent", "hub-gateway", "notify", "git-diff", "git-ops", "state-store", "qr-svg", "ops-dx", "ephemeral-worker"];
            string web = Path.Combine(packages, "web-ui", "dist");
            return (dir.FullName, roots.Select(name => Path.Combine(packages, name)).ToArray(),
                File.Exists(Path.Combine(web, "index.html")) ? web : null);
        }
        throw new DirectoryNotFoundException("No packages/hub-gateway or bundled hub directory was found above HyperADEShell.exe.");
    }

    private async Task StopOwnedHubAsync()
    {
        var owned = child;
        var ownedJob = job;
        child = null;
        job = null;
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
        finally { ownedJob?.Dispose(); }
    }

    public void Dispose()
    {
        BrowserVerified = false;
        http.Dispose();
        StopOwnedHubAsync().GetAwaiter().GetResult();
    }
}
