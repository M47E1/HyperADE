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
    public bool CloseToTray { get; set; } = true;
    public bool TrayTipShown { get; set; }

    internal static ShellPrefs Load()
    {
        try { return JsonSerializer.Deserialize<ShellPrefs>(File.ReadAllText(Store)) ?? new(); }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException) { return new(); }
    }

    internal void Save()
    {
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
