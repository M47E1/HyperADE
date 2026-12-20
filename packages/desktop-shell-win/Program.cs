using System.Globalization;
using System.IO;
using System.IO.MemoryMappedFiles;
using System.Runtime.InteropServices;
using System.Windows;

namespace HyperADE.DesktopShell;

internal static class Program
{
    internal const int DefaultPort = 18089;
    internal const string MainInstance = @"Local\HyperADE.DesktopShell.Main";
    private const string Activation = MainInstance + ".Activation", Owner = MainInstance + ".Owner";
    internal static string DataDirectory => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "HyperADE");

    [STAThread]
    private static int Main(string[] args)
    {
        if (args is ["--update-worker"]) return UpdateCoordinator.RunWorker();
        try
        {
            int port = DefaultPort;
            bool demo = false, externalHub = false, portSet = false, silent = false;
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--demo" && !demo && !externalHub) demo = true;
                else if (args[i] == "--external-hub" && !externalHub && !demo) externalHub = true;
                else if (args[i] == "--silent" && !silent) silent = true;
                else if (args[i] == "--port" && !portSet && ++i < args.Length &&
                    int.TryParse(args[i], NumberStyles.None, CultureInfo.InvariantCulture, out port) &&
                    port is >= 1024 and <= 65535) portSet = true;
                else throw new ArgumentException("Usage: HyperADEShell.exe [--port <1024-65535>] [--demo | --external-hub] [--silent]");
            }
            using var mutex = new Mutex(false, MainInstance);
            for (int attempt = 0; attempt < 40; attempt++)
            {
                if (Take(mutex))
                {
                    try { return Run(port, demo, silent, externalHub); }
                    finally { mutex.ReleaseMutex(); }
                }
                if (silent || Forward()) return 0;
                Thread.Sleep(50);
            }
            throw new InvalidOperationException("The running HyperADE window did not accept activation.");
        }
        catch (Exception ex)
        {
            MessageBox.Show(ex.Message, "HyperADE", MessageBoxButton.OK, MessageBoxImage.Error);
            return 1;
        }
    }

    private static bool Take(Mutex mutex)
    {
        try { return mutex.WaitOne(0); }
        catch (AbandonedMutexException) { return true; }
    }

    private static bool Forward()
    {
        try
        {
            using var signal = EventWaitHandle.OpenExisting(Activation);
            using var map = MemoryMappedFile.OpenExisting(Owner, MemoryMappedFileRights.Read);
            using var view = map.CreateViewAccessor(0, sizeof(int), MemoryMappedFileAccess.Read);
            int pid = view.ReadInt32(0);
            if (pid <= 0) return false;
            AllowSetForegroundWindow(pid);
            return signal.Set();
        }
        catch (Exception ex) when (ex is WaitHandleCannotBeOpenedException or FileNotFoundException) { return false; }
    }

    private static int Run(int port, bool demo, bool silent, bool externalHub)
    {
        Environment.SetEnvironmentVariable("WEBVIEW2_DEFAULT_BACKGROUND_COLOR", "FF231C33");
        using var signal = new EventWaitHandle(false, EventResetMode.AutoReset, Activation);
        using var map = MemoryMappedFile.CreateOrOpen(Owner, sizeof(int));
        using var view = map.CreateViewAccessor(0, sizeof(int));
        view.Write(0, Environment.ProcessId);
        var prefs = ShellPrefs.Load(demo: demo);
        using var backend = new Backend(port, demo,
            externalHubOnly: externalHub || (!demo && prefs.ExternalHubOnly),
            externalHubWaitSeconds: prefs.EffectiveExternalHubWaitSeconds());
        var app = new Application { ShutdownMode = ShutdownMode.OnMainWindowClose };
        var window = new ShellWindow(backend, silent, prefs);
        var wait = ThreadPool.RegisterWaitForSingleObject(signal,
            (_, _) => window.Dispatcher.BeginInvoke(window.ActivateShell), null, Timeout.Infinite, false);
        try { return app.Run(window); }
        finally { wait.Unregister(null); view.Write(0, 0); }
    }

    [DllImport("user32.dll")] private static extern bool AllowSetForegroundWindow(int pid);
}
