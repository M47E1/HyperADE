<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>一套控制台，统一调度本地 GPU 和 AI 代理。</strong><br/>桌面 GPU 工作站、便携端和手机端 PWA 都能操作：切换本地模型、调度代理、人工接管客服，并通过私有网络传输单个最高 100 GiB 的文件。
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/MIT-License-0f766e" alt="MIT License" /></a>
  <a href="#30-秒快速上手"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python 3.10+" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker-0f766e" alt="Zero Docker" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/Zero-Electron-0f766e" alt="Zero Electron" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/2.95%20MiB-Windows%20Portable-334155" alt="2.95 MiB Windows Portable" /></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="docs/architecture.md">架构与安全模型</a> · <a href="docs/adapter-guide.md">编写适配器</a> · <a href="THIRD_PARTY_NOTICES.md">第三方声明与立绘署名</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.png" />
    <img src="docs/hero-light.png" alt="HyperADE v0.3.5 斜切战情室桌面与移动端界面" width="100%" />
  </picture>
</p>

---

## 为什么做 HyperADE？

在**完整生产部署**中，HyperADE 把本地 AI 任务和多台设备上的代理放进同一套控制台。换设备也能继续工作，不必把模型搬到云端。

- **三端共用一个控制面：** 在桌面 GPU 工作站、便携端或手机端 PWA 上都能派发任务、查看进度。手机不仅能看状态，也能直接调度。
- **本地 GPU 模型槽位热切换：** 支持在本地大语言模型、商业客服 RAG 和本地音视频生成之间切换。互斥锁和切换队列把请求排好序，避免多个任务同时争用同一块 GPU。
- **实时代理拓扑与遥测：** 跨设备调度 Codex、Antigravity（`agy-acp`）、Claude Code 和 DSH。不到 10 MB 的静默后台哨兵支撑实时监控，包括硬件和音频遥测。
- **在线客服实时接管：** 同一会话可在 AI 与人工处理模式间切换。两种模式共享持久化防重发写锁；收不到送达回执就保留未确认状态，绝不自动重发。
- **跨设备简报与 100 GiB 局域网互传：** 简报跨设备同步并去重。Drop v2 单文件最高 **100 GiB**，默认按 8 MiB 分块；会话有效时从接收端确认的位置续传，HTML 与图片产物在沙箱中预览。
- **轻量原生运行时：** Windows 原生 WebView2 桌面壳搭配手机端 PWA，控制面运行无需 Electron、Docker 或任何必装 pip 包。生产部署热态路径的延迟指标为 **P95 < 0.3 ms**，不是端到端耗时，也不属于下方的 v0.2 实测表。
- **私有零信任组网：** 节点间通信只走 Tailscale 私有网络。Windows 设备身份使用 Windows CNG 提供的硬件支持 **RSA-3072** 密钥；节点间使用 **1-RTT Ed25519 + X25519** 握手和 **HMAC-SHA256** 请求验签。手机端通过 Cloudflare Access 的一次性验证码（OTP）登录，并校验 JWT。HyperADE 服务端口不对公网开放。

### 本仓库的 MIT 开源核心包含什么？（v0.3.5）

开源核心包含对称式 Hub 与节点运行时、Windows 原生 WebView2 桌面壳、斜切战情室 Web 界面（暗夜/浅粉/极客三套预设 + 本地分主题壁纸与节点图标）、**Extension API v1**（4 类 UI 扩展槽 + 有界节点遥测）、多引擎代理适配器、Tailscale 配对与组网认证（公开 `/node/v1/health` 与认证后 `/node/v1/status` 严格隔离）、**Drop v2** 与沙箱预览及 **Drop → 总指挥媒体交接**、**只读 Git Diff**、**7 渠道推送通知**（飞书/钉钉/企微/Telegram/Bark/ntfy/Webhook）、**移动端扫码接入**，以及可选的 Cloudflare Access JWT 校验。私有 GPU 切模调度器、客服接管流程、个人简报流、CNG 设备身份与私有手机网关部署**不随本仓库提供**，而是通过 `--ext-dir` 外部插件热插拔挂载。

开源界面支持跟进会话、查看工作区只读 Git Diff、处理审批，以及在适配器支持时引导或停止任务。可以创建项目、发送聊天附件；模型和思考力度选项取决于适配器。每个会话的写租约防止写入冲突。LIVE DEMO 使用模拟节点，不需要登录代理。

下方的架构图、v0.3.5 实测数据和快速上手步骤，均对应开源核心。

