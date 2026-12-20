"""Desktop Hub recovery contracts and isolated .NET checks (no Hub or WebView)."""

import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


SHELL = Path(__file__).resolve().parents[2] / "desktop-shell-win"
WINDOW = (SHELL / "ShellWindow.cs").read_text(encoding="utf-8")
BACKEND = (SHELL / "Backend.cs").read_text(encoding="utf-8")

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

CHECK = r'''
using System.Text;
using System.Threading.Channels;

static void Require(bool ok, string name)
{
    if (!ok) throw new Exception(name);
}

var budget = new HubRestartWindow();
Require(budget.TryTake(0) && budget.TryTake(1000), "first two attempts");
Require(!budget.TryTake(59999), "third attempt");
Require(budget.TryTake(60000) && !budget.TryTake(60999), "only first attempt expired");
Require(budget.TryTake(61000), "second attempt expired");

static async Task<string?> Capture(string input, string directory)
{
    var diagnostics = new HubDiagnostics();
    var reader = new StreamReader(new MemoryStream(Encoding.UTF8.GetBytes(input)));
    await diagnostics.CaptureAsync(reader, directory);
    return diagnostics.LastError;
}

const string directory = "hub-data";
string path = Path.Combine(directory, "hub-shell.log");
Directory.CreateDirectory(directory);
const int limit = 256 * 1024;
File.WriteAllBytes(path, new byte[limit - 1]);
string sensitive = "ticket=sample token=sample Authorization: Bearer sample Cookie: sample " +
    "sk-sample ENV_VAR=sample " + new string('a', 32) + "\u0001\u2028";
string input = sensitive + "\n" + new string('b', 100000) + "\nPermissionError: " + sensitive +
    "\r\n\nOSError: [WinError 10048] " + sensitive;
string? last = await Capture(input, directory);
Require(last?.Contains("端口已被占用") == true, "final partial line and diagnostic priority");
Require(new FileInfo(path + ".1").Length == limit - 1 && new FileInfo(path).Length <= limit, "rotation");
var lines = File.ReadAllLines(path);
Require(lines.Length >= 2 && lines[^1].EndsWith(last!), "sanitized log");
foreach (var line in lines)
{
    Require(line.Length <= 240 && !line.Any(char.IsControl) && !line.Contains('\u2028'), "single line");
    foreach (string marker in new[] { "sample", "Authorization", "Cookie", "ENV_VAR", new string('a', 32) })
        Require(!line.Contains(marker), "private text in log");
}
Require((await Capture("ModuleNotFoundError\n" + sensitive, path))?.Contains("ModuleNotFoundError") == true,
    "log I/O failure or trailing noise lost the useful line");
Require(await Capture(" \r\n", "empty") is null && !Directory.Exists("empty"), "blank stderr");
'''


class DesktopRecoveryTests(unittest.TestCase):
    def test_status_contract(self):
        status = WINDOW.split("private Task PublishHubStatus", 1)[1].split("private void OnHubExited", 1)[0]
        self.assertIn('Publish(core, "hyperade:hub-status"', status)
        self.assertIn("status, managed = backend.OwnsHub, external_only = backend.ExternalHubOnly", status)
        self.assertIn('detail = status is "exited" or "error" ? backend.LastHubError : null', status)

    def test_managed_start_is_opt_in_and_reuses_verified_session_flow(self):
        case = WINDOW.split('case "start_managed_hub":', 1)[1].split("break;", 1)[0]
        self.assertRegex(case, r"if \(!backend.ExternalHubOnly && !backend.OwnsHub\)\s+"
                               r"await RecoverHubAsync\(core, restart: false, startManaged: true\);")
        recover = WINDOW.split("private async Task RecoverHubAsync", 1)[1].split("private static bool PrefError", 1)[0]
        sequence = ["hubOperation = true", "EndRender()", '"restarting"', "if (startManaged) await backend.StartAsync(ct)",
                    "await backend.BrowserSessionAsync(ct)", "SetSession(core, session)",
                    'PublishHubStatus(core, "connected")', 'ShowRecovery(ct, "启动本机托管 Hub 失败：" + ex.Message)',
                    "hubOperation = false"]
        positions = [recover.index(step) for step in sequence]
        self.assertEqual(positions, sorted(positions))

    def test_exit_rechecks_state_and_uses_budget_only_for_automatic_restarts(self):
        handler = WINDOW.split("private void OnHubExited()", 1)[1].split("private async Task RecoverHubAsync", 1)[0]
        before, after = handler.split("await Task.Delay(800, stopping.Token)")
        self.assertIn("backend.ExternalHubOnly", before)
        for part in (before, after):
            for guard in ("IsStopping", "hubOperation", "!backend.OwnedHubExited", "!updateOperation"):
                self.assertIn(guard, part)
        self.assertEqual(WINDOW.count("autoRestarts.TryTake("), 1)
        self.assertIn("autoRestarts.TryTake(Environment.TickCount64)", after)
        self.assertIn("await RecoverHubAsync(core, restart: true)", after)
        self.assertIn('await PublishHubStatus(core, "exited")', after)

    def test_stderr_is_owned_by_managed_child(self):
        managed = BACKEND.split("private async Task StartChildAsync", 1)[1].split("private void OnChildExited", 1)[0]
        self.assertIn("RedirectStandardError = true, StandardErrorEncoding = new UTF8Encoding(false)", managed)
        self.assertIn('diagnostics.CaptureAsync(child.StandardError, Path.Combine(Program.DataDirectory, "hub-data"))',
                      managed)
        self.assertIn("await drain.ConfigureAwait(false)", BACKEND)
        self.assertIn("LastHubError is not { } detail", BACKEND)

    @unittest.skipUnless(shutil.which("dotnet"), ".NET SDK not available")
    def test_restart_budget_and_stderr_runtime(self):
        sdks = subprocess.check_output(["dotnet", "--list-sdks"], text=True)
        if not any(line.startswith("8.") for line in sdks.splitlines()):
            self.skipTest(".NET 8 SDK not available")
        with TemporaryDirectory() as directory:
            work = Path(directory)
            helpers = BACKEND[BACKEND.index("internal sealed class HubDiagnostics"):]
            helpers += WINDOW[WINDOW.index("internal sealed class HubRestartWindow"):]
            (work / "Check.csproj").write_text(PROJECT, encoding="utf-8")
            (work / "Program.cs").write_text(CHECK + helpers, encoding="utf-8")
            subprocess.run(["dotnet", "run", "--project", "Check.csproj", "-c", "Release"],
                           cwd=work, check=True, timeout=90)
