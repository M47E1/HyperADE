# HyperADE Windows Desktop Shell

独立的 Windows x64 WPF + WebView2 桌面壳，不含 Electron。构建机需要 .NET 8 SDK。Full 发行包自带 Python 3.12 和 .NET 8 Desktop Runtime；Lite 使用本机的 Python 3.10+ 和 .NET 8 Desktop Runtime x64。两者都使用 Windows 的 WebView2 Evergreen Runtime。

## 构建与搬运

```powershell
$out = Join-Path $env:TEMP ('HyperADE-build-' + [guid]::NewGuid().ToString('N'))
dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release -o $out
```

上面的命令从仓库根目录运行，只验证编译，不覆盖现有桌面壳。需要可搬运的包时，从仓库根目录运行 `scripts/package-win.ps1`（Lite）或 `scripts/package-win.ps1 -Standalone`（Full）。双击包内的 `HyperADEShell.exe` 即可进入真实模式，不要单独搬动 exe：

```text
HyperADEShell.exe
LICENSE
THIRD_PARTY_NOTICES.md
…其他构建输出…
hub/
  hyperade_hub_gateway/
    hyperade-node.pyz
    hyperade-node.pyz.sha256
  hyperade_loopback_auth/
  …Hub 的其他 Python 依赖…
web-dist/
  index.html
  assets/
```

源码布局从 exe 向上查找仓库。便携布局使用相邻的 `hub/`（Lite 的适配器位于 `hub/adapters.zip`）和 `web-dist/`。桌面壳将导入目录直接加入 Python 的 `sys.path`。查找顺序为 `HYPERADE_PYTHON` 指定的绝对路径、包内的 `python/python.exe`、`PATH`，最后检查当前用户安装的 Python。托管 Hub 数据写入 `%LOCALAPPDATA%\HyperADE\hub-data`，不依赖启动目录，也不写入程序目录。

支持 `--port <1024-65535>`（默认 `18089`）、`--demo` 和 `--silent`。`--demo` 只传给新建的 Hub；`--silent` 在托盘可用时不弹出窗口，也不会激活已有窗口。

若本机 Hub 由外部服务启动，使用 `--external-hub` 只等待并验证该服务。桌面壳只读已有的 `loopback.token`，不访问 `hub-data`，超时可重试连接，不会改为启动托管 Hub。也可在 `shell-prefs.json` 中设置 `"ExternalHubOnly": true`（默认 `false`）和 `"ExternalHubWaitSeconds": 15`（默认 15 秒，限制为 3–60 秒）。显式 `--demo` 忽略此偏好，不能与 `--external-hub` 同用。

生成标准安装器时，先按上文构建对应的便携目录，再用 Inno Setup 6.3+ 运行 `iscc --define=Variant=Full scripts/installer.iss` 或 `iscc --define=Variant=Lite scripts/installer.iss`。产物在 `dist/installer`。同类型升级沿用原卸载记录；Full 与 Lite 不允许直接覆盖彼此，换类型请先卸载旧版。

安装器仅在当前用户没有现成启动项时创建默认入口。桌面壳中打开自启会记录当前端口；同机器上先前保留的其他安装或其他端口入口，不会被关闭当前端口的自启操作误删。

## Hub 与前端接入

- 自启 Hub 进入桌面壳专属的 Job Object 后才真正开始运行。正常退出时先关 stdin，让 Hub 有约 1.8 秒主动关闭；随后关闭 Job 句柄，系统回收剩余子孙进程。崩溃时也会关闭句柄，复用的外部 Hub 不受影响。
- Hub 发布 `%LOCALAPPDATA%\HyperADE\loopback.token`，文件仅含 64 个 ASCII 十六进制字符，无 BOM、无换行。健康接口返回 HTTP 200、`{"ok":true,"service":"hyperade-hub","shell_protocol":1}` 和单个 `X-HyperADE-Proof`。Proof 用 **ASCII token 原文**作为 HMAC-SHA256 的密钥，消息为 `hyperade-health:` 加请求的 `X-HyperADE-Nonce`，结果用 64 个十六进制字符表示。
- 桌面壳在同一条已验证的 HTTP 连接上领取并兑换一次性票据，把 `HttpOnly; SameSite=Strict` 会话 Cookie 写入 WebView2，不向页面脚本暴露 token。外部资源和导航仍被拒绝；用户直接点击的 HTTPS 外链由默认浏览器打开。持久数据位于 `%LOCALAPPDATA%\HyperADE\WebView2`。
- 连接中断时，桌面壳会重新读取本地凭据并重新验证。普通模式下，复用的外部 Hub 离线后可选择启动本机托管 Hub；仅外部模式只能重试连接。桌面壳不会重启外部服务。验证不绑定每条 Chromium 连接，不要把同一端口交给其他服务。
- 托管 Hub 意外退出后，桌面壳在滚动的 60 秒内最多自动重启 2 次，之后可手动重启。标准错误只保留预定义的诊断摘要，不记录原文；日志位于数据目录的 `hub-data/hub-shell.log`，每份上限 256 KiB，保留一份 `.1` 备份。

桌面壳的「设置 → 常规与系统」可切换桌面快捷方式、静默自启和关闭行为。默认关闭按钮与 Alt+F4 隐藏到托盘，首次隐藏会提示；可改为直接退出。托盘的「彻底退出」不受此偏好影响。

## 检查更新

- 顶栏「更新」仅对经过认证的本机回环会话开放。启动时自动检查默认关闭；启用后只匿名读取 GitHub Releases 的公开元数据。源码工作区只提供更新指引，不自动执行 Git 写操作。
- 一键更新仅用于桌面壳自己启动的 Hub。Hub 下载匹配版本及 Full/Lite 类型的资产，核对 `SHA256SUMS.txt` 后暂存在 `%LOCALAPPDATA%\HyperADE\updates`。桌面壳从已验证的 Hub 获取回执，不接受页面提供的路径和哈希；本地更新程序再次校验，然后等原桌面壳正常退出。
- 便携版换入整个程序目录，旧目录以 `.previous-*` 保留以便回退；安装版只接受匹配的安装器。更新程序不修改 `hub-data`。如果资产不齐、校验失败，或 GitHub 将下载重定向到下载白名单以外的域名，本次一键更新会停止。

## 主机验收

1. 用源码和便携布局分别冷启动，确认打开同一前端，验证不同显示缩放下的拖动、缩放、最大化和主题切换。
2. 托盘中再启动一次 exe，确认恢复原窗口、没有第二个壳或后端；测试托盘 **Show / Exit**。正常退出和强制终止壳后，自启 Hub 及其子孙进程均应退出；另行启动并复用的 Hub 应继续运行。进程终止测试仅用隔离实例。
3. 分别使用正确、缺失、错误及重复的 proof，以及 63/65 字节或带换行的 token 校验启动；仅合法响应可进入页面。用隔离页面确认重定向、不同端口、外部资源均不收到 token，主动点击 HTTPS 外链只在系统浏览器打开，非字符串或非受信页面的桥接消息无效。
