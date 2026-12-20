using System.Globalization;
using System.IO;
using System.Text.Json;
using Microsoft.Win32;

namespace HyperADE.DesktopShell;

internal sealed class ShellPrefs
{
    private const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    private const string RunName = "HyperADE.DesktopShell";
    private static string Executable => Environment.ProcessPath ?? throw new InvalidOperationException();
    private static string Store => Path.Combine(Program.DataDirectory, "shell-prefs.json");
    private bool temporary;
    public bool CloseToTray { get; set; } = true;
    public bool TrayTipShown { get; set; }
    public bool ExternalHubOnly { get; set; }
    public int ExternalHubWaitSeconds { get; set; } = 15;
    internal int EffectiveExternalHubWaitSeconds() => Math.Clamp(ExternalHubWaitSeconds, 3, 60);

    internal static ShellPrefs Load(bool demo = false) => LoadFromPath(Store, demo);

    internal static ShellPrefs LoadFromPath(string path, bool demo = false)
    {
        try
        {
            using var document = JsonDocument.Parse(File.ReadAllText(path));
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object) throw new JsonException();

            var prefs = new ShellPrefs();
            if (root.TryGetProperty(nameof(CloseToTray), out var close))
                prefs.CloseToTray = close.ValueKind != JsonValueKind.False;
            if (root.TryGetProperty(nameof(TrayTipShown), out var tip))
                prefs.TrayTipShown = tip.ValueKind == JsonValueKind.True;
            if (root.TryGetProperty(nameof(ExternalHubOnly), out var external))
            {
                if (external.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) throw new JsonException();
                prefs.ExternalHubOnly = external.GetBoolean();
            }
            if (root.TryGetProperty(nameof(ExternalHubWaitSeconds), out var wait) &&
                wait.ValueKind == JsonValueKind.Number && wait.TryGetInt32(out int seconds))
                prefs.ExternalHubWaitSeconds = seconds;
            return prefs;
        }
        catch (FileNotFoundException) { return new(); }
        catch (DirectoryNotFoundException) { return new(); }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException)
        {
            if (demo) return new() { temporary = true };
            throw new InvalidOperationException(
                "无法读取或解析 shell-prefs.json，为避免误启动托管 Hub 已中止。请检查文件权限或修复配置后重试。", ex);
        }
    }

    internal void Save()
    {
        // A tray notification in Demo must not overwrite unreadable preferences with defaults.
        if (temporary) throw new IOException("无法保存临时演示设置。");
        Directory.CreateDirectory(Program.DataDirectory);
        string temp = Store + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(temp, JsonSerializer.Serialize(this));
            File.Move(temp, Store, overwrite: true);
        }
        finally { File.Delete(temp); }
    }

    internal static string AutostartCommand(string executable, int port) =>
        $"\"{executable}\" --port {port.ToString(CultureInfo.InvariantCulture)} --silent";

    internal static int? AutostartPort(string? command, string executable)
    {
        string quoted = $"\"{executable}\" ";
        if (command is null || !command.StartsWith(quoted, StringComparison.OrdinalIgnoreCase))
            return null;
        var args = command.AsSpan(quoted.Length);
        if (args.SequenceEqual("--silent"))
            return Program.DefaultPort; // Older shell and installer entries used the default implicitly.
        const string prefix = "--port ";
        const string suffix = " --silent";
        if (args.Length <= prefix.Length + suffix.Length || !args.StartsWith(prefix, StringComparison.Ordinal)
            || !args.EndsWith(suffix, StringComparison.Ordinal))
            return null;
        return int.TryParse(args[prefix.Length..^suffix.Length],
            NumberStyles.None, CultureInfo.InvariantCulture, out int port) && port is >= 1024 and <= 65535
            ? port : null;
    }

    internal static bool Autostart(int port)
    {
        using var key = Registry.CurrentUser.OpenSubKey(RunKey);
        return AutostartPort(key?.GetValue(RunName, null, RegistryValueOptions.DoNotExpandEnvironmentNames) as string, Executable) == port;
    }

    internal static void SetAutostart(bool enabled, int port)
    {
        using var key = enabled ? Registry.CurrentUser.CreateSubKey(RunKey) : Registry.CurrentUser.OpenSubKey(RunKey, writable: true);
        if (key is null)
        {
            if (enabled) throw new InvalidOperationException();
            return;
        }
        var prior = key.GetValue(RunName, null, RegistryValueOptions.DoNotExpandEnvironmentNames);
        var stored = AutostartPort(prior as string, Executable);
        if (prior is not null && (stored is null || (!enabled && stored != port)))
            throw new InvalidOperationException("另一个 HyperADE 安装或端口已配置开机启动。");
        if (enabled) key.SetValue(RunName, AutostartCommand(Executable, port), RegistryValueKind.String);
        else if (stored == port) key.DeleteValue(RunName, throwOnMissingValue: false);
    }
}
