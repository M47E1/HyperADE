using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Shell;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;

namespace HyperADE.DesktopShell;

internal sealed class ShellWindow : Window
{
    private static readonly Thickness ResizeEdge = new(6);
    private readonly Backend backend;
    private readonly Grid content = new() { Margin = ResizeEdge };
    private readonly CancellationTokenSource stopping = new();
    private readonly WebView2 web = new();
    private WindowState restore = WindowState.Normal;
    private TrayIcon? tray;
    private nint hwnd;
    private bool allowExit;
    private bool cleanedUp;
    private readonly ShellPrefs prefs = ShellPrefs.Load();
    private bool hubOperation;
    private bool updateOperation;
    private string hubStatus = "connected";

    internal ShellWindow(Backend backend, bool silent)
    {
        this.backend = backend;
        Title = "HyperADE";
        Width = 1420; Height = 900; MinWidth = 700; MinHeight = 480;
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        WindowStyle = WindowStyle.None;
        ShowActivated = ShowInTaskbar = !silent;
        Opacity = silent ? 0 : 1;
        Background = new SolidColorBrush(Color.FromRgb(35, 28, 51));
        Content = content;
        content.Children.Add(new TextBlock
        {
            Text = "Starting HyperADE…", Foreground = Brushes.White,
            HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center
        });
        WindowChrome.SetWindowChrome(this, new WindowChrome
        {
            CaptionHeight = 0, GlassFrameThickness = new Thickness(1), ResizeBorderThickness = ResizeEdge,
            CornerRadius = new CornerRadius(0), UseAeroCaptionButtons = false
        });
        SourceInitialized += (_, _) =>
        {
            hwnd = new WindowInteropHelper(this).Handle;
            SetTheme(1);
            int rounded = 2; // DWMWCP_ROUND
            DwmSetWindowAttribute(hwnd, 33, ref rounded, sizeof(int));
            tray = new TrayIcon(HwndSource.FromHwnd(hwnd)!, ActivateShell, ExitShell);
        };
        StateChanged += (_, _) =>
        {
            if (WindowState != WindowState.Minimized) { restore = WindowState; UpdateFrame(); }
        };
        SizeChanged += (_, _) => UpdateFrame();
        LocationChanged += (_, _) => UpdateFrame();
        DpiChanged += (_, _) => UpdateFrame();
        Closing += (_, e) =>
        {
            if (!allowExit && prefs.CloseToTray && tray?.Available == true)
            {
                e.Cancel = true;
                Hide();
                ShowInTaskbar = false;
                if (!prefs.TrayTipShown && tray.ShowBackgroundTip())
                {
                    prefs.TrayTipShown = true;
                    try { prefs.Save(); }
                    catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
                }
                return;
            }
            Cleanup();
        };
        Closed += (_, _) => Cleanup();
        if (Application.Current is { } app) app.SessionEnding += OnSessionEnding;
        Loaded += Start;
        backend.HubExited += OnHubExited;
        if (silent) Loaded += (_, _) => { if (tray?.Available == true) Hide(); else ActivateShell(); };
    }

    private void OnSessionEnding(object? sender, SessionEndingCancelEventArgs e) => allowExit = true;

    private bool IsStopping => cleanedUp || stopping.IsCancellationRequested ||
        Dispatcher.HasShutdownStarted || Dispatcher.HasShutdownFinished;

    // Closing can re-enter through a modal dialog. A failed exit step must not skip the others.
    private static void TryOnExit(Action action)
    {
        try { action(); }
        catch (Exception) { }
    }

    private void Cleanup()
    {
        if (cleanedUp) return;
        cleanedUp = true;
        TryOnExit(stopping.Cancel);
        TryOnExit(() => { if (Application.Current is { } app) app.SessionEnding -= OnSessionEnding; });
        TryOnExit(() => backend.HubExited -= OnHubExited);
        TryOnExit(() => tray?.Dispose());
        TryOnExit(web.Dispose);
    }

    internal void ExitShell()
    {
        allowExit = true;
        Close();
    }

