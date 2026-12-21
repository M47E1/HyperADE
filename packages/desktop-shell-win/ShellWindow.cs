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
    private CancellationTokenSource? attempt;
    private CancellationTokenSource? render;
    private WebView2? web;
    private WindowState restore = WindowState.Normal;
    private TrayIcon? tray;
    private nint hwnd;
    private bool allowExit;
    private bool cleanedUp;
    private readonly ShellPrefs prefs;
    private bool hubOperation;
    private bool updateOperation;
    private Task<UpdateOffer?>? prepareTask;
    private string? prepareVersion;
    private long prepareSeq;
    private UpdateOffer? preparedOffer;
    private readonly HubRestartWindow autoRestarts = new();
    private string hubStatus = "connected";
    private string? pendingNotifyHash;

    internal ShellWindow(Backend backend, bool silent, ShellPrefs prefs)
    {
        this.backend = backend;
        this.prefs = prefs;
        Title = "HyperADE";
        Width = 1420; Height = 900; MinWidth = 700; MinHeight = 480;
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        WindowStyle = WindowStyle.None;
        ShowActivated = ShowInTaskbar = !silent;
        Opacity = silent ? 0 : 1;
        Background = new SolidColorBrush(Color.FromRgb(35, 28, 51));
        Content = content;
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
            tray = new TrayIcon(HwndSource.FromHwnd(hwnd)!, ActivateShell, ExitShell, ActivateFromNotification);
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
            if (!allowExit && !IsStopping && prefs.CloseToTray && tray?.Available == true)
            {
                e.Cancel = true;
                Hide();
                ShowInTaskbar = false;
                if (!prefs.TrayTipShown)
                {
                    pendingNotifyHash = null;
                    if (tray.ShowBackgroundTip())
                    {
                        prefs.TrayTipShown = true;
                        try { prefs.Save(); }
                        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
                    }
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
        TryOnExit(EndAttempt);
    }

    internal void ExitShell()
    {
        allowExit = true;
        Close();
    }

    internal void ActivateShell()
    {
        if (IsStopping) return;
        ShowInTaskbar = true;
        Opacity = 1;
        if (!IsVisible) Show();
        if (WindowState == WindowState.Minimized) WindowState = restore;
        Activate();
        if (hwnd != 0) SetForegroundWindow(hwnd);
    }

    private void ActivateFromNotification()
    {
        ActivateShell();
        string? hash = pendingNotifyHash;
        pendingNotifyHash = null;
        if (hash is not null && web?.CoreWebView2 is { } core)
            _ = Publish(core, "hyperade:navigate-hash", new { hash });
    }

    private static bool IsSafeNotifyHash(string? hash)
    {
        if (string.IsNullOrEmpty(hash) || hash.Length > 200 || hash[0] != '#') return false;
        for (int i = 1; i < hash.Length; i++)
        {
            char c = hash[i];
            bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')
                || c is '_' or '/' or '?' or '=' or '&' or '-';
            if (!ok) return false;
        }
        return true;
    }

    private async void Start(object sender, RoutedEventArgs args)
    {
        Loaded -= Start;
        await LoadAsync(false);
    }

    private void FailStartup(Exception ex)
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

    private async Task StartBackendAndBrowserAsync(bool restart, CancellationToken ct)
    {
        // Browser callbacks live for the whole attempt, not just backend startup.
        using var startup = CancellationTokenSource.CreateLinkedTokenSource(ct);
        var backendReady = restart ? backend.RestartAsync(startup.Token) : backend.StartAsync(startup.Token);
        try { await InitializeBrowserAsync(ct); }
        catch
        {
            TryOnExit(startup.Cancel);
            // Observe the backend task without masking the browser failure.
            await backendReady.ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
            throw;
        }
        await backendReady;
    }

    private void EndAttempt()
    {
        using var previous = attempt;
        using var browser = web;
        attempt = null;
        web = null;
        pendingNotifyHash = null;
        ClearPreparedUpdate();
        previous?.Cancel();
        EndRender();
        content.Children.Clear();
    }

    private async Task LoadAsync(bool restart)
    {
        if (IsStopping || hubOperation || updateOperation || (restart && !backend.OwnsHub)) return;
        try
        {
            EndAttempt();
            attempt = CancellationTokenSource.CreateLinkedTokenSource(stopping.Token);
            await LoadPageAsync(restart, attempt.Token);
        }
        catch (Exception ex) { FailStartup(ex); }
    }

    private async Task LoadPageAsync(bool restart, CancellationToken ct)
    {
        content.Children.Add(new TextBlock
        {
            Text = restart ? "正在重启本机 Hub…" : "正在加载 HyperADE…", Foreground = Brushes.White,
            HorizontalAlignment = HorizontalAlignment.Center, VerticalAlignment = VerticalAlignment.Center
        });
        try
        {
            await StartBackendAndBrowserAsync(restart, ct);
            ct.ThrowIfCancellationRequested();
            var session = await backend.BrowserSessionAsync(ct);
            ct.ThrowIfCancellationRequested();
            content.Children.RemoveAt(0);
            hubStatus = "connected";
            var core = web?.CoreWebView2 ?? throw new InvalidOperationException("WebView2 未完成初始化。");
            SetSession(core, session);
            WatchRender(ct);
            core.Navigate(backend.Origin.AbsoluteUri);
        }
        catch (Exception ex)
        {
            if (ct.IsCancellationRequested || IsStopping) return;
            if (ex is WebView2RuntimeNotFoundException) throw;
            ShowRecovery(ct, "无法启动本机 Hub 或 WebView2：" + ex.Message);
        }
    }

    private void ShowRecovery(CancellationToken ct, string reason)
    {
        if (ct.IsCancellationRequested || IsStopping) return;
        if (backend.OwnedHubExited && backend.LastHubError is { } detail) reason += " " + detail;
        // Leave the WebView2 callback before disposing its native window.
        _ = Dispatcher.BeginInvoke(new Action(() =>
        {
            if (ct.IsCancellationRequested) return;
            try { RenderRecovery(reason); }
            catch (Exception ex) { FailStartup(ex); }
        }));
    }

    private void RenderRecovery(string reason)
    {
        EndAttempt();
        var accent = new SolidColorBrush(Color.FromRgb(235, 122, 217));
        var panel = new StackPanel();
        panel.Children.Add(new TextBlock
        {
            Text = "HyperADE 未能加载", Foreground = Brushes.White, FontSize = 24, FontWeight = FontWeights.SemiBold
        });
        panel.Children.Add(new ScrollViewer
        {
            MaxHeight = 180, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, Margin = new Thickness(0, 16, 0, 24),
            Content = new TextBlock { Text = reason, Foreground = Brushes.White, TextWrapping = TextWrapping.Wrap }
        });
        var actions = new StackPanel { Orientation = Orientation.Horizontal };
        void AddButton(string label, RoutedEventHandler click, bool primary = false)
        {
            var button = new Button
            {
                Content = label, Padding = new Thickness(18, 10, 18, 10), Margin = new Thickness(0, 0, 12, 0),
                BorderThickness = new Thickness(0), Background = primary ? accent : this.Background,
                Foreground = primary ? this.Background : Brushes.White
            };
            button.Click += click;
            actions.Children.Add(button);
        }
        AddButton(backend.ExternalHubOnly ? "重试连接" : "重试加载", async (_, _) => await LoadAsync(false), true);
        if (!backend.ExternalHubOnly && backend.OwnsHub) AddButton("重启本机 Hub", async (_, _) => await LoadAsync(true));
        AddButton("退出", (_, _) => ExitShell());
        panel.Children.Add(actions);
        // Replace visible content immediately, but keep silent/tray windows hidden.
        content.Children.Add(new Border
        {
            Width = 560, VerticalAlignment = VerticalAlignment.Center, Padding = new Thickness(32),
            CornerRadius = new CornerRadius(16), Background = new SolidColorBrush(Color.FromRgb(59, 47, 86)), Child = panel
        });
    }

    private async Task InitializeBrowserAsync(CancellationToken ct)
    {
        var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(Program.DataDirectory, "WebView2"),
            new CoreWebView2EnvironmentOptions("--no-proxy-server"));
        ct.ThrowIfCancellationRequested();
        var browser = new WebView2();
        web = browser;
        content.Children.Add(browser);
        await browser.EnsureCoreWebView2Async(environment);
        ct.ThrowIfCancellationRequested();
        Configure(browser.CoreWebView2, environment, ct);
    }

    private bool Trusted(string? uri) => uri?.StartsWith(backend.Origin.AbsoluteUri, StringComparison.Ordinal) == true;

    private void EndRender()
    {
        render?.Cancel();
        render?.Dispose();
        render = null;
    }

    private void WatchRender(CancellationToken ct)
    {
        EndRender();
        render = CancellationTokenSource.CreateLinkedTokenSource(ct);
        _ = RenderTimeoutAsync(render.Token);
    }

    private async Task RenderTimeoutAsync(CancellationToken ct)
    {
        try { await Task.Delay(TimeSpan.FromSeconds(12), ct); }
        catch (OperationCanceledException) { return; }
        ShowRecovery(ct, "首屏在 12 秒内未能渲染。页面可能无响应或前端资源缺失，请检查本机 Hub 和安装包后重试。");
    }

    private async Task ConfirmRenderAsync(CoreWebView2 core, CancellationToken ct)
    {
        try
        {
            while (!ct.IsCancellationRequested && Trusted(core.Source))
            {
                var rendered = await core.ExecuteScriptAsync("Boolean(document.getElementById('app')?.childElementCount)")
                    .WaitAsync(ct);
                ct.ThrowIfCancellationRequested();
                if (rendered == "true") { EndRender(); return; }
                await Task.Delay(200, ct);
            }
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (Exception ex) when (ex is InvalidOperationException or COMException or OperationCanceledException)
        {
            ShowRecovery(ct, "无法确认首屏渲染，请重试加载 WebView2。");
        }
    }

    private void Configure(CoreWebView2 core, CoreWebView2Environment environment, CancellationToken ct)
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
        ulong? navigation = null;
        core.NavigationStarting += (_, e) =>
        {
            if (ct.IsCancellationRequested) { e.Cancel = true; return; }
            if (Trusted(e.Uri))
            {
                if (navigation.HasValue && navigation != e.NavigationId) WatchRender(ct);
                navigation = e.NavigationId;
                return;
            }
            e.Cancel = true;
            if (e.IsUserInitiated && !e.IsRedirected) OpenHttps(e.Uri);
        };
        core.NavigationCompleted += async (_, e) =>
        {
            ulong id = e.NavigationId;
            if (ct.IsCancellationRequested || navigation != id || render is null) return;
            var current = render.Token;
            if (!e.IsSuccess || e.HttpStatusCode >= 400)
            {
                string error = e.HttpStatusCode >= 400 ? $"HTTP {e.HttpStatusCode}" : e.WebErrorStatus.ToString();
                ShowRecovery(current, $"无法加载本机 Hub 页面（{error}）。请检查 Hub 和端口后重试。");
                return;
            }
            await ConfirmRenderAsync(core, current);
        };
        core.ProcessFailed += (_, e) =>
        {
            if (e.ProcessFailedKind is CoreWebView2ProcessFailedKind.BrowserProcessExited
                or CoreWebView2ProcessFailedKind.RenderProcessExited or CoreWebView2ProcessFailedKind.RenderProcessUnresponsive)
                ShowRecovery(ct, "WebView2 浏览器或渲染进程已退出或无响应，请重试加载。");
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
            if (ct.IsCancellationRequested || !backend.BrowserVerified || !Trusted(e.Source) || !Trusted(core.Source)) return;
            string message;
            try { message = e.TryGetWebMessageAsString(); }
            catch (ArgumentException) { return; }
            const string prepareUpdate = "prepare_update:";
            if (message.StartsWith(prepareUpdate, StringComparison.Ordinal))
            {
                string version = message[prepareUpdate.Length..];
                if (prepareTask is null && !updateOperation && !hubOperation &&
                    UpdateCoordinator.ValidVersion(version) && backend.OwnsHub && !backend.OwnedHubExited)
                {
                    if (preparedOffer?.Version == version)
                        await Publish(core, "hyperade:update-status", new { status = "ready", version = preparedOffer.Version });
                    else
                    {
                        long seq = ++prepareSeq;
                        prepareVersion = version;
                        prepareTask = PrepareUpdateSilentlyAsync(core, version, seq);
                    }
                }
                else await Publish(core, "hyperade:update-status", new { status = "prepare_skipped" });
                return;
            }
            const string installPrepared = "install_prepared_update:";
            if (message.StartsWith(installPrepared, StringComparison.Ordinal))
            {
                string version = message[installPrepared.Length..];
                if (!updateOperation && !hubOperation && UpdateCoordinator.ValidVersion(version))
                {
                    updateOperation = true;
                    _ = Dispatcher.BeginInvoke(new Func<Task>(() => InstallPreparedUpdateAsync(core, version)));
                }
                else await Publish(core, "hyperade:update-status", new { status = "error", message = "桌面端正忙，或目标版本不受支持。" });
                return;
            }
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
            const string desktopNotify = "desktop_notify:";
            if (message.StartsWith(desktopNotify, StringComparison.Ordinal))
            {
                if (message.Length <= 2048)
                {
                    try
                    {
                        using var doc = JsonDocument.Parse(message[desktopNotify.Length..]);
                        if (doc.RootElement.ValueKind == JsonValueKind.Object)
                        {
                            var root = doc.RootElement;
                            string title = root.TryGetProperty("title", out var t) && t.ValueKind == JsonValueKind.String
                                ? t.GetString() ?? "" : "";
                            string body = root.TryGetProperty("body", out var b) && b.ValueKind == JsonValueKind.String
                                ? b.GetString() ?? "" : "";
                            bool isError = root.TryGetProperty("error", out var err) && err.ValueKind == JsonValueKind.True;
                            string? hash = root.TryGetProperty("hash", out var h) && h.ValueKind == JsonValueKind.String
                                ? h.GetString() : null;
                            pendingNotifyHash = IsSafeNotifyHash(hash) ? hash : null;
                            tray?.ShowNotification(title, body, isError);
                        }
                    }
                    catch (JsonException) { }
                }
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
                case "start_managed_hub":
                    if (!backend.ExternalHubOnly && !backend.OwnsHub)
                        await RecoverHubAsync(core, restart: false, startManaged: true);
                    break;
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

    private void ClearPreparedUpdate()
    {
        preparedOffer = null;
        prepareVersion = null;
        prepareTask = null;
        prepareSeq++;
    }

    private async Task<UpdateOffer?> PrepareUpdateSilentlyAsync(CoreWebView2 core, string version, long seq)
    {
        const string channel = "hyperade:update-status";
        await Task.Yield();
        try
        {
            if (prepareSeq != seq || stopping.IsCancellationRequested || web?.CoreWebView2 != core ||
                !Trusted(core.Source) || !backend.OwnsHub || backend.OwnedHubExited || hubOperation)
            {
                if (prepareSeq == seq && !updateOperation) preparedOffer = null;
                return null;
            }
            var offer = await backend.PrepareUpdateAsync(version, stopping.Token);
            if (prepareSeq != seq || stopping.IsCancellationRequested || web?.CoreWebView2 != core ||
                !Trusted(core.Source) || !backend.OwnsHub || backend.OwnedHubExited || hubOperation)
            {
                if (prepareSeq == seq && !updateOperation) preparedOffer = null;
                return null;
            }
            preparedOffer = offer;
            if (!updateOperation)
                await Publish(core, channel, new { status = "ready", version = offer.Version });
            return offer;
        }
        catch (Exception)
        {
            if (prepareSeq == seq && prepareVersion == version)
            {
                if (!updateOperation) preparedOffer = null;
                if (!stopping.IsCancellationRequested && !updateOperation && !hubOperation)
                    await Publish(core, channel, new { status = "prepare_failed", version });
            }
            return null;
        }
        finally
        {
            if (prepareSeq == seq)
            {
                prepareTask = null;
                prepareVersion = null;
            }
        }
    }

    private async Task<UpdateOffer> ResolveUpdateOfferAsync(string version)
    {
        if (preparedOffer is { } ready && ready.Version == version) return ready;
        if (prepareTask is { } inflight && prepareVersion == version)
        {
            var offer = await inflight;
            if (offer is not null && offer.Version == version) return offer;
        }
        return await backend.PrepareUpdateAsync(version, stopping.Token);
    }

    private async Task InstallPreparedUpdateAsync(CoreWebView2 core, string version)
    {
        if ((preparedOffer?.Version == version || (prepareTask is not null && prepareVersion == version)) &&
            backend.OwnsHub && !backend.OwnedHubExited)
        {
            const string channel = "hyperade:update-status";
            try
            {
                if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;
                await Publish(core, channel, new { status = "working" });
                var readyOffer = await ResolveUpdateOfferAsync(version);
                if (stopping.IsCancellationRequested || !Trusted(core.Source) || !backend.OwnsHub || backend.OwnedHubExited)
                    throw new InvalidOperationException("本机 Hub 已改变，更新已取消。");
                await UpdateCoordinator.StartAsync(readyOffer, backend.Origin.Port, stopping.Token);
                preparedOffer = null;
                ExitShell();
            }
            catch (Exception ex)
            {
                if (preparedOffer?.Version == version) preparedOffer = null;
                if (!stopping.IsCancellationRequested)
                    await Publish(core, channel, new { status = "error", message = ex is InvalidOperationException
                        ? ex.Message : "更新文件未能安全暂存或通过复核，当前版本未改变。" });
            }
            finally { updateOperation = false; }
            return;
        }
        await ApplyUpdateAsync(core, version);
    }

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
                if (preparedOffer is { } cached && cached.Version == version)
                    await Publish(core, channel, new { status = "ready", version = cached.Version });
                return;
            }
            await Publish(core, channel, new { status = "working" });
            var offer = await ResolveUpdateOfferAsync(version);
            if (stopping.IsCancellationRequested || !Trusted(core.Source) || !backend.OwnsHub || backend.OwnedHubExited)
                throw new InvalidOperationException("本机 Hub 已改变，更新已取消。");
            await UpdateCoordinator.StartAsync(offer, backend.Origin.Port, stopping.Token);
            preparedOffer = null;
            ExitShell();
        }
        catch (Exception ex)
        {
            if (preparedOffer?.Version == version) preparedOffer = null;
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
        try
        {
            if (stopping.IsCancellationRequested || web?.CoreWebView2 != core || !Trusted(core.Source)) return;
            await core.ExecuteScriptAsync($"window.dispatchEvent(new CustomEvent({JsonSerializer.Serialize(name)}, {{ detail: {JsonSerializer.Serialize(payload)} }}));");
        }
        catch (Exception ex) when (ex is InvalidOperationException or COMException) { }
    }

    private Task PublishHubStatus(CoreWebView2 core, string status)
    {
        hubStatus = status;
        return Publish(core, "hyperade:hub-status", new
        {
            status, managed = backend.OwnsHub, external_only = backend.ExternalHubOnly,
            detail = status is "exited" or "error" ? backend.LastHubError : null
        });
    }

    private void OnHubExited()
    {
        _ = Dispatcher.BeginInvoke(new Func<Task>(async () =>
        {
            ClearPreparedUpdate();
            // Startup failures belong to LoadPageAsync, not a second concurrent launch.
            if (IsStopping || hubOperation || backend.ExternalHubOnly || !backend.BrowserVerified ||
                !backend.OwnedHubExited || web?.CoreWebView2 is not { } core) return;
            if (!updateOperation)
            {
                try { await Task.Delay(800, stopping.Token); }
                catch (OperationCanceledException) { return; }
                if (IsStopping || hubOperation || !backend.OwnedHubExited || web?.CoreWebView2 != core) return;
                if (!updateOperation && autoRestarts.TryTake(Environment.TickCount64))
                {
                    // An unfinished first navigation needs a fresh page as well as a session.
                    if (render is not null) await LoadAsync(true);
                    else await RecoverHubAsync(core, restart: true);
                    return;
                }
            }
            await PublishHubStatus(core, "exited");
        }));
    }

    private async Task RecoverHubAsync(CoreWebView2 core, bool restart, bool startManaged = false)
    {
        if (hubOperation || updateOperation || stopping.IsCancellationRequested || attempt is null) return;
        if (restart && !backend.OwnsHub) return;
        var ct = attempt.Token;
        hubOperation = true;
        ClearPreparedUpdate();
        try
        {
            if (restart || startManaged) EndRender();
            await PublishHubStatus(core, restart || startManaged ? "restarting" : "reconnecting");
            ct.ThrowIfCancellationRequested();
            if (startManaged) await backend.StartAsync(ct);
            else if (restart) await backend.RestartAsync(ct);
            var session = await backend.BrowserSessionAsync(ct);
            if (!ct.IsCancellationRequested && Trusted(core.Source))
            {
                SetSession(core, session);
                await PublishHubStatus(core, "connected");
            }
        }
        catch (Exception ex)
        {
            if (ct.IsCancellationRequested) return;
            if (startManaged) ShowRecovery(ct, "启动本机托管 Hub 失败：" + ex.Message);
            else if (restart)
            {
                await PublishHubStatus(core, "exited");
                ShowRecovery(ct, "本机 Hub 重启或登录失败：" + ex.Message);
            }
            else await PublishHubStatus(core, backend.OwnedHubExited ? "exited" : "error");
        }
        finally
        {
            hubOperation = false;
            // The new child may have exited while the connected event was in flight.
            if (!ct.IsCancellationRequested && hubStatus == "connected" && backend.OwnedHubExited) OnHubExited();
        }
    }

    private static bool PrefError(Exception ex) =>
        ex is IOException or UnauthorizedAccessException or InvalidOperationException or COMException or System.Security.SecurityException;

    private async Task PublishPrefs(CoreWebView2 core, string? error = null)
    {
        bool? shortcut = null, autostart = null;
        try { shortcut = DesktopShortcut.Exists(backend.Origin.Port); }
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
            else if (message == "set_shortcut:on") DesktopShortcut.Create(backend.Origin.Port);
            else if (message == "set_shortcut:off") DesktopShortcut.Remove(backend.Origin.Port);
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
            DesktopShortcut.Create(backend.Origin.Port);
            ok = true;
            message = "已在桌面创建或更新 HyperADE 快捷方式。";
        }
        catch (Exception ex) when (ex is COMException or IOException or UnauthorizedAccessException or InvalidOperationException)
        {
            ok = false;
            message = ex is InvalidOperationException ? ex.Message : "未能创建桌面快捷方式，请确认当前用户的桌面目录可写。";
        }
        await Publish(core, "hyperade:shortcut", new { ok, message });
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

internal sealed class HubRestartWindow
{
    private readonly Queue<long> attempts = new();

    internal bool TryTake(long now)
    {
        while (attempts.TryPeek(out long oldest) && now - oldest >= 60_000) attempts.Dequeue();
        if (attempts.Count >= 2) return false;
        attempts.Enqueue(now);
        return true;
    }
}
