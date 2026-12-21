using System.Runtime.InteropServices;
using System.Windows.Interop;

namespace HyperADE.DesktopShell;

internal sealed class TrayIcon : IDisposable
{
    private const int Callback = 0x8001; // WM_APP + 1
    private const int Add = 0, Modify = 1, Delete = 2, SetVersion = 4;
    private readonly HwndSource source;
    private readonly Action show, exit, balloonClick;
    private readonly int taskbarCreated = RegisterWindowMessage("TaskbarCreated");
    private readonly nint icon;
    private readonly bool ownsIcon;
    private NotifyData data;
    internal bool Available { get; private set; }

    internal TrayIcon(HwndSource source, Action show, Action exit, Action? balloonClick = null)
    {
        this.source = source;
        this.show = show;
        this.exit = exit;
        this.balloonClick = balloonClick ?? show;
        nint extracted = 0;
        string? exe = Environment.ProcessPath;
        if (!string.IsNullOrEmpty(exe) && ExtractIconExW(exe, 0, 0, out extracted, 1) > 0 && extracted != 0)
        {
            icon = extracted;
            ownsIcon = true;
        }
        else
        {
            icon = LoadIcon(0, 32512);
        }
        data = new NotifyData
        {
            Size = Marshal.SizeOf<NotifyData>(), Window = source.Handle, Id = 1, Flags = 0x87, // message | icon | tip | show tip
            Message = Callback, Icon = icon, Tip = "HyperADE", Info = "", InfoTitle = ""
        };
        source.AddHook(OnMessage);
        Register();
    }

    private void Register()
    {
        Available = ShellNotify(Add, ref data);
        if (Available)
        {
            data.Version = 4; // NOTIFYICON_VERSION_4, including keyboard activation
            ShellNotify(SetVersion, ref data);
        }
        else source.Dispatcher.BeginInvoke(show);
    }

    internal bool ShowBackgroundTip() =>
        ShowNotification("HyperADE", "HyperADE 已转入后台运行。点击系统托盘图标可恢复窗口。");

    internal bool ShowNotification(string title, string info, bool isError = false)
    {
        if (!Available) return false;
        string safeTitle = string.IsNullOrWhiteSpace(title) ? "HyperADE" : title.Trim();
        if (safeTitle.Length > 60) safeTitle = safeTitle[..60];
        string safeInfo = (info ?? "").Trim();
        if (safeInfo.Length > 240) safeInfo = safeInfo[..240];
        if (safeInfo.Length == 0) safeInfo = safeTitle;
        var tip = data;
        tip.Flags = 0x10; // NIF_INFO
        tip.InfoTitle = safeTitle;
        tip.Info = safeInfo;
        tip.InfoFlags = isError ? 3 : 1; // NIIF_ERROR : NIIF_INFO
        return ShellNotify(Modify, ref tip);
    }

    private nint OnMessage(nint hwnd, int message, nint wp, nint lp, ref bool handled)
    {
        if (message == taskbarCreated) Register();
        if (message != Callback) return 0;
        handled = true;
        switch ((int)lp & 0xffff)
        {
            case 0x400: // NIN_SELECT
            case 0x401: // NIN_KEYSELECT
            case 0x203: // WM_LBUTTONDBLCLK
                source.Dispatcher.BeginInvoke(show);
                break;
            case 0x405: // NIN_BALLOONUSERCLICK
                source.Dispatcher.BeginInvoke(balloonClick);
                break;
            case 0x007B: // WM_CONTEXTMENU
                if (GetCursorPos(out var cursor)) OpenMenu(hwnd, cursor.X, cursor.Y);
                break;
        }
        return 0;
    }

    private void OpenMenu(nint hwnd, int x, int y)
    {
        nint menu = CreatePopupMenu();
        if (menu == 0) return;
        try
        {
            AppendMenu(menu, 0, 1, "打开 HyperADE");
            AppendMenu(menu, 0, 2, "彻底退出");
            SetForegroundWindow(hwnd);
            int result = TrackPopupMenu(menu, 0x0102, x, y, 0, hwnd, 0); // RETURNCMD | RIGHTBUTTON
            PostMessage(hwnd, 0, 0, 0); // Let the menu dismiss on an outside click.
            if (result is 1 or 2) source.Dispatcher.BeginInvoke(result == 1 ? show : exit);
        }
        finally { DestroyMenu(menu); }
    }

    public void Dispose()
    {
        if (Available) ShellNotify(Delete, ref data);
        Available = false;
        source.RemoveHook(OnMessage);
        if (ownsIcon && icon != 0) DestroyIcon(icon);
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct NotifyData
    {
        public int Size;
        public nint Window;
        public int Id, Flags, Message;
        public nint Icon;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Tip;
        public int State, StateMask;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string Info;
        public int Version;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 64)] public string InfoTitle;
        public int InfoFlags;
        public Guid Guid;
        public nint BalloonIcon;
    }

    [StructLayout(LayoutKind.Sequential)] private struct Point { public int X, Y; }
    [DllImport("user32.dll")] private static extern bool GetCursorPos(out Point point);
    [DllImport("shell32.dll", EntryPoint = "Shell_NotifyIconW")] private static extern bool ShellNotify(int message, ref NotifyData data);
    [DllImport("shell32.dll", CharSet = CharSet.Unicode)] private static extern uint ExtractIconExW(string file, int index, nint large, out nint small, uint count);
    [DllImport("user32.dll", EntryPoint = "LoadIconW")] private static extern nint LoadIcon(nint instance, nint resource);
    [DllImport("user32.dll")] private static extern bool DestroyIcon(nint icon);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int RegisterWindowMessage(string name);
    [DllImport("user32.dll")] private static extern nint CreatePopupMenu();
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern bool AppendMenu(nint menu, int flags, nuint id, string label);
    [DllImport("user32.dll")] private static extern int TrackPopupMenu(nint menu, int flags, int x, int y, int reserved, nint owner, nint rect);
    [DllImport("user32.dll")] private static extern bool DestroyMenu(nint menu);
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(nint hwnd);
    [DllImport("user32.dll", EntryPoint = "PostMessageW")] private static extern bool PostMessage(nint hwnd, int msg, nint wp, nint lp);
}
