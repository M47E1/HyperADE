using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace HyperADE.DesktopShell;

internal sealed class Backend(int port, bool demo) : IDisposable
{
    internal const string TokenHeader = "X-HyperADE-Token";
    internal Uri Origin { get; } = new($"http://127.0.0.1:{port}/");
    private readonly HttpClient http = new(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false, UseCookies = false })
        { Timeout = TimeSpan.FromMilliseconds(800), MaxResponseContentBufferSize = 4096 };
    private Process? child;
    private string? verifiedToken;
    internal string? Token => child?.HasExited == true ? null : verifiedToken;

    internal async Task StartAsync(CancellationToken ct)
    {
        verifiedToken = await Healthy(ct);
        ct.ThrowIfCancellationRequested();
        if (verifiedToken is not null) return;
        var (root, imports) = FindHub();
        var start = new ProcessStartInfo(FindPython())
        {
            WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true
        };
        foreach (string arg in new[] { "-B", "-X", "utf8", "-m", "hyperade_hub_gateway", "--listen", Origin.Authority, "--parent-stdin" })
            start.ArgumentList.Add(arg);
        if (demo) start.ArgumentList.Add("--demo");
        start.Environment["PYTHONPATH"] = imports;
        child = Process.Start(start) ?? throw new InvalidOperationException("Could not start Python.");

        var timer = Stopwatch.StartNew();
        while (timer.Elapsed < TimeSpan.FromSeconds(12) && !child.HasExited)
        {
            verifiedToken = await Healthy(ct);
            ct.ThrowIfCancellationRequested();
            if (Token is not null) return;
            await Task.Delay(150, ct);
        }
        throw new InvalidOperationException($"No verified HyperADE hub appeared at {Origin.Authority}. Check the hub and port.");
    }

    private async Task<string?> Healthy(CancellationToken ct)
    {
        try
        {
            var token = ReadToken(Path.Combine(Program.DataDirectory, "loopback.token"));
            if (token is null) return null;
            string nonce = Convert.ToHexString(RandomNumberGenerator.GetBytes(24)).ToLowerInvariant();
            using var request = new HttpRequestMessage(HttpMethod.Get, new Uri(Origin, "/api/health"));
            request.Headers.Add("X-HyperADE-Nonce", nonce);
            using var response = await http.SendAsync(request, ct);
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
        return token.All(Uri.IsHexDigit) ? token : null;
    }

    private static string FindPython()
    {
        string? configured = Environment.GetEnvironmentVariable("HYPERADE_PYTHON");
        if (configured is not null && Path.IsPathFullyQualified(configured) && File.Exists(configured)) return configured;
        foreach (var entry in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            string folder = entry.Trim().Trim('"');
            if (!Path.IsPathFullyQualified(folder)) continue;
            string candidate = Path.Combine(folder, "python.exe");
            if (File.Exists(candidate)) return candidate;
        }
        throw new FileNotFoundException("Python was not found. Set HYPERADE_PYTHON to the full path to python.exe.");
    }

    private static (string Root, string Imports) FindHub()
    {
        static bool IsHub(string dir) => Directory.Exists(Path.Combine(dir, "hyperade_hub_gateway"));
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir is not null; dir = dir.Parent)
        {
            string packages = Path.Combine(dir.FullName, "packages");
            string hub = Path.Combine(dir.FullName, "hub");
            string imports = IsHub(Path.Combine(packages, "hub-gateway")) ? packages : IsHub(hub) ? hub : "";
            if (imports.Length == 0) continue;
            string adapters = Path.Combine(imports, "adapters");
            var paths = new[] { imports }.Concat(Directory.EnumerateDirectories(imports));
            if (Directory.Exists(adapters)) paths = paths.Concat(Directory.EnumerateDirectories(adapters));
            return (dir.FullName, string.Join(Path.PathSeparator, paths));
        }
        throw new DirectoryNotFoundException("No packages/hub-gateway or bundled hub directory was found above HyperADEShell.exe.");
    }

    public void Dispose()
    {
        verifiedToken = null;
        http.Dispose();
        if (child is not { } owned) return;
        using (owned)
        {
            try { owned.StandardInput.Close(); }
            catch (IOException) { }
            try { if (!owned.WaitForExit(1800)) { owned.Kill(entireProcessTree: true); owned.WaitForExit(500); } }
            catch (Exception ex) when (ex is InvalidOperationException or Win32Exception) { }
        }
    }
}
