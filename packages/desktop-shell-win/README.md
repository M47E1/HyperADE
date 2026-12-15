# HyperADE Windows Desktop Shell — Wave 3D

独立的 Windows x64 WPF + WebView2 桌面壳，不含 Electron，也不内置 Python、Hub 或运行时。构建机需要 .NET 8 SDK；运行机需要 **.NET 8 Desktop Runtime x64**、**WebView2 Evergreen Runtime**，以及兼容 Hub 的 Python。Windows 11 支持 DWM 圆角；旧版 Windows 不支持的外观属性会被忽略。

## 构建与搬运

```powershell
cd packages/desktop-shell-win
dotnet build -c Release
& .\bin\Release\net8.0-windows\win-x64\HyperADEShell.exe
```

搬运时复制整个 `bin/Release/net8.0-windows/win-x64/`，不要只复制 exe。可以在仓库内直接运行（从 exe 向上查找 `packages/hub-gateway/hyperade_hub_gateway/`），也可以在 exe 旁放一个 `hub/`，把 Hub 和依赖的 Python 导入目录放进去：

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

仓库布局只使用显式的 Python 包父目录，前端已构建时将 `packages/web-ui/dist/` 传给 Hub。便携布局只将 `hub/` 本身加入 `PYTHONPATH`，并使用旁边的 `web-dist/`。Python 优先使用 `HYPERADE_PYTHON` 指定的绝对文件路径，否则查找 `PATH` 中的 `python.exe`。无需从某个固定工作目录启动。

```powershell
.\HyperADEShell.exe --port 18089 --demo
```

只接受 `--port <1024-65535>`（默认 `18089`）和 `--demo`。`--demo` 只传给新建的 Hub，不会切换已通过验证的 Hub，也不会改变已运行桌面壳的启动参数。

## Hub 与前端接入

- 自启 Hub 进入桌面壳专属的 Job Object 后才真正开始运行。正常退出时先关 stdin，让 Hub 有约 1.8 秒主动关闭；随后关闭 Job 句柄，系统回收剩余子孙进程。崩溃时也会关闭句柄，复用的外部 Hub 不受影响。
- Hub 发布 `%LOCALAPPDATA%\HyperADE\loopback.token`，文件仅含 64 个 ASCII 十六进制字符，无 BOM、无换行。健康接口返回 HTTP 200、`{"ok":true,"service":"hyperade-hub","shell_protocol":1}` 和单个 `X-HyperADE-Proof`。Proof 用 **ASCII token 原文**作为 HMAC-SHA256 的密钥，消息为 `hyperade-health:` 加请求的 `X-HyperADE-Nonce`，结果用 64 个十六进制字符表示。
- 桌面壳在同一条已验证的 HTTP 连接上换取一次性浏览器票据。WebView2 导航后由 Hub 设置 `HttpOnly; SameSite=Strict` Cookie 并跳回根路径，不注入长期 token。外部资源和导航仍被拒绝；用户直接点击的 HTTPS 外链由默认浏览器打开。持久数据位于 `%LOCALAPPDATA%\HyperADE\WebView2`。
- 这是启动时的 Hub 身份校验，不是对每条 Chromium 连接做加密绑定。不要把同一端口交给其他服务；Hub 重启或 token 轮换后应重新启动桌面壳。

只有桌面壳内的前端显示拖动把手和窗口按钮。通过 `window.chrome.webview.postMessage` 发送 `drag`、`minimize`、`maximize`、`close` 和 `theme:dark|light`。

最小化进入托盘；点击图标或选择 **Show** 恢复。前端关闭、Alt+F4 或托盘 **Exit** 退出。

## 主机验收

1. 用源码和便携布局分别冷启动，确认打开同一前端，验证不同显示缩放下的拖动、缩放、最大化和主题切换。
2. 托盘中再启动一次 exe，确认恢复原窗口、没有第二个壳或后端；测试托盘 **Show / Exit**。正常退出和强制终止壳后，自启 Hub 及其子孙进程均应退出；另行启动并复用的 Hub 应继续运行。进程终止测试仅用隔离实例。
3. 分别使用正确、缺失、错误及重复的 proof，以及 63/65 字节或带换行的 token 校验启动；仅合法响应可进入页面。用隔离页面确认重定向、不同端口、外部资源均不收到 token，主动点击 HTTPS 外链只在系统浏览器打开，非字符串或非受信页面的桥接消息无效。
