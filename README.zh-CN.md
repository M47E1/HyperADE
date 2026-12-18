<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>本地优先的 AI 编程 Agent 多机战情室与统一指挥台。</strong><br/>
  零遥测、零 Docker、零 Electron，跨 Windows / macOS / Linux 与手机 PWA 编排本地既有的 Claude Code、Codex、Gemini CLI 及自定义 ACP 代理。
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT_%2B_100%25_MIT_Commercial-0f766e" alt="MIT 许可" /></a>
  <a href="#零遥测与本地优先-zdr"><img src="https://img.shields.io/badge/Zero_Telemetry-Local--First_ZDR-0f766e" alt="零遥测 / 本地优先 ZDR" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B_stdlib_(0_deps)-3776ab" alt="Python 3.10+ 纯标准库" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker_%26_Electron-0f766e" alt="零 Docker 零 Electron" /></a>
  <a href="docs/packaging.md"><img src="https://img.shields.io/badge/Platform-Windows_%7C_macOS_%7C_Linux-334155" alt="全平台支持" /></a>
  <a href="https://github.com/M47E1/HyperADE/releases/latest"><img src="https://img.shields.io/badge/Release-v0.5.0-2563eb" alt="v0.5.0" /></a>
</p>

<p align="center">
  <em>MIT 开源代码；默认个人版附带可选 CC BY-NC-SA 4.0 角色立绘并支持顶栏一键关闭；<code>-commercial</code> 商业版为 100% 纯 MIT。</em>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="#30-秒快速上手">快速上手</a> · <a href="docs/packaging.md">安装与打包指南</a> · <a href="docs/mobile-guide.zh-CN.md">手机接入指南</a> · <a href="docs/architecture.md">架构与安全模型</a> · <a href="docs/adapter-guide.md">编写适配器</a> · <a href="THIRD_PARTY_NOTICES.md">第三方声明与立绘署名</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.zh-CN.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-light.zh-CN.png" />
    <img src="docs/hero-light.zh-CN.png" alt="HyperADE v0.5.0 桌面端与手机 PWA 拓扑战情室" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Topology 战情室</strong> — 自动发现 Tailscale 私网节点，统一监控 Windows / Linux / macOS 上的既有编程 CLI，支持 Drop v2 百 GiB 级大文件流式互传与手机 PWA 协同；顶栏一键切换 EN/ZH 双语与极简去立绘模式。</sub>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-commander-dark.zh-CN.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-commander-light.zh-CN.png" />
    <img src="docs/hero-commander-light.zh-CN.png" alt="HyperADE v0.5.0 Commander 指挥台：多机对话、只读 Git Diff 与高危命令审批" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Commander 指挥台</strong> — 跨机跟进实时会话并持有写租约，审阅只读 Git Diff，并对高危命令实施强制人工审批拦截（禁止超时自动放行）。</sub>
</p>

---

## 为什么做 HyperADE？

- **零产品遥测，不依赖 HyperADE 云端：** 本机运行、通过你的 Tailscale 私网配对设备，无统计埋点、无云端中转与留存。
- **桌面与手机共用一套指挥台：** 跟进多机会话、审阅只读 Git Diff、拦截审批高危命令，并编排 Codex、Claude Code、Antigravity（`agy-acp`）等既有 CLI。
- **私有组网与 100 GiB Drop v2：** Tailscale 上 1-RTT Ed25519 + X25519 互认；分块流式互传支持断点续传、原子不覆盖落盘、HTML/图片沙箱预览及 Drop → Commander 媒体交接。
- **极致轻量原生体积：** Python 3.10+ 纯标准库（`python -S`，0 必装 pip 包）、`< 60 KiB` gzip Web UI 与 `148.5 KiB` Windows WPF/WebView2 壳，告别 Electron 与 Docker。

### 主流方案客观对照