```mermaid
flowchart LR
    Browser["桌面浏览器 / 手机 PWA"] --> Hub["hub-gateway：界面、API、SSE"]
    Shell["Windows WebView2 桌面壳"] -->|"回环 Nonce/Proof + Job Object"| Hub
    Hub -->|"默认同进程内嵌 NodeApp"| Local["本机节点"]
    Hub -->|"Tailscale 上 1-RTT 握手 + HMAC-SHA256"| Remote["远端 node-agent"]
    Local --> Agents["Codex · Claude Code · 通用 ACP · Pi RPC · DSH"]
    Remote --> RemoteAgents["远端 CLI 适配器"]
```

## 极致轻量，v0.3.5 全项实测

| 维度 | HyperADE（v0.3.5 实测） | 重型方案参考 |
| --- | --- | --- |
| 后端运行环境 | Python 3.10+，**0 个必装 pip 包**（`python -S` 纯标准库 18 套测试全过） | [Docker 部署](https://docs.docker.com/learn/content/what-is-a-container/)需容器运行时与数百 MB 镜像 |
| Web UI 首屏体积（gzip） | 入口 JS + CSS **40.24 KiB** · 桌面板状 **55.62 KiB** · 手机拓扑 **56.99 KiB** · 桌面云状 **57.71 KiB**（全线 `< 60 KiB`） | Preact + Vite；页面、弹窗与扩展按需懒加载 |
| Windows 桌面便携包 | 完整绿色包（桌面壳 + 全部 18 个后端模块 + 前端 + 授权声明）共 **2.95 MiB**；`HyperADEShell.exe` 仅 **148.5 KiB** | [Electron](https://www.electronjs.org/docs/latest/) 常见 **~150+ MiB**（仅作量级参考，非同一应用对照） |
| 组网控制面握手 | 纯标准库 RFC 8032 Ed25519 + RFC 7748 X25519 **1-RTT** 前向保密握手 **13.56 ms**（v0.2 基线，会话默认 **30 分钟**） | 零依赖纯标准库实现；如环境已装 `cryptography` 会自动加速 Ed25519 |
| 组网数据面验签 | C 加速标准库 [HMAC-SHA256](https://docs.python.org/3.10/library/hmac.html#hmac.digest) **15.5 µs/次**（v0.2 基线，**64,424 次/秒**，比逐次 Ed25519 快 **328 倍**） | 与逐次 Ed25519 验签微基准对照 |
| Drop v2 大文件互传 | 本地 64 MiB 流式实测 **2,409 MiB/s**（v0.2 基线）；单文件上限 **100 GiB**，默认 **8 MiB** 分块，**64 KiB** 恒定缓冲 | Hub 对标准 8 MiB 块走内存快路径不落临时盘；双端原子落盘永不覆盖 |

*以上 Python 指标均在 **Python 3.10.11 零 pip 依赖环境（`python -S`）**下实测。Windows 便携包体积不含系统级 .NET 8 Desktop Runtime、WebView2 Evergreen Runtime 与 Python。桌面壳启动时先完成回环 Nonce/Proof 校验并换取一次性浏览器票据，并将自启 Hub 纳入 Windows Job Object 管理，退出或异常崩溃时由系统干净回收整棵子进程树。*

## 30 秒快速上手

在仓库根目录运行 `python3 scripts/hyperade.py hub|node|demo`，只需 Python 3.10+。Linux、macOS 和 Windows 都不用手动设置 `PYTHONPATH` 或安装 pip 包；如果 Windows 上的命令是 `python`，用下面的写法即可。

### 方式一：LIVE DEMO（不用代理 CLI、账号或第二台机器）

演示需要已构建的前端；如果没有构建产物，先按方式二的命令构建。运行演示本身不需要 Node.js。

```powershell
python -B scripts/hyperade.py demo --data-dir ./data-demo --web-dist packages/web-ui/dist
```

### 方式二：真实单节点模式（单 Hub 进程内嵌本机节点，无需配对）

先构建一次前端（Node.js 仅用于构建），确保要用的 CLI（`codex`、`claude` 或 `agy`）已登录并在 `PATH` 上，再启动 Hub（不要与演示模式共用默认令牌同时启动）：

```powershell
Push-Location packages/web-ui
npm install
npm run build
Pop-Location
python -B scripts/hyperade.py hub --data-dir ./data-local --web-dist packages/web-ui/dist
```

### 在浏览器中安全打开（一次性票据免泄令牌）

Hub 在默认回环地址就绪后，另开一个终端，在仓库根目录执行以下命令。工具会先验证 Hub 的 Nonce/Proof，再换取 30 秒有效的一次性浏览器票据：

```powershell
$ticket = python -B -c 'from scripts.hyperade import add_package_paths; add_package_paths(); from hyperade_loopback_auth import browser_ticket; print(browser_ticket())'
if ($LASTEXITCODE -eq 0) { Start-Process "http://127.0.0.1:18089/?ticket=$ticket" }
```

> 想要无边框原生 Windows 桌面客户端？运行 `scripts/package-win.ps1`（商用零立绘 MIT 版加 `-Commercial`）即可生成仅 **2.95 MiB** 的 `dist/HyperADE-win-x64/` 绿色便携目录，详见 [`packages/desktop-shell-win/README.md`](packages/desktop-shell-win/README.md)。

## Tailscale 自动发现 + 6 位码一键配对

1. 让两台电脑登录同一个 Tailscale tailnet，仅允许**受信任的操作者与设备**访问节点的 TCP `18090` 端口。[发现模块](packages/hub-gateway/hyperade_hub_gateway/tailscale.py)直接读取 `tailscale status --json`，不扫端口。
2. 在远端电脑绑定 Tailscale IPv4 启动节点，并打印 6 位配对码：

   ```powershell
   python -B scripts/hyperade.py node --host (tailscale ip -4) --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. 在 Hub 的**多机拓扑图**中轴点击**Tailscale 发现与配对**，选中发现的设备，点击**输入配对码**，在 **60 秒**内输入 6 位码（含前导 `0`；单次有效、错 5 次作废、默认连接 `18090` 端口）。
4. 通过可信渠道核对双方 Ed25519 公钥。Hub（`identity/`）与 Node Agent（`node.key`，受 Windows DACL 或 POSIX `0600` 保护）都会默认持久化身份密钥，重启无需重新配对。
5. 用**解除配对（Revoke & Unpair）**移除节点。成功后一定会删除本地配对；对端不可达时，不能确认远端也已撤销。

## 5 个可单独搬走的零依赖基础包

底层安全、组网、大文件传输与桌面壳模块完全解耦，可直接复制到其他 Python 3.10+ 或 .NET 8 项目复用：

| 基础包 | 拿走即可直接用 |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | 私有回环令牌（Windows DACL / POSIX `0600`）、Nonce/Proof 防端口劫持、一次性浏览器票据 |
| [`mesh-auth`](packages/mesh-auth/README.md) | 纯标准库 RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT 会话协商与分方向 HMAC-SHA256 验签 |
| [`drop-v2`](packages/drop-v2/README.md) | 100 GiB 分块传输引擎、原子落盘永不覆盖、Windows NTFS 目录联接与 8.3 短路径防御 |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | 限时能力链接、严格 HTML/图片沙箱 CSP 策略、敏感文件黑名单 |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | Windows x64 WPF + WebView2 轻量原生壳，带 Job Object 进程树回收与系统托盘 |

## v0.2 适配器与验证范围

| 适配器 | 验证层级 |
| --- | --- |
| Codex、Claude Code、Antigravity（`agy-acp`） | 已做真实 CLI 联调 |
| 通用 ACP 引擎预设：OpenCode、Gemini CLI | 已做协议和契约验证，待真实 CLI 联调 |
| 原生 Pi RPC（`pi-rpc`）、通用 DeepSeek Harness（`dsh`） | 已做协议和契约验证，待真实 CLI 联调 |
| 通用 ACP 引擎预设：Kimi Code、Qwen Code | 实验性，待真实 CLI 联调 |
| 自定义 ACP（`HYPERADE_ACP_CUSTOM`） | 自备兼容 ACP 的 CLI，使用前验证所需能力 |

[适配器指南](docs/adapter-guide.md)介绍预设和自定义配置。HyperADE 面向**个人或受信任的单一操作者**，不面向公网直开或多租户托管。各代理沿用自身权限策略；能读取桌面端历史，不等于能接管桌面端正在运行的那一轮。演示模式只是模拟，不代表适配器联调结果。

## 开源许可与可选立绘说明

- **项目源码：** [MIT 许可证](LICENSE)。
- **可选角色立绘包（`packages/web-ui/public/theme/sprites/`）：** 标准非商业构建默认展示（可在外观页随时关闭），且**不适用 MIT 许可证**。立绘衍生自 [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)），原角色设计归 **ZipZipPipe（胖次狐）** 与 **上善无形** 所有——**仅限非商业使用并须保留署名**。如需按 MIT 进行商业分发，请使用 `npm run build:commercial` 或 `scripts/package-win.ps1 -Commercial` 自动剔除全部立绘并关闭内置立绘加载。完整逐角色出处与条款见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md)。
