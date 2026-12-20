"""Windows shell startup contracts and isolated .NET preference checks."""

import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import mkdtemp


SHELL = Path(__file__).resolve().parents[2] / "desktop-shell-win"


def source(name):
    return (SHELL / name).read_text(encoding="utf-8")


PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net8.0-windows</TargetFramework>
    <OutputType>Exe</OutputType>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <RestoreSources>$(MSBuildProjectDirectory)</RestoreSources>
  </PropertyGroup>
</Project>
"""

# Compile the real preferences class with a sandboxed data directory, not the WPF entry point.
CHECK = r'''
namespace HyperADE.DesktopShell;

internal static class Program
{
    internal const int DefaultPort = 18089;
    internal static string DataDirectory => Environment.CurrentDirectory;
    private const string FileName = "shell-prefs.json";

    static void Require(bool ok, string name)
    {
        if (!ok) throw new Exception(name);
    }

    static void ExpectBlocked(string path)
    {
        try { ShellPrefs.LoadFromPath(path); }
        catch (InvalidOperationException ex) when (ex.Message.Contains(FileName) && ex.Message.Contains("托管 Hub"))
        {
            return;
        }
        throw new Exception("Managed startup was not blocked");
    }

    static void Main()
    {
        var defaults = ShellPrefs.Load();
        Require(defaults.CloseToTray && !defaults.TrayTipShown && !defaults.ExternalHubOnly &&
            defaults.EffectiveExternalHubWaitSeconds() == 15, "missing file");
        Require(!ShellPrefs.LoadFromPath(Path.Combine("absent", FileName)).ExternalHubOnly, "missing directory");
        ExpectBlocked(DataDirectory);

        foreach (string json in new[] { "{", "null", "[]", "42", """{"ExternalHubOnly":null}""",
            """{"ExternalHubOnly":"true"}""", """{"ExternalHubOnly":0}""" })
        {
            File.WriteAllText(FileName, json);
            ExpectBlocked(FileName);
            var demo = ShellPrefs.Load(demo: true);
            try { demo.Save(); }
            catch (IOException) { }
            Require(File.ReadAllText(FileName) == json, "Demo overwrote invalid settings");
        }

        File.WriteAllText(FileName, """{"ExternalHubOnly":true,"TrayTipShown":null,"CloseToTray":0}""");
        using (File.Open(FileName, FileMode.Open, FileAccess.ReadWrite, FileShare.None))
        {
            ExpectBlocked(FileName);
            ShellPrefs.Load(demo: true);
        }
        var prefs = ShellPrefs.Load();
        Require(prefs.ExternalHubOnly && prefs.CloseToTray && !prefs.TrayTipShown, "unrelated invalid fields");
        prefs.TrayTipShown = true;
        prefs.CloseToTray = false;
        prefs.Save();
        prefs = ShellPrefs.Load();
        Require(prefs.ExternalHubOnly && !prefs.CloseToTray && prefs.TrayTipShown, "save and reload");

        foreach (var (value, expected) in new[] { ("0", 3), ("-3", 3), ("25", 25), ("99", 60),
            ("null", 15), ("{}", 15), ("1.5", 15), ("\"25\"", 15), ("2147483648", 15) })
        {
            File.WriteAllText(FileName, """{"ExternalHubOnly":true,"ExternalHubWaitSeconds":""" + value + "}");
            prefs = ShellPrefs.Load();
            Require(prefs.ExternalHubOnly && prefs.EffectiveExternalHubWaitSeconds() == expected, value);
        }
        File.WriteAllText(FileName, """{"ExternalHubOnly":false}""");
        Require(!ShellPrefs.Load().ExternalHubOnly, "explicit managed mode");
    }
}
'''


class DesktopExternalHubTests(unittest.TestCase):
    def test_external_flag_is_unique_and_mutually_exclusive_with_demo(self):
        program = source("Program.cs")
        self.assertIn('args[i] == "--demo" && !demo && !externalHub', program)
        self.assertIn('args[i] == "--external-hub" && !externalHub && !demo', program)
        self.assertIn('else throw new ArgumentException("Usage:', program)
        self.assertIn("Run(port, demo, silent, externalHub)", program)
        self.assertLess(program.index("ShellPrefs.Load(demo: demo)"), program.index("new Backend("))
        self.assertIn("externalHubOnly: externalHub || (!demo && prefs.ExternalHubOnly)", program)

    def test_preferences_fail_closed_except_missing_file_or_explicit_demo(self):
        prefs = source("ShellPrefs.cs")
        self.assertIn("JsonDocument.Parse(", prefs)
        self.assertIn("JsonValueKind.Object", prefs)
        self.assertIn("nameof(ExternalHubOnly)", prefs)
        self.assertIn("catch (FileNotFoundException)", prefs)
        self.assertIn("catch (DirectoryNotFoundException)", prefs)
        self.assertIn("IOException or UnauthorizedAccessException or JsonException", prefs)
        self.assertIn("if (demo) return new() { temporary = true };", prefs)
        self.assertIn("throw new InvalidOperationException", prefs.split("LoadFromPath", 1)[1].split("void Save", 1)[0])

    @unittest.skipUnless(shutil.which("dotnet"), ".NET SDK not available")
    def test_preferences_runtime(self):
        sdks = subprocess.check_output(["dotnet", "--list-sdks"], text=True)
        if not any(line.startswith("8.") for line in sdks.splitlines()):
            self.skipTest(".NET 8 SDK not available")
        work = Path(mkdtemp())
        try:
            (work / "Check.csproj").write_text(PROJECT, encoding="utf-8")
            (work / "Program.cs").write_text(CHECK, encoding="utf-8")
            shutil.copyfile(SHELL / "ShellPrefs.cs", work / "ShellPrefs.cs")
            subprocess.run(["dotnet", "run", "--project", "Check.csproj", "-c", "Release",
                            "--disable-build-servers", "-p:UseSharedCompilation=false"],
                           cwd=work, check=True, timeout=90)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_wait_defaults_and_bounds(self):
        prefs = source("ShellPrefs.cs")
        self.assertIn("public bool ExternalHubOnly { get; set; }", prefs)
        self.assertIn("public int ExternalHubWaitSeconds { get; set; } = 15;", prefs)
        self.assertIn("Math.Clamp(ExternalHubWaitSeconds, 3, 60)", prefs)
        self.assertIn("externalHubWaitSeconds: prefs.EffectiveExternalHubWaitSeconds()", source("Program.cs"))

    def test_wait_proves_identity_before_any_managed_startup(self):
        backend = source("Backend.cs")
        startup = backend.split("Task StartAsync(CancellationToken ct)", 1)[1]
        wait, managed = startup.split("if (OwnsHub && !OwnedHubExited)", 1)
        self.assertIn("if (externalHubOnly)", wait)
        self.assertIn("CreateLinkedTokenSource(ct)", wait)
        self.assertIn("CancelAfter(TimeSpan.FromSeconds(externalHubWaitSeconds))", wait)
        self.assertIn("while (await Healthy(http, deadline.Token) is null)", wait)
        self.assertIn("await Task.Delay(250, deadline.Token)", wait)
        self.assertRegex(wait, r"ownsHub = false;\s+return;")
        self.assertIn("!ct.IsCancellationRequested", wait)
        self.assertIn("throw new InvalidOperationException", wait)
        self.assertIn("{Origin.Authority}", wait)
        for operation in ("FindHub(", "FindPython(", "Process.Start(", "hub-data", "loopback.token"):
            self.assertNotIn(operation, wait)
            self.assertIn(operation, managed)
        self.assertIn('ReadToken(Path.Combine(Program.DataDirectory, "loopback.token"))', backend)
        self.assertIn("FileMode.Open, FileAccess.Read,", backend)
        self.assertIn("CryptographicOperations.FixedTimeEquals", backend)

    def test_spawn_timeout_releases_live_or_exited_child_and_job(self):
        backend = source("Backend.cs")
        timeout = backend.split("TimeSpan.FromSeconds(12)", 1)[1].split("private void OnChildExited", 1)[0]
        self.assertIn("ready = child.HasExited && await Healthy(http, ct) is not null;", timeout)
        self.assertRegex(timeout, r"finally \{ await StopOwnedHubAsync\(\); \}\s+"
                                  r"if \(ready\) return;\s+throw new InvalidOperationException")

    def test_external_recovery_only_retries(self):
        window = source("ShellWindow.cs")
        self.assertIn('backend.ExternalHubOnly ? "重试连接" : "重试加载"', window)
        self.assertIn('if (!backend.ExternalHubOnly && backend.OwnsHub) AddButton("重启本机 Hub"', window)