| 维度 | HyperADE（`v0.5.0`） | Orca（`stablyai/orca`） | T3 Code（`pingdotgg/t3code`） | OpenHands（`All-Hands-AI/OpenHands`） |
| :--- | :--- | :--- | :--- | :--- |
| **运行时与资源占用** | 纯 Python 3.10+ 标准库（`0` pip 依赖）+ `< 60 KiB` gzip Web UI + `148.5 KiB` Win WPF/WebView2 壳；零 Electron、零 Docker | Electron 桌面应用（含内置终端 PTY 与浏览器预览） | Electron 桌面应用 + 本地服务与 Web 前端 | Docker 沙箱微服务运行时 + Web GUI（Agent Canvas）及 K8s/云端部署 |
| **多机协同与移动端** | 对称式 Hub + Node Agent，Tailscale 自动发现 + 6 位码双向配对（Ed25519/X25519 + HMAC-SHA256）+ 手机 PWA（Tailscale / Cloudflare Access） | SSH worktrees 接远端主机 + 原生 iOS/Android 伴侣 App | T3 Connect（Cloudflare 隧道）、LAN、Tailscale HTTPS、SSH + Web/移动客户端 | Web 优先的多机控制面（Docker/K8s/VPC；无独立原生手机伴侣 App） |
| **Agent 接入方式** | 无侵入复用本地既有 CLI（Codex、Claude Code、`agy-acp`、通用 ACP 预设、Pi RPC、DSH、自定义 ACP），严禁读写 CLI 凭据库 | 包装本地既有 CLI（Claude Code / Codex / Gemini 等）并在隔离 Git worktree 并行运行 | 包装本地既有 CLI，支持会话中途切换代理 | 内置 CodeActAgent + LiteLLM 运行时，亦支持通过 ACP 接入外部 CLI |
| **遥测与隐私边界** | 严格零遥测、本地优先 ZDR；无统计 SDK 或云端中继 | 收集匿名使用遥测数据 | 默认开启产品遥测（PostHog/Axiom 链路，需通过环境变量 `DO_NOT_TRACK=1` 关闭） | 支持自托管与企业 VPC，提供 OpenTelemetry 导出 |
| **跨设备大文件传输** | 内置 **Drop v2** 私网分块流式传输（最高 `100 GiB`、断点续传、原子落盘、沙箱预览、Commander 交接） | 依托本地目录与 SSH worktree，无独立大文件流式传输引擎 | 文件停留在宿主机，无独立大文件流式传输协议 | 文件在 Docker 沙箱容器或挂载目录内读写 |
| **分发与开源许可** | 一键安装脚本（`install.sh` / `install.ps1`）与全平台预构建包；MIT 源码 + 100% 纯 MIT `-commercial` 版（可选 CC BY-NC-SA 4.0 立绘一键关闭） | MIT 开源 + 商业企业版 | MIT 开源 | MIT 核心 + 商业云/企业版 |

## 零遥测与本地优先 ZDR

