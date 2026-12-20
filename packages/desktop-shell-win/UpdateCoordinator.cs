using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace HyperADE.DesktopShell;

internal sealed record UpdateOffer(string Status, string Version, string Mode, string Variant, string Stage,
    [property: JsonPropertyName("artifact_name")] string ArtifactName, string Sha256);

internal static class UpdateCoordinator
{
    private sealed record Job(UpdateOffer Offer, string App, int Parent, int Port, bool Shortcut, bool Autostart);
    private const string Exe = "HyperADEShell.exe";
    private static readonly Regex Version = new(@"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\z");
    private static readonly JsonSerializerOptions Json = new() { PropertyNameCaseInsensitive = true };
    private static string Updates => Path.Combine(Program.DataDirectory, "updates");

    internal static bool ValidVersion(string version) => version.Length <= 80 && Version.IsMatch(version);

    internal static UpdateOffer? DecodeOffer(byte[] value) => JsonSerializer.Deserialize<UpdateOffer>(value, Json);

    internal static async Task StartAsync(UpdateOffer offer, int port, CancellationToken ct)
    {
        string app = Path.TrimEndingDirectorySeparator(Path.GetFullPath(AppContext.BaseDirectory));
        var job = new Job(offer, app, Environment.ProcessId, port,
            offer.Mode == "installer" && port == Program.DefaultPort && DesktopShortcut.Exists(port),
            offer.Mode == "installer" && ShellPrefs.Autostart(port));
        string stage = Validate(job);
        string worker = Path.Combine(stage, "worker");
        await Task.Run(() =>
        {
            using var asset = OpenVerified(job, stage);
            if (Directory.Exists(worker) || File.Exists(worker)) throw new IOException("更新程序目录已存在。");
            Directory.CreateDirectory(worker);
            foreach (var file in Directory.EnumerateFiles(app))
            {
                ct.ThrowIfCancellationRequested();
                string name = Path.GetFileName(file);
                if (name == Exe || name is "HyperADEShell.deps.json" or "HyperADEShell.runtimeconfig.json" ||
                    name.EndsWith(".dll", StringComparison.OrdinalIgnoreCase))
                {
                    Plain(file);
                    File.Copy(file, Path.Combine(worker, name));
                }
            }
        }, ct);
        var start = new ProcessStartInfo(Path.Combine(worker, Exe))
        {
            WorkingDirectory = worker, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true,
        };
        start.ArgumentList.Add("--update-worker");
        using var process = Process.Start(start) ?? throw new IOException("无法启动更新程序。");
        using var input = process.StandardInput;
        using var output = process.StandardOutput;
        await input.WriteLineAsync(JsonSerializer.Serialize(job));
        await input.FlushAsync(ct);
        if (await output.ReadLineAsync(ct).AsTask().WaitAsync(TimeSpan.FromSeconds(120), ct) != "ready")
            throw new IOException("更新程序未完成独立检查。");
        ct.ThrowIfCancellationRequested();
        await input.WriteLineAsync("apply");
        await input.FlushAsync();
    }

    // No paths, commands, hashes or process IDs come from the WebView.
    private static string Validate(Job job)
    {
        var offer = job.Offer;
        if (offer.Status != "ready_for_shell" || offer.Version is null || !ValidVersion(offer.Version)
            || !System.Version.TryParse(offer.Version.Split('+')[0], out var next)
            || next <= new System.Version(typeof(Program).Assembly.GetName().Version!.ToString(3))
            || offer.Stage is null || !Regex.IsMatch(offer.Stage, @"\Astage-[a-z0-9_]{8}\z")
            || offer.Sha256 is null || !Regex.IsMatch(offer.Sha256, @"\A[0-9a-f]{64}\z")
            || job.Port is < 1024 or > 65535 || job.Parent <= 0)
            throw new InvalidDataException("无效的更新回执。");
        string app = job.App;
        // The one-line installer owns just this sibling of hub-data and updates.
        bool managedApp = app.Equals(Path.Combine(Program.DataDirectory, "app"), StringComparison.OrdinalIgnoreCase);
        if (!Path.IsPathFullyQualified(app) || app != Path.TrimEndingDirectorySeparator(Path.GetFullPath(app))
            || Path.GetDirectoryName(app) is null || (!managedApp && Within(app, Program.DataDirectory)) || Within(Program.DataDirectory, app))
            throw new InvalidDataException("程序目录与用户数据目录异常重叠。");
        Plain(app);
        Plain(Path.Combine(app, Exe));
        Plain(Path.Combine(app, "hub"));
        Plain(Path.Combine(app, "web-dist"));
        if (File.Exists(Path.Combine(app, ".git")) || Directory.Exists(Path.Combine(app, ".git")) ||
            Directory.Exists(Path.Combine(app, "hub-data")))
            throw new InvalidDataException("不自动覆盖源码或含用户数据的目录。");
        string mode = File.Exists(Path.Combine(app, "unins000.exe")) ? "installer" : "portable";
        string variant = ReadVariant(app);
        string portableSuffix = $"-win-x64-{variant.ToLowerInvariant()}.zip";
        string portableName = $"HyperADE-{offer.Version}{portableSuffix}";
        string installerName = $"HyperADE-{offer.Version}-win-x64-{variant}-Setup.exe";
        if (mode != offer.Mode || variant != offer.Variant ||
            !(mode == "installer" ? (variant is "Full" or "Lite") && offer.ArtifactName == installerName
              : offer.ArtifactName == portableName || offer.ArtifactName == $"HyperADE-v{offer.Version}{portableSuffix}"))
            throw new InvalidDataException("更新文件与当前安装类型不匹配。");
        string stage = Path.Combine(Updates, offer.Stage);
        Plain(stage);
        return stage;
    }

