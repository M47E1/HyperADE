# HyperADE Windows Desktop Shell — Wave 3D

独立的 Windows x64 WPF + WebView2 桌面壳，不含 Electron。构建机需要 .NET 8 SDK。Full 发行包自带 Python 3.12 和 .NET 8 Desktop Runtime；Lite 使用本机的 Python 3.10+ 和 .NET 8 Desktop Runtime x64。两者都使用 Windows 的 WebView2 Evergreen Runtime。

## 构建与搬运

```powershell
$out = Join-Path $env:TEMP ('HyperADE-build-' + [guid]::NewGuid().ToString('N'))
dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release -o $out
```

上面的命令从仓库根目录运行，只验证编译，不覆盖现有桌面壳。需要可搬运的包时，从仓库根目录运行 `scripts/package-win.ps1`（Lite）或 `scripts/package-win.ps1 -Standalone`（Full）。双击包内的 `HyperADEShell.exe` 即可进入真实模式，不要单独搬动 exe：

```text
HyperADEShell.exe
…其他构建输出…
hub/
  hyperade_hub_gateway/
  hyperade_loopback_auth/
  …Hub 的其他 Python 依赖…
web-dist/
  index.html
  assets/
```

源码布局从 exe 向上查找仓库。便携布局使用相邻的 `hub/`（Lite 的适配器位于 `hub/adapters.zip`）和 `web-dist/`。桌面壳将导入目录直接加入 Python 的 `sys.path`。查找顺序为 `HYPERADE_PYTHON` 指定的绝对路径、包内的 `python/python.exe`、`PATH`，最后检查当前用户安装的 Python。托管 Hub 数据写入 `%LOCALAPPDATA%\HyperADE\hub-data`，不依赖启动目录，也不写入程序目录。

只接受 `--port <1024-65535>`（默认 `18089`）和 `--demo`。`--demo` 只传给新建的 Hub，不会切换已通过验证的 Hub，也不会改变已运行桌面壳的启动参数。

## Hub 与前端接入

- 自启 Hub 进入桌面壳专属的 Job Object 后才真正开始运行。正常退出时先关 stdin，让 Hub 有约 1.8 秒主动关闭；随后关闭 Job 句柄，系统回收剩余子孙进程。崩溃时也会关闭句柄，复用的外部 Hub 不受影响。
- Hub 发布 `%LOCALAPPDATA%\HyperADE\loopback.token`，文件仅含 64 个 ASCII 十六进制字符，无 BOM、无换行。健康接口返回 HTTP 200、`{"ok":true,"service":"hyperade-hub","shell_protocol":1}` 和单个 `X-HyperADE-Proof`。Proof 用 **ASCII token 原文**作为 HMAC-SHA256 的密钥，消息为 `hyperade-health:` 加请求的 `X-HyperADE-Nonce`，结果用 64 个十六进制字符表示。
- 桌面壳在同一条已验证的 HTTP 连接上换取一次性浏览器票据。WebView2 导航后由 Hub 设置 `HttpOnly; SameSite=Strict` Cookie 并跳回根路径，不注入长期 token。外部资源和导航仍被拒绝；用户直接点击的 HTTPS 外链由默认浏览器打开。持久数据位于 `%LOCALAPPDATA%\HyperADE\WebView2`。
- 这是启动时的 Hub 身份校验，不是对每条 Chromium 连接做加密绑定。不要把同一端口交给其他服务；Hub 重启或 token 轮换后应重新启动桌面壳。

只有桌面壳内的前端显示拖动把手、窗口按钮和**创建桌面快捷方式**。快捷方式由验证过的本机页面请求，保存到当前用户的桌面，可重复创建更新；包内的 `Create-DesktopShortcut.ps1` 也能完成同样的操作。

最小化进入托盘；点击图标或选择 **Show** 恢复。前端关闭、Alt+F4 或托盘 **Exit** 退出。

## 主机验收

1. 用源码和便携布局分别冷启动，确认打开同一前端，验证不同显示缩放下的拖动、缩放、最大化和主题切换。
2. 托盘中再启动一次 exe，确认恢复原窗口、没有第二个壳或后端；测试托盘 **Show / Exit**。正常退出和强制终止壳后，自启 Hub 及其子孙进程均应退出；另行启动并复用的 Hub 应继续运行。进程终止测试仅用隔离实例。
3. 分别使用正确、缺失、错误及重复的 proof，以及 63/65 字节或带换行的 token 校验启动；仅合法响应可进入页面。用隔离页面确认重定向、不同端口、外部资源均不收到 token，主动点击 HTTPS 外链只在系统浏览器打开，非字符串或非受信页面的桥接消息无效。