- **不做产品分析，不集成遥测 SDK。** Hub、Node Agent 和 WebView2 桌面壳不主动回传数据，也不在后台跟踪使用情况。Python 3.10+ 后端可用纯标准库运行（`python -S`，0 个必装 pip 包）；通过审计的 Web UI 首屏构建产物 gzip 后均 **小于 60 KiB**。
- **通过受支持的 CLI 接口操作，不碰宿主凭据和私有存储。** HyperADE 调用本地 CLI（`codex`、`claude`、ACP、Pi RPC、`dsh`），严格禁止读写 `~/.claude.json`、`~/.codex/auth.json` 和 `state_*.sqlite*`。[产物沙箱](docs/architecture.md#artifact-sandbox-grant-a-file-never-a-directory) 也会拦截敏感路径，包括 `state_5.sqlite*`、`.env` 与 `.env.*`、`.key`/`.pem`/`.pfx` 文件、`.ssh` 和 `nodes.json`。
- **仅有三项只读例外。** [`scripts/audit_compliance.py`](scripts/audit_compliance.py) 的 `ZI_LEGACY_READONLY_HOME` 白名单允许用 `.claude/local` 发现 CLI（可用 `cli_path` 跳过）、用 `.claude/projects` 读取会话投影（可用 `projects_dir=` 改路径）、用 `.codex/.codex-global-state.json` 读取工作区信息（可用 `CODEX_HOME` 或 `codex_home=` 指定其他目录）。这些例外不允许写入，也不允许访问上面列出的禁用文件。
- **不经 HyperADE 云中转，不在云端留存。** Hub 默认绑定 `127.0.0.1:18089`。已配对设备经你的 Tailscale 私网通信，使用 1-RTT Ed25519 + X25519 握手和分方向 HMAC-SHA256 验签。Drop v2 在设备间流式传输，不经云存储。配对密钥、配置和收件留在你自己的设备上（默认归 `--data-dir` 管理）。Hub 将任务、快捷剪贴和有界 SSE 回放保存在[本机 state.db](packages/state-store/README.md)。
- **CLI 和模型服务由你选择。** HyperADE 不收集、不留存、不上传产品遥测。模型请求由本地 CLI 直接发往你选的模型服务商，受你自己的账号和服务商的 ZDR 策略约束。主动配置的外部集成不在此承诺范围内。

## 本仓库的 MIT 开源核心包含什么？（v0.5.0）

开源核心包含 **19 个零依赖 Python 包**（`dependencies = []`），另有 `web-ui` 和 `desktop-shell-win`。仓库提供对称式 Hub 与节点运行时、Windows 原生 WebView2 桌面壳、斜切战情室 Web 界面（暗夜/浅色/极客三套预设、**顶栏 EN/ZH 双语一键切换**、**顶栏极简去立绘一键开关** + 本地分主题壁纸与节点图标）、**Extension API v1**（由 `ExtensionHost` 挂载的 6 类 UI 扩展槽及有界节点遥测）、多引擎代理适配器、Tailscale 配对与组网认证（公开 `/node/v1/health` 与认证后 `/node/v1/status` 严格隔离）、**Drop v2** 流式收件与沙箱预览及 **Drop → 总指挥媒体交接**、**只读 Git Diff**、**高危命令人工审批拦截**、**7 渠道推送通知**（飞书/钉钉/企微/Telegram/Bark/ntfy/Webhook）、**移动端扫码接入**，以及可选 Cloudflare Access JWT 校验。私有 GPU 切模调度器、客服接管流程、个人简报流、CNG 设备身份与私有手机网关部署通过 `--ext-dir` 外部插件热插拔挂载。

开源界面支持跟进多机会话、查看工作区只读 Git Diff、处理高危审批，以及在适配器支持时引导或停止任务；支持创建项目、发送聊天附件与每会话写租约防冲突。

```mermaid
flowchart LR
    Browser["桌面浏览器 / 手机 PWA"] --> Hub["hub-gateway：界面、API、SSE"]
    Shell["Windows WebView2 桌面壳"] -->|"回环 Nonce/Proof + Job Object"| Hub
    Hub -->|"默认同进程内嵌 NodeApp"| Local["本机节点"]
    Hub -->|"Tailscale 上 1-RTT 握手 + HMAC-SHA256"| Remote["远端 node-agent"]
    Local --> Agents["Codex · Claude Code · 通用 ACP · Pi RPC · DSH"]
    Remote --> RemoteAgents["远端 CLI 适配器"]
```

## 30 秒快速上手

官方预构建产物内置 `web-dist/`——**无需安装 Node.js，也无需 `pip install`**。商业使用或偏好无立绘环境请追加 `--commercial`（macOS/Linux）或 `-Commercial`（Windows）获取 **100% 纯 MIT** 版本。一键安装脚本会在解包前自动按 `SHA256SUMS.txt` 校验下载的文件；手动下载时，请计算文件的 SHA-256 并对照清单中的同名条目（见[校验说明](docs/packaging.md#check-the-download-before-extracting-or-running-it)）。

### 方式一：macOS / Linux 一键便携安装（免 Node.js）

只需本机有 Python 3.10+ 与 POSIX Shell。自动安装至 `~/.local/share/hyperade/current` 并创建 `~/.local/bin/hyperade`，不修改你的 Shell 启动文件或 `PATH`：

```sh
# 标准个人版（含可选角色立绘，顶栏一键可关）
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" --

# 100% 纯 MIT 商用版（彻底剥离立绘并禁用内置立绘加载）
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" -- --commercial

# 启动（如 ~/.local/bin 已在 PATH 中，直接运行 hyperade up --open）
~/.local/bin/hyperade up --open
```

*支持参数：`--standard`、`--commercial`、`--version <tag>`。*

### 方式二：Windows 一键安装或手动下载

在 PowerShell 中一键安装到 `%LOCALAPPDATA%\HyperADE\app`（首次安装默认用标准 Lite 版；用 `-Edition full` 选择内置 Python 与 .NET 8 的包）。Windows 两个版本均使用 WebView2 Evergreen。

```powershell
# 标准 Lite 便携版（复用系统 Python 3.10+ 与 .NET 8 Desktop Runtime x64）
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content))

# 免环境 Full 完整版 + 100% 纯 MIT 商用版（无需 Python / .NET / Node.js）
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content)) -Edition full -Commercial
```

*支持参数：`-Edition full|lite`、`-Commercial`、`-Commercial:$false`、`-Version <tag>`、`-InstallDir <目录>`、`-SkipShortcut`。*

也可从 [GitHub Releases](https://github.com/M47E1/HyperADE/releases/latest) 手动下载，官方共提供 8 份安装产物：

- **Windows Full / Lite Setup EXE（2 份）：** 仅提供标准版。直接运行安装程序，没有 `-commercial` Setup EXE。
- **Windows Full / Lite 便携 ZIP（4 份）：** Full 和 Lite 均提供标准版及 `-commercial` 版（100% 纯 MIT）。解压后运行 `HyperADEShell.exe`。
- **macOS / Linux 便携 `.tar.gz`（2 份）：** 提供标准版和 `-commercial` 版（100% 纯 MIT）。见方式一和[打包指南](docs/packaging.md)。

- **自动探测本地 CLI：** 启动后自动扫描 `PATH` 及常见目录并做真实协议握手；安装或登录新 CLI 后无需重启即可重新检测。
- **两台电脑零命令行配对：** 接入同一 Tailscale 私网，在**多机拓扑图**用 6 位单次配对码即可双向互通。
- **手机扫码接入：** 在**本机接入与系统配置**（`#theme`）点**手机扫码接入**（推荐 Cloudflare Tunnel + Access，手机 5G/Wi-Fi 免切 VPN 直连；也支持 Tailscale 纯内网）。

### 方式三：从源码启动（Windows、macOS、Linux）

准备 Python 3.10+ 和 Node.js，只需构建一次前端：

```sh
cd packages/web-ui
npm install
npm run build   # 如需 100% 纯 MIT 无立绘构建，改用 npm run build:commercial
cd ../..
python3 scripts/hyperade.py up --open
```

也可用 `python3 scripts/hyperade.py --build-ui up --open` 一次完成构建和启动（Windows 如只有 `python` 请替换；`python3 scripts/hyperade.py doctor` 可一键自检）。Hub 数据默认写入 Windows 的 `%LOCALAPPDATA%\HyperADE\hub-data`，或其他系统的 `$XDG_STATE_HOME/hyperade/hub-data`（未设置时用 `~/.local/state/hyperade/hub-data`）。

### 方式四：可选，让 AI Agent 帮你配置

<details>
<summary>复制提示词给 Codex、Claude Code 或 Antigravity</summary>

```text
我在 HyperADE 源码仓库里。请运行 python3 scripts/hyperade.py doctor
（Windows 如只有 python 就用它），告诉我环境哪些已就绪、还缺什么。
如果前端没构建，请先问我是否同意安装构建依赖；同意后执行
python3 scripts/hyperade.py --build-ui up --open，必要时使用脚本绝对路径。

如果我要配对第二台电脑，请按 README 的 Tailscale 步骤来。
先和我确认目标设备和网络范围，由我核对对端公钥并输入一次性配对码。
如果我要做插件，请把 examples/sample-extension/hello-warroom 复制到新目录，
更新清单，告诉我如何用 --ext-dir 测试。
不要把服务端口暴露到公网，也不要读取我的 CLI 凭据。最后说明实测结果和待办。
```

</details>

## Tailscale 自动发现 + 一个码双向配对

1. 让两台电脑登录同一个 Tailscale tailnet，仅允许**受信任的操作者与设备**访问节点的 TCP `18090` 端口。[发现模块](packages/hub-gateway/hyperade_hub_gateway/tailscale.py)直接读取 `tailscale status --json`，不扫端口。
2. 在远端电脑打开配对面板，选择**被连接 · 生成配对码**，开启节点共享。无图形界面时，先运行 `tailscale ip -4`，用实际地址替换示例中的 `100.64.0.2`：

   ```sh
   python -B scripts/hyperade.py node --host 100.64.0.2 --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. 在 Hub 的**多机拓扑图**中轴点击**Tailscale 发现与配对**，选中发现的设备，点击**输入配对码**，在 **60 秒**内输入 6 位码（含前导 `0`；单次有效、错 5 次作废、默认连接 `18090` 端口）。保留默认勾选的**双向互控**，兼容的两端只用一个码就能互通；没有运行 Hub 的无头节点可改用单向配对。
4. 通过可信渠道核对双方 Ed25519 公钥。Hub（`identity/`）与 Node Agent（`node.key`，受 Windows DACL 或 POSIX `0600` 保护）都会默认持久化身份密钥，重启无需重新配对。
5. 用**解除配对（Revoke & Unpair）**移除节点。成功后一定会删除本地配对；对端不可达时，不能确认远端也已撤销。

桌面端的 **Agent 管理**支持查看已配对节点的真实握手状态、重扫 CLI、设置路径和配置自定义 ACP。这些管理动作走已配对的私网，不通过手机入口开放。手机接入步骤见[手机接入指南](docs/mobile-guide.zh-CN.md)。

## 5 个可单独搬走的零依赖基础包

底层安全、组网、大文件传输与桌面壳模块完全解耦，可直接复制到其他 Python 3.10+ 或 .NET 8 项目复用：

| 基础包 | 拿走即可直接用 |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | 私有回环令牌（Windows DACL / POSIX `0600`）、Nonce/Proof 防端口劫持、一次性浏览器票据 |
| [`mesh-auth`](packages/mesh-auth/README.md) | 纯标准库 RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT 会话协商与分方向 HMAC-SHA256 验签 |
| [`drop-v2`](packages/drop-v2/README.md) | 100 GiB 分块传输引擎、原子落盘永不覆盖、Windows NTFS 目录联接与 8.3 短路径防御 |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | 限时能力链接、严格 HTML/图片沙箱 CSP 策略、敏感文件黑名单 |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | Windows x64 WPF + WebView2 轻量原生壳，带 Job Object 进程树回收与系统托盘 |

全部 8 份安装产物、SHA-256 校验命令（`SHA256SUMS.txt`）及离线镜像配置见 [docs/packaging.md](docs/packaging.md)。

## 内置适配器与验证范围

| 验证层级 | 适配器 |
| --- | --- |
| 已做真实 CLI 联调 | Codex（`codex`）、Claude Code（`claude-code`）、Antigravity（`agy-acp`） |
| 已做协议和契约验证（2026-12-19 本机未安装） | OpenCode（`opencode`）、Gemini CLI（`gemini-cli`）、Pi RPC（`pi-rpc`）、DeepSeek Harness（`dsh`） |
| 实验性 ACP 预设 | Kimi Code（`kimi-code`）、Qwen Code（`qwen-code`）、Goose（`goose`）、Augment Code（`auggie`）、Cline（`cline`）、GitHub Copilot（`copilot`） |

实验性预设尚未做真实 CLI 联调。自定义 ACP（`HYPERADE_ACP_CUSTOM`）需自备兼容的 CLI，使用前请验证所需能力。

[适配器指南](docs/adapter-guide.md)介绍预设和自定义配置。HyperADE 面向**个人或受信任的单一操作者**，不面向公网直开或多租户托管。各代理沿用自身权限策略；能读取桌面端历史，不等于能接管桌面端正在运行的那一轮。演示模式只是模拟，不代表适配器联调结果。

## 验证与实测数据

| 维度 | 结果 | 基线 |
| --- | --- | --- |
| 后端验证 | **19 套纯标准库测试**（`python -S`）；Python 3.10+ 运行时 **0 个必装 pip 包** | 历史数据（`01f76bc`） |
| Web UI 单测 | **77/77 通过** | 历史数据（`01f76bc`） |
| Web UI 体积（gzip） | 入口 JS + CSS **41.55 KiB** · 默认路由 **52.79 KiB** · 手机拓扑 **58.79 KiB** · 桌面云状 **58.46 KiB**（均 `< 60 KiB`） | 历史数据（`01f76bc`） |
| Windows 桌面便携包 | **2.95 MiB**（不含系统运行时）；`HyperADEShell.exe` **148.5 KiB** | 历史数据（`184a09c`） |
| 组网控制面握手 | Ed25519 + X25519 **1-RTT** 前向保密握手 **13.56 ms** | 历史数据（`184a09c`） |
| 组网数据面验签 | 标准库 HMAC-SHA256 **15.5 µs/次**，是微基准，不是端到端耗时 | 历史数据（`184a09c`） |
| Drop v2 大文件互传 | 本地 64 MiB 流式测试 **2,409 MiB/s** | 历史数据（`184a09c`） |

## 开源许可与可选立绘说明

- **项目源码：** [MIT 许可证](LICENSE)。
- **可选角色立绘包（`packages/web-ui/public/theme/sprites/`）：** 标准非商业构建默认展示（可在顶栏或外观页一键关闭），且**不适用 MIT 许可证**。立绘衍生自 [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)），原角色设计归 **ZipZipPipe（胖次狐）** 与 **上善无形** 所有——**仅限非商业使用并须保留署名**。如需按 MIT 进行商业分发，请使用 `npm run build:commercial` 或 `scripts/package-win.ps1 -Commercial` 自动剔除全部立绘并关闭内置立绘加载。完整逐角色出处与条款见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md)。