    private static string ReadVariant(string app)
    {
        string path = Path.Combine(app, "manifest.json");
        Plain(path);
        using var manifest = JsonDocument.Parse(File.ReadAllBytes(path));
        var marker = manifest.RootElement;
        bool full = File.Exists(Path.Combine(app, "python", "python.exe"));
        bool commercial = marker.GetProperty("commercial").GetBoolean();
        string sprites = Path.Combine(app, "web-dist", "theme", "sprites");
        if (marker.EnumerateObject().Count() != 2 || marker.GetProperty("edition").GetString() != (full ? "full" : "lite")
            || Directory.Exists(Path.Combine(app, "python")) != full || File.Exists(Path.Combine(app, "coreclr.dll")) != full
            || (commercial ? Directory.Exists(sprites) : !File.Exists(Path.Combine(sprites, "LICENSE.md"))))
            throw new InvalidDataException("安装清单与实际版本不匹配。");
        return (commercial ? "Commercial-" : "") + (full ? "Full" : "Lite");
    }

    private static bool Within(string path, string root) =>
        string.Equals(path, root, StringComparison.OrdinalIgnoreCase) ||
        path.StartsWith(Path.TrimEndingDirectorySeparator(root) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);

    private static void Plain(string path)
    {
        for (var current = path; current is not null; current = Path.GetDirectoryName(current))
            if ((File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0)
                throw new InvalidDataException("更新路径不能含链接或重解析点。");
    }

    private static FileStream OpenVerified(Job job, string stage)
    {
        var offer = job.Offer;
        string path = Path.Combine(stage, offer.ArtifactName), manifest = Path.Combine(stage, "SHA256SUMS.txt");
        Plain(path);
        Plain(manifest);
        if (new FileInfo(manifest).Length > (1 << 20)) throw new InvalidDataException();
        var matches = File.ReadLines(manifest)
            .Select(line => Regex.Match(line, @"\A([0-9a-fA-F]{64})[ \t]+\*?([A-Za-z0-9.+_-]+)\z"))
            .Where(match => match.Success && match.Groups[2].Value == offer.ArtifactName).ToArray();
        if (matches.Length != 1) throw new InvalidDataException("没有唯一的 SHA-256 摘要。");
        byte[] expected = Convert.FromHexString(matches[0].Groups[1].Value);
        var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read);
        try
        {
            if (stream.Length is <= 0 or > (512L << 20) ||
                !CryptographicOperations.FixedTimeEquals(expected, Convert.FromHexString(offer.Sha256)) ||
                !CryptographicOperations.FixedTimeEquals(expected, SHA256.HashData(stream)))
                throw new InvalidDataException("独立 SHA-256 校验失败。");
            stream.Position = 0;
            return stream;
        }
        catch { stream.Dispose(); throw; }
    }

