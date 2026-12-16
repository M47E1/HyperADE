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

    internal ShellWindow(Backend backend)
    {
        this.backend = backend;
        Title = "HyperADE";
        Width = 1420; Height = 900; MinWidth = 700; MinHeight = 480;
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        WindowStyle = WindowStyle.None;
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
            if (!allowExit && tray?.Available == true)
            {
                e.Cancel = true;
                Hide();
                ShowInTaskbar = false;
                return;
            }
            stopping.Cancel();
            tray?.Dispose();
            web.Dispose();
        };
        Loaded += Start;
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
            var backendReady = backend.StartAsync(stopping.Token);
            var browserReady = InitializeBrowserAsync();
            await Task.WhenAll(backendReady, browserReady);
            if (stopping.IsCancellationRequested) return;
            var browserUri = await backend.BrowserUriAsync(stopping.Token);
            if (stopping.IsCancellationRequested) return;
            content.Children.RemoveAt(0);
            web.CoreWebView2.Navigate(browserUri.AbsoluteUri);
        }
        catch (Exception ex)
        {
            if (stopping.IsCancellationRequested) return;
            ActivateShell();
            MessageBox.Show(this, ex.Message, Title, MessageBoxButton.OK, MessageBoxImage.Error);
            Application.Current.Shutdown(1);
        }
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
            switch (message)
            {
                case "minimize": WindowState = WindowState.Minimized; break;
                case "maximize": WindowState = WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized; break;
                case "close": _ = Dispatcher.BeginInvoke(Close); break;
                case "drag": BeginDrag(); break;
                case "theme:dark": SetTheme(1); break;
                case "theme:light": SetTheme(0); break;
                case "create_shortcut": await CreateShortcutAsync(core); break;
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