    internal void ActivateShell()
    {
        if (stopping.IsCancellationRequested) return;
        ShowInTaskbar = true;
        Opacity = 1;
        if (!IsVisible) Show();
        if (WindowState == WindowState.Minimized) WindowState = restore;
        Activate();
        if (hwnd != 0) SetForegroundWindow(hwnd);
    }

    private async void Start(object sender, RoutedEventArgs args)
    {
        Loaded -= Start;
        try
        {
            await StartBackendAndBrowserAsync();
            if (stopping.IsCancellationRequested) return;
            var session = await backend.BrowserSessionAsync(stopping.Token);
            if (stopping.IsCancellationRequested) return;
            content.Children.RemoveAt(0);
            SetSession(web.CoreWebView2, session);
            web.CoreWebView2.Navigate(backend.Origin.AbsoluteUri);
        }
        catch (Exception ex)
        {
            allowExit = true;
            TryOnExit(() => ShowStartupError(ex));
            TryOnExit(() =>
            {
                if (!IsStopping && Application.Current is { } app &&
                    !app.Dispatcher.HasShutdownStarted && !app.Dispatcher.HasShutdownFinished)
                    app.Shutdown(1);
            });
            Cleanup();
        }
    }

    private void ShowStartupError(Exception ex)
    {
        if (IsStopping) return;
        ActivateShell();
        if (IsStopping) return;
        if (ex is not WebView2RuntimeNotFoundException)
        {
            MessageBox.Show(this, ex.Message, Title, MessageBoxButton.OK, MessageBoxImage.Error);
            return;
        }
        const string url = "https://developer.microsoft.com/microsoft-edge/webview2/";
        const string message = "未找到 Microsoft Edge WebView2 Evergreen Runtime，HyperADE 无法启动。\n\n" +
            "请下载并运行 Evergreen Bootstrapper（在线安装程序），安装完成后重新打开 HyperADE。\n\n" +
            "现在打开微软官方下载页吗？\n" + url;
        var result = MessageBox.Show(this, message, Title, MessageBoxButton.YesNo, MessageBoxImage.Error,
            MessageBoxResult.No);
        if (!IsStopping && result == MessageBoxResult.Yes) OpenHttps(url);
    }

    private async Task StartBackendAndBrowserAsync()
    {
        using var startup = CancellationTokenSource.CreateLinkedTokenSource(stopping.Token);
        var backendReady = backend.StartAsync(startup.Token);
        try { await InitializeBrowserAsync(); }
        catch
        {
            startup.Cancel();
            // Observe the backend task without masking the browser failure.
            await backendReady.ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
            throw;
        }
        await backendReady;
    }

