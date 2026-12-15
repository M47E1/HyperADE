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
  …Hub 的其他 Python 依赖与前端资源…
```

仓库布局会把 `packages/`、直属包目录和 `packages/adapters/` 下的适配器目录加入子进程的 `PYTHONPATH`；打包布局同理使用 `hub/`。Python 优先使用 `HYPERADE_PYTHON` 指定的绝对文件路径，否则查找 `PATH` 中的 `python.exe`。无需从某个固定工作目录启动。

```powershell
.\HyperADEShell.exe --port 18089 --demo
```

只接受 `--port <1024-65535>`（默认 `18089`）和 `--demo`。`--demo` 只传给新建的 Hub，不会切换已通过验证的 Hub，也不会改变已运行桌面壳的启动参数。

## Hub 与前端接入

- Hub 监听 `127.0.0.1`，实现 `--parent-stdin`：读到 EOF 后正常关闭。退出桌面壳时先关管道，等约 1.8 秒再考虑强制结束自有子进程；复用的 Hub 不受影响。
- Hub 发布 `%LOCALAPPDATA%\HyperADE\loopback.token`，文件仅含 64 个 ASCII 十六进制字符，无 BOM、无换行。健康接口返回 HTTP 200、`{"ok":true,"service":"hyperade-hub","shell_protocol":1}` 和单个 `X-HyperADE-Proof`。Proof 用 **ASCII token 原文**作为 HMAC-SHA256 的密钥，消息为 `hyperade-health:` 加请求的 `X-HyperADE-Nonce`，结果用 64 个十六进制字符表示。
- 前端和资源由同一 Loopback 地址提供，使用相对 API 路径；不要自行读写或回显 token。WebView2 由宿主注入请求头，拒绝外部网络资源和导航；用户直接点击的 HTTPS 外链由默认浏览器打开。持久数据位于 `%LOCALAPPDATA%\HyperADE\WebView2`。
- 这是启动时的 Hub 身份校验，不是对每条 Chromium 连接做加密绑定。不要把同一端口交给其他服务；Hub 重启或 token 轮换后应重新启动桌面壳。

前端通过字符串调用窗口按钮；把标题拖动区域和按钮分开。拖动超过几像素才通知宿主，双击时不会提前进入原生拖动：

```js
const shell = (command) => window.chrome?.webview?.postMessage(command);
// 按钮分别发送 "minimize"、"maximize"（切换最大化）、"close"。
// 主题切换时发送 "theme:dark" 或 "theme:light"。
const title = document.querySelector("[data-shell-drag]");
let start;
title?.addEventListener("pointerdown", (e) => {
  start = e.button === 0 ? [e.clientX, e.clientY] : null;
});
title?.addEventListener("pointermove", (e) => {
  if (!(e.buttons & 1)) start = null;
  if (start && Math.hypot(e.clientX - start[0], e.clientY - start[1]) > 4) {
    start = null;
    shell("drag");
  }
});
title?.addEventListener("dblclick", () => shell("maximize"));
```

最小化进入托盘；点击图标或选择 **Show** 恢复。前端关闭、Alt+F4 或托盘 **Exit** 退出。

## 主机验收

1. 用集成后的 Hub 正常冷启动，确认页面加载、无白闪，验证缩放不同的显示器上可调整大小，最大化不遮挡任务栏，拖动、双击和主题切换正常。
2. 托盘中再启动一次 exe，确认恢复原窗口、没有第二个壳或后端；测试托盘 **Show / Exit**。验证退出和强制终止壳时，自启 Hub 都能因 stdin EOF 结束；另行启动并复用的 Hub 在壳退出后仍然运行。进程终止测试仅用隔离实例。
3. 分别使用正确、缺失、错误及重复的 proof，以及 63/65 字节或带换行的 token 校验启动；仅合法响应可进入页面。用隔离页面确认重定向、不同端口、外部资源均不收到 token，主动点击 HTTPS 外链只在系统浏览器打开，非字符串或非受信页面的桥接消息无效。