    internal static int RunWorker()
    {
        string? stage = null;
        Job? job = null;
        bool authorized = false;
        try
        {
            var input = Console.ReadLine();
            job = input is { Length: > 0 and < 8192 } ? JsonSerializer.Deserialize<Job>(input, Json) : null;
            if (job is null) return 1;
            stage = Validate(job);
            if (!string.Equals(Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory),
                    Path.Combine(stage, "worker"), StringComparison.OrdinalIgnoreCase)) return 1;
            using var parent = Process.GetProcessById(job.Parent);
            _ = parent.Handle; // Keep the specific process handle, not a reusable PID.
            using var artifact = OpenVerified(job, stage);
            string? unpacked = job.Offer.Mode == "portable" ? Unpack(job, artifact) : null;
            Console.WriteLine("ready");
            Console.Out.Flush();
            if (Console.ReadLine() != "apply" || !parent.WaitForExit(30000)) return 1;
            authorized = true;
            Validate(job);
            if (unpacked is null) Install(job, stage);
            else Swap(job, unpacked);
            WriteResult(stage, "updated");
            return 0;
        }
        catch (Exception ex)
        {
            if (stage is not null) WriteResult(stage, "failed: " + ex.GetType().Name);
            if (authorized && job is not null && File.Exists(Path.Combine(job.App, Exe)))
                try { Launch(job); } catch { /* Keep the prior installation and result on disk. */ }
            return 1;
        }
    }

    private static void WriteResult(string stage, string status)
    {
        try
        {
            Plain(stage);
            using var log = new StreamWriter(new FileStream(Path.Combine(stage, "result.txt"), FileMode.CreateNew));
            log.WriteLine(status);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or InvalidDataException) { }
    }

    private static string Unpack(Job job, Stream artifact)
    {
        string folder = job.Offer.Variant == "Lite" ? "HyperADE-win-x64" : $"HyperADE-win-x64-{job.Offer.Variant.ToLowerInvariant()}";
        string work = job.App + ".incoming-" + job.Offer.Stage;
        if (Directory.Exists(work) || File.Exists(work)) throw new IOException("更新目标已存在。");
        Directory.CreateDirectory(work);
        using var zip = new ZipArchive(artifact, ZipArchiveMode.Read, leaveOpen: true);
        if (zip.Entries.Count > 10000) throw new InvalidDataException("更新包条目过多。");
        long total = 0;
        foreach (var entry in zip.Entries)
        {
            string name = entry.FullName.Replace('\\', '/');
            bool directory = name.EndsWith('/');
            string[] parts = name.TrimEnd('/').Split('/');
            if (parts[0] != folder || (parts.Length == 1 && !directory) ||
                (entry.ExternalAttributes & 0x400) != 0 || (entry.ExternalAttributes >> 28 & 0xF) == 0xA ||
                parts.Any(p => !Regex.IsMatch(p, @"\A[A-Za-z0-9_.+-]+\z") || p.EndsWith('.') ||
                    Regex.IsMatch(p, @"\A(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|\z)", RegexOptions.IgnoreCase) ||
                    p.Equals("hub-data", StringComparison.OrdinalIgnoreCase)))
                throw new InvalidDataException("更新包路径不安全。");
            string output = Path.Combine(work, Path.Combine(parts));
            if (directory) { Directory.CreateDirectory(output); continue; }
            if (entry.Length < 0 || entry.Length > (1L << 30) - total) throw new InvalidDataException("解压体积超限。");
            total += entry.Length;
            Directory.CreateDirectory(Path.GetDirectoryName(output)!);
            using var source = entry.Open();
            using var dest = new FileStream(output, FileMode.CreateNew);
            var buffer = new byte[65536];
            long length = 0;
            for (int read; (read = source.Read(buffer)) != 0;)
            {
                length += read;
                if (length > entry.Length) throw new InvalidDataException("解压长度异常。");
                dest.Write(buffer, 0, read);
            }
            if (length != entry.Length) throw new InvalidDataException("解压长度异常。");
        }
        string app = Path.Combine(work, folder);
        if (!File.Exists(Path.Combine(app, Exe)) ||
            File.Exists(Path.Combine(app, "unins000.exe")) ||
            !File.Exists(Path.Combine(app, "web-dist", "index.html")) ||
            !File.Exists(Path.Combine(app, "hub", "hyperade_hub_gateway", "__main__.py")) ||
            !File.Exists(Path.Combine(app, "hub", "hyperade_ops_dx", "launcher.py")) ||
            !File.Exists(Path.Combine(app, "hub", "hyperade_ops_dx", "updater.py")) ||
            ReadVariant(app) != job.Offer.Variant)
            throw new InvalidDataException("更新包缺少匹配的启动文件。");
        return app;
    }

    private static void Swap(Job job, string incoming)
    {
        using var mutex = new Mutex(false, Program.MainInstance);
        try { if (!mutex.WaitOne(0)) throw new IOException("桌面端已重新打开。"); }
        catch (AbandonedMutexException) { /* Previous shell exited, and this worker now holds the mutex. */ }
        try { SwapUnderLock(job, incoming); }
        finally { mutex.ReleaseMutex(); }
    }

    private static void SwapUnderLock(Job job, string incoming)
    {
        string backup = job.App + ".previous-" + job.Offer.Stage;
        Plain(incoming);
        Directory.Move(job.App, backup);
        bool swapped = false;
        try
        {
            Directory.Move(incoming, job.App);
            swapped = true;
            Launch(job);
        }
        catch
        {
            if (swapped) Directory.Move(job.App, incoming);
            Directory.Move(backup, job.App);
            throw;
        }
    }

    private static void Install(Job job, string stage)
    {
        var start = new ProcessStartInfo(Path.Combine(stage, job.Offer.ArtifactName))
            { UseShellExecute = false, WorkingDirectory = stage };
        var tasks = string.Join(',', new[] { job.Shortcut ? "desktopicon" : null, job.Autostart ? "autostart" : null }.OfType<string>());
        foreach (string arg in new[] { "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOCLOSEAPPLICATIONS",
                     "/DIR=" + job.App, "/TASKS=" + tasks })
            start.ArgumentList.Add(arg);
        using var installer = Process.Start(start) ?? throw new IOException();
        installer.WaitForExit();
        if (installer.ExitCode != 0) throw new IOException("安装程序未成功结束。");
        Launch(job);
    }

    private static void Launch(Job job)
    {
        var start = new ProcessStartInfo(Path.Combine(job.App, Exe)) { UseShellExecute = false, WorkingDirectory = job.App };
        start.ArgumentList.Add("--port");
        start.ArgumentList.Add(job.Port.ToString(CultureInfo.InvariantCulture));
        using var restarted = Process.Start(start) ?? throw new IOException();
    }
}