    private async Task InitializeBrowserAsync()
    {
        var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(Program.DataDirectory, "WebView2"),
            new CoreWebView2EnvironmentOptions("--no-proxy-server"));
        if (stopping.IsCancellationRequested) return;
        content.Children.Add(web);
        await web.EnsureCoreWebView2Async(environment);
        if (!stopping.IsCancellationRequested) Configure(web.CoreWebView2, environment);
    }

    private bool Trusted(string? uri) => uri?.StartsWith(backend.Origin.AbsoluteUri, StringComparison.Ordinal) == true;

    private void Configure(CoreWebView2 core, CoreWebView2Environment environment)
    {
        var settings = core.Settings;
        settings.AreHostObjectsAllowed = settings.AreDevToolsEnabled = settings.AreDefaultContextMenusEnabled =
            settings.IsStatusBarEnabled = settings.AreBrowserAcceleratorKeysEnabled = settings.IsZoomControlEnabled = false;
        core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All, CoreWebView2WebResourceRequestSourceKinds.All);
        core.WebResourceRequested += (_, e) =>
        {
            if (!Trusted(e.Request.Uri))
                e.Response = environment.CreateWebResourceResponse(null, 403, "Blocked", "");
        };
        core.NavigationStarting += (_, e) =>
        {
            if (Trusted(e.Uri)) return;
            e.Cancel = true;
            if (e.IsUserInitiated && !e.IsRedirected) OpenHttps(e.Uri);
        };
        core.FrameNavigationStarting += (_, e) => e.Cancel = !Trusted(e.Uri);
        core.LaunchingExternalUriScheme += (_, e) => e.Cancel = true;
        core.NewWindowRequested += (_, e) =>
        {
            e.Handled = true;
            if (e.IsUserInitiated && !Trusted(e.Uri)) OpenHttps(e.Uri);
        };
        core.WebMessageReceived += async (_, e) =>
        {
            if (!backend.BrowserVerified || !Trusted(e.Source) || !Trusted(core.Source)) return;
            string message;
            try { message = e.TryGetWebMessageAsString(); }
            catch (ArgumentException) { return; }
            const string update = "apply_update:";
            if (message.StartsWith(update, StringComparison.Ordinal))
            {
                string version = message[update.Length..];
                if (!updateOperation && !hubOperation && UpdateCoordinator.ValidVersion(version))
                {
                    updateOperation = true;
                    _ = Dispatcher.BeginInvoke(new Func<Task>(() => ApplyUpdateAsync(core, version)));
                }
                else await Publish(core, "hyperade:update-status", new { status = "error", message = "桌面端正忙，或目标版本不受支持。" });
                return;
            }
            switch (message)
            {
                case "minimize": WindowState = WindowState.Minimized; break;
                case "maximize": WindowState = WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized; break;
                case "close": _ = Dispatcher.BeginInvoke(Close); break;
                case "drag": BeginDrag(); break;
                case "theme:dark": SetTheme(1); break;
                case "theme:light": SetTheme(0); break;
                case "create_shortcut": await CreateShortcutAsync(core); break;
                case "get_shell_prefs": await PublishPrefs(core); break;
                case "set_autostart:on": case "set_autostart:off":
                case "set_shortcut:on": case "set_shortcut:off":
                case "set_close_action:tray": case "set_close_action:exit":
                    await SetPreference(core, message); break;
                case "get_hub_status": await PublishHubStatus(core, hubStatus); break;
                case "reconnect_hub": case "restart_hub":
                    await RecoverHubAsync(core, message == "restart_hub"); break;
                case "pick_executable":
                    if (pickingExecutable) break;
                    pickingExecutable = true;
                    // Open modal UI only after the WebView2 callback returns.
                    _ = Dispatcher.BeginInvoke(new Func<Task>(() => PickExecutableAsync(core)));
                    break;
            }
        };
    }

    private bool pickingExecutable;

    private async Task ApplyUpdateAsync(CoreWebView2 core, string version)
    {
        const string channel = "hyperade:update-status";
        try
        {
            if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;
            if (!backend.OwnsHub || backend.OwnedHubExited)
            {
                await Publish(core, channel, new { status = "error", message = "请使用本窗口托管的 Hub 安装更新；不会操作外部 Hub。" });
                return;
            }
            if (MessageBox.Show(this, $"下载并安装 HyperADE {version}？校验完成后将退出并重新打开桌面端。请先保存当前工作。",
                "确认更新", MessageBoxButton.OKCancel, MessageBoxImage.Information, MessageBoxResult.Cancel) != MessageBoxResult.OK)
            {
                await Publish(core, channel, new { status = "cancelled" });
                return;
            }
            await Publish(core, channel, new { status = "working" });
            var offer = await backend.PrepareUpdateAsync(version, stopping.Token);
            if (stopping.IsCancellationRequested || !Trusted(core.Source) || backend.OwnedHubExited)
                throw new InvalidOperationException("本机 Hub 已改变，更新已取消。");
            await UpdateCoordinator.StartAsync(offer, backend.Origin.Port, stopping.Token);
            ExitShell();
        }
        catch (Exception ex)
        {
            if (!stopping.IsCancellationRequested)
                await Publish(core, channel, new { status = "error", message = ex is InvalidOperationException
                    ? ex.Message : "更新文件未能安全暂存或通过复核，当前版本未改变。" });
        }
        finally { updateOperation = false; }
    }

    private void SetSession(CoreWebView2 core, string session)
    {
        var cookie = core.CookieManager.CreateCookie(Backend.SessionCookie, session, backend.Origin.Host, "/");
        cookie.IsHttpOnly = true;
        cookie.SameSite = CoreWebView2CookieSameSiteKind.Strict;
        core.CookieManager.AddOrUpdateCookie(cookie);
    }

    private async Task Publish(CoreWebView2 core, string name, object payload)
    {
        if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;
        try
        {
            await core.ExecuteScriptAsync($"window.dispatchEvent(new CustomEvent({JsonSerializer.Serialize(name)}, {{ detail: {JsonSerializer.Serialize(payload)} }}));");
        }
        catch (Exception ex) when (ex is InvalidOperationException or COMException) { }
    }

    private Task PublishHubStatus(CoreWebView2 core, string status)
    {
        hubStatus = status;
        return Publish(core, "hyperade:hub-status", new { status, managed = backend.OwnsHub });
    }

    private void OnHubExited()
    {
        _ = Dispatcher.BeginInvoke(new Func<Task>(async () =>
        {
            if (stopping.IsCancellationRequested || hubOperation || !backend.OwnedHubExited) return;
            hubStatus = "exited";
            if (web.CoreWebView2 is { } core) await PublishHubStatus(core, "exited");
        }));
    }

    private async Task RecoverHubAsync(CoreWebView2 core, bool restart)
    {
        if (hubOperation || updateOperation || stopping.IsCancellationRequested) return;
        if (restart && !backend.OwnsHub) return;
        hubOperation = true;
        try
        {
            await PublishHubStatus(core, restart ? "restarting" : "reconnecting");
            if (restart) await backend.RestartAsync(stopping.Token);
            var session = await backend.BrowserSessionAsync(stopping.Token);
            if (!stopping.IsCancellationRequested && Trusted(core.Source))
            {
                SetSession(core, session);
                await PublishHubStatus(core, "connected");
            }
        }
        catch (Exception)
        {
            if (!stopping.IsCancellationRequested)
                await PublishHubStatus(core, backend.OwnedHubExited || restart ? "exited" : "error");
        }
        finally { hubOperation = false; }
    }

    private static bool PrefError(Exception ex) =>
        ex is IOException or UnauthorizedAccessException or InvalidOperationException or COMException or System.Security.SecurityException;

    private async Task PublishPrefs(CoreWebView2 core, string? error = null)
    {
        bool? shortcut = null, autostart = null;
        try { shortcut = DesktopShortcut.Exists(); }
        catch (Exception ex) when (PrefError(ex)) { }
        try { autostart = ShellPrefs.Autostart(backend.Origin.Port); }
        catch (Exception ex) when (PrefError(ex)) { }
        await Publish(core, "hyperade:shell-prefs", new { autostart, shortcut, close_to_tray = prefs.CloseToTray, error });
    }

    private async Task SetPreference(CoreWebView2 core, string message)
    {
        string? error = null;
        try
        {
            if (message.StartsWith("set_autostart:", StringComparison.Ordinal))
                ShellPrefs.SetAutostart(message.EndsWith(":on", StringComparison.Ordinal), backend.Origin.Port);
            else if (message == "set_shortcut:on") DesktopShortcut.Create();
            else if (message == "set_shortcut:off") DesktopShortcut.Remove();
            else
            {
                bool previous = prefs.CloseToTray;
                prefs.CloseToTray = message == "set_close_action:tray";
                try { prefs.Save(); }
                catch { prefs.CloseToTray = previous; throw; }
            }
        }
        catch (Exception ex) when (PrefError(ex))
        { error = "未能修改桌面设置，请检查当前用户权限或其他 HyperADE 安装。"; }
        await PublishPrefs(core, error);
    }

    private async Task PickExecutableAsync(CoreWebView2 core)
    {
        try
        {
            if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;
            bool ok = false, cancelled = false;
            string? path = null;
            try
            {
                var dialog = new Microsoft.Win32.OpenFileDialog
                {
                    Title = "选择 Agent 程序",
                    Filter = "可执行程序 (*.exe;*.cmd;*.bat;*.ps1)|*.exe;*.cmd;*.bat;*.ps1|所有文件 (*.*)|*.*",
                    CheckFileExists = true,
                    DereferenceLinks = true,
                    Multiselect = false
                };
                ok = dialog.ShowDialog(this) == true;
                cancelled = !ok;
                if (ok) path = dialog.FileName;
            }
            catch (Exception ex) when (ex is COMException or IOException or UnauthorizedAccessException or InvalidOperationException) { }

            if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;
            string detail = JsonSerializer.Serialize(new { ok, path, cancelled });
            await core.ExecuteScriptAsync($"window.dispatchEvent(new CustomEvent('hyperade:picked-file', {{ detail: {detail} }}));");
        }
        catch (Exception ex) when (ex is InvalidOperationException or COMException) { }
        finally { pickingExecutable = false; }
    }

    private async Task CreateShortcutAsync(CoreWebView2 core)
    {
        bool ok;
        string message;
        try
        {
            DesktopShortcut.Create();
            ok = true;
            message = "已在桌面创建或更新 HyperADE 快捷方式。";
        }
        catch (Exception ex) when (ex is COMException or IOException or UnauthorizedAccessException or InvalidOperationException)
        {
            ok = false;
            message = "未能创建桌面快捷方式，请确认当前用户的桌面目录可写。";
        }
        if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;
        string detail = JsonSerializer.Serialize(new { ok, message });
        try { await core.ExecuteScriptAsync($"window.dispatchEvent(new CustomEvent('hyperade:shortcut', {{ detail: {detail} }}));"); }
        catch (Exception ex) when (ex is InvalidOperationException or COMException) { /* WebView closed or navigated. */ }
        await PublishPrefs(core);
    }

    private static void OpenHttps(string url)
    {
        if (!Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme != Uri.UriSchemeHttps ||
            uri.UserInfo.Length != 0 || uri.Host.Length == 0) return;
        try { Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true })?.Dispose(); }
        catch (Win32Exception) { }
    }

    private void BeginDrag()
    {
        if (GetAsyncKeyState(1) >= 0 || !GetCursorPos(out var cursor)) return;
        ReleaseCapture();
        PostMessage(hwnd, 0x00A1, 2, (cursor.X & 0xffff) | (cursor.Y << 16)); // WM_NCLBUTTONDOWN, HTCAPTION
    }

    private void SetTheme(int dark) => DwmSetWindowAttribute(hwnd, 20, ref dark, sizeof(int));

    private void UpdateFrame()
    {
        if (WindowState != WindowState.Maximized) { content.Margin = ResizeEdge; return; }
        var info = new MonitorInfo { Size = Marshal.SizeOf<MonitorInfo>() };
        if (!GetWindowRect(hwnd, out var outer) || !GetMonitorInfo(MonitorFromWindow(hwnd, 2), ref info)) return;
        var dpi = VisualTreeHelper.GetDpi(this);
        var work = info.Work;
        content.Margin = new Thickness(Math.Max(0, work.Left - outer.Left) / dpi.DpiScaleX,
            Math.Max(0, work.Top - outer.Top) / dpi.DpiScaleY,
            Math.Max(0, outer.Right - work.Right) / dpi.DpiScaleX,
            Math.Max(0, outer.Bottom - work.Bottom) / dpi.DpiScaleY);
    }

    [StructLayout(LayoutKind.Sequential)] private struct Point { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)] private struct Rect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] private struct MonitorInfo { public int Size; public Rect Monitor, Work; public int Flags; }
    [DllImport("dwmapi.dll")] private static extern int DwmSetWindowAttribute(nint hwnd, int attribute, ref int value, int size);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(nint hwnd, out Rect rect);
    [DllImport("user32.dll")] private static extern nint MonitorFromWindow(nint hwnd, uint flags);
    [DllImport("user32.dll", EntryPoint = "GetMonitorInfoW")] private static extern bool GetMonitorInfo(nint monitor, ref MonitorInfo info);
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] private static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")] private static extern bool ReleaseCapture();
    [DllImport("user32.dll", EntryPoint = "PostMessageW")] private static extern bool PostMessage(nint hwnd, int msg, nint wp, nint lp);
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(nint hwnd);
}
