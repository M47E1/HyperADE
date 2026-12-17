using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

namespace HyperADE.DesktopShell;

internal static class DesktopShortcut
{
    private static Guid LinkClass => new("00021401-0000-0000-C000-000000000046");
    private static string ShortcutPath()
    {
        string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        if (!Path.IsPathFullyQualified(desktop))
            throw new DirectoryNotFoundException("找不到当前用户的桌面目录。");
        return Path.Combine(desktop, "HyperADE.lnk");
    }

    internal static bool Exists()
    {
        string path = ShortcutPath();
        if (!File.Exists(path)) return false;
        object link = Activator.CreateInstance(Type.GetTypeFromCLSID(LinkClass, throwOnError: true)!)!;
        try
        {
            ((IPersistFile)link).Load(path, 0);
            var target = new StringBuilder(32768);
            ((IShellLinkW)link).GetPath(target, target.Capacity, 0, 4); // SLGP_RAWPATH; do not resolve it.
            return string.Equals(target.ToString(), Environment.ProcessPath, StringComparison.OrdinalIgnoreCase);
        }
        finally { Marshal.FinalReleaseComObject(link); }
    }

    internal static void Remove()
    {
        if (Exists()) File.Delete(ShortcutPath());
    }

    internal static void Create()
    {
        string exe = Environment.ProcessPath ?? throw new InvalidOperationException("无法识别桌面端程序路径。");
        string folder = Path.GetDirectoryName(exe)!;
        string path = ShortcutPath();
        if (File.Exists(path) && !Exists()) throw new InvalidOperationException("桌面上已有指向其他安装位置的 HyperADE 快捷方式。");
        string icon = Path.Combine(folder, "hyperade.ico");
        object link = Activator.CreateInstance(Type.GetTypeFromCLSID(LinkClass, throwOnError: true)!)!;
        try
        {
            var shellLink = (IShellLinkW)link;
            shellLink.SetPath(exe);
            shellLink.SetWorkingDirectory(folder);
            shellLink.SetDescription("HyperADE");
            shellLink.SetIconLocation(File.Exists(icon) ? icon : exe, 0);
            ((IPersistFile)link).Save(path, true);
        }
        finally { Marshal.FinalReleaseComObject(link); }
    }

    // IUnknown vtable order from shobjidl_core.h. Unused slots remain declared.
    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellLinkW
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, nint findData, uint flags);
        void GetIDList(out nint pidl);
        void SetIDList(nint pidl);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder args, int size);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
        void GetHotkey(out ushort key);
        void SetHotkey(ushort key);
        void GetShowCmd(out int command);
        void SetShowCmd(int command);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
        void Resolve(nint hwnd, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }
}
