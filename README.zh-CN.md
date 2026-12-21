<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>本地优先的 AI 编程 Agent 多机战情室与统一指挥台。</strong><br/>
  零遥测、零 Docker、零 Electron，跨 Windows / macOS / Linux 与手机 PWA 编排本地既有的 Claude Code、Codex、Gemini CLI 及自定义 ACP 代理。
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/Source-MIT-0f766e" alt="项目源码 MIT" /></a>
  <a href="#零遥测与本地优先-zdr"><img src="https://img.shields.io/badge/Zero_Telemetry-Local--First_ZDR-0f766e" alt="零遥测 / 本地优先 ZDR" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B_stdlib_(0_deps)-3776ab" alt="Python 3.10+ 纯标准库" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker_%26_Electron-0f766e" alt="零 Docker 零 Electron" /></a>
  <a href="docs/packaging.md"><img src="https://img.shields.io/badge/Platform-Windows_%7C_macOS_%7C_Linux-334155" alt="全平台支持" /></a>
  <a href="CHANGELOG.md#140--2026-12-22"><img src="https://img.shields.io/badge/Release-v1.4.0-2563eb" alt="v1.4.0（2026-12-22）" /></a>
</p>

<p align="center">
  <em>项目源码 MIT，<code>-commercial</code> 构建排除非商用立绘并保留第三方声明。</em>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="#30-秒快速上手">快速上手</a> · <a href="docs/packaging.md">安装与打包指南</a> · <a href="docs/mobile-guide.zh-CN.md">手机接入指南</a> · <a href="docs/architecture.md">架构与安全模型</a> · <a href="docs/adapter-guide.md">编写适配器</a> · <a href="THIRD_PARTY_NOTICES.md">第三方声明与立绘署名</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.zh-CN.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-light.zh-CN.png" />
    <img src="docs/hero-light.zh-CN.png" alt="HyperADE 桌面端与手机 PWA 拓扑战情室" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Topology 战情室</strong> — 自动发现 Tailscale 私网节点，统一监控 Windows / Linux / macOS 上的既有编程 CLI，支持 Drop v2 百 GiB 级大文件流式互传与手机 PWA 协同；顶栏一键切换 EN/ZH 双语与极简去立绘模式。</sub>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-commander-dark.zh-CN.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-commander-light.zh-CN.png" />
    <img src="docs/hero-commander-light.zh-CN.png" alt="HyperADE Commander 指挥台：多机对话、Git Diff 与命令审批" width="100%" />
  </picture>
</p>
<p align="center">
  <sub><strong>Commander 指挥台</strong> — 在本机桌面查看 Codex 对话、Git 变更、沙盒产物预览与「叫别的 Agent 看看」。</sub>
</p>

---

## 为什么做 HyperADE？

- **零产品遥测，不依赖 HyperADE 云端：** 本机运行、通过你的 Tailscale 私网配对设备，无统计埋点、无云端中转与留存。
- **桌面与手机共用一套指挥台：** 跟进多机会话、审阅改动、处理 CLI 提供的审批。高危请求绝不因超时放行。Git 写操作仅向本机桌面的所有者开放。
- **私有组网与 100 GiB Drop v2：** Tailscale 上 1-RTT Ed25519 + X25519 互认；分块流式互传支持断点续传、原子不覆盖落盘、HTML/图片沙箱预览及 Drop → Commander 媒体交接。
- **轻量运行时：** Python 3.10+ 核心（`dependencies = []`）与 Windows WPF/WebView2 桌面壳。Windows Lite ZIP 必须 `< 3.00 MiB`，不含系统运行时。Lite 默认使用 `-I -S -B` 启动，无需第三方 Python 包。
- **[可选加密功能](docs/architecture.md#aead-v2-message-body-encryption)：** 需要 Web Push 或 LAN AEAD v2 时，运行 `hyperade crypto enable` 将 `cryptography>=42,<45` 安装到私有虚拟环境，用 `hyperade crypto status` 查看状态。v1.4.0 的 `HyperADEShell.exe`、`install.sh` 和 Homebrew 启动器以及 `hyperade up`、`hyperade hub` 均会在验证该环境后使用 `-I -B` 启动 Hub。v1.0.0 用户请参阅[源码安装说明](docs/packaging.md#optional-crypto)。

### 主流方案客观对照

| 维度 | HyperADE | Orca（`stablyai/orca`） | T3 Code（`pingdotgg/t3code`） | OpenHands（`All-Hands-AI/OpenHands`） |
| :--- | :--- | :--- | :--- | :--- |
| **运行时与资源占用** | Python 3.10+ 标准库、Web UI 与可选 WPF/WebView2 桌面壳；零 Electron、零 Docker | Electron 桌面应用（含内置终端 PTY 与浏览器预览） | Electron 桌面应用 + 本地服务与 Web 前端 | Docker 沙箱微服务运行时 + Web GUI（Agent Canvas）及 K8s/云端部署 |
| **多机协同与移动端** | 对称式 Hub + Node Agent，Tailscale 自动发现 + 6 位码双向配对（Ed25519/X25519 + HMAC-SHA256）+ 手机 PWA（Tailscale / Cloudflare Access） | SSH worktrees 接远端主机 + 原生 iOS/Android 伴侣 App | T3 Connect（Cloudflare 隧道）、LAN、Tailscale HTTPS、SSH + Web/移动客户端 | Web 优先的多机控制面（Docker/K8s/VPC；无独立原生手机伴侣 App） |
| **Agent 接入方式** | 无侵入复用本地既有 CLI（Codex、Claude Code、`agy-acp`、通用 ACP 预设、Pi RPC、DSH、自定义 ACP），严禁读写 CLI 凭据库 | 包装本地既有 CLI（Claude Code / Codex / Gemini 等）并在隔离 Git worktree 并行运行 | 包装本地既有 CLI，支持会话中途切换代理 | 内置 CodeActAgent + LiteLLM 运行时，亦支持通过 ACP 接入外部 CLI |
| **遥测与隐私边界** | 严格零遥测、本地优先 ZDR；无统计 SDK 或云端中继 | 收集匿名使用遥测数据 | 默认开启产品遥测（PostHog/Axiom 链路，需通过环境变量 `DO_NOT_TRACK=1` 关闭） | 支持自托管与企业 VPC，提供 OpenTelemetry 导出 |
| **跨设备大文件传输** | 内置 **Drop v2** 私网分块流式传输（最高 `100 GiB`、断点续传、原子落盘、沙箱预览、Commander 交接） | 依托本地目录与 SSH worktree，无独立大文件流式传输引擎 | 文件停留在宿主机，无独立大文件流式传输协议 | 文件在 Docker 沙箱容器或挂载目录内读写 |
| **分发与开源许可** | 项目源码 MIT，`-commercial` 构建排除非商用立绘并保留第三方声明 | MIT 开源 + 商业企业版 | MIT 开源 | MIT 核心 + 商业云/企业版 |

## 零遥测与本地优先 ZDR

- **不做产品分析，不集成遥测 SDK。** Hub、Node Agent 和 WebView2 桌面壳不主动回传数据，也不在后台跟踪使用情况。
- **通过受支持的 CLI 接口操作，不碰宿主凭据和私有存储。** HyperADE 调用本地 CLI（`codex`、`claude`、ACP、Pi RPC、`dsh`），不改第三方 CLI 配置，不读写其凭据或私有状态数据库。[产物沙箱](docs/architecture.md#artifact-sandbox-grant-a-file-never-a-directory)也会拦截敏感路径，包括 `state_5.sqlite*`、`.env` 与 `.env.*`、`.key`/`.pem`/`.pfx` 文件、`.ssh` 和 `nodes.json`。
- **仅有三项只读例外。** [合规白名单](scripts/audit_compliance.py)允许发现 Claude Code（可用 `cli_path` 跳过）、读取其会话投影（`projects_dir=`）及读取 Codex 工作区投影（`CODEX_HOME` 或 `codex_home=`）。这些例外不允许写入或访问凭据。
- **不经 HyperADE 云中转，不在云端留存。** Hub 默认绑定 `127.0.0.1:18089`。已配对设备经你的 Tailscale 私网通信，使用 1-RTT Ed25519 + X25519 握手和分方向 HMAC-SHA256 验签。Drop v2 在设备间流式传输，不经云存储。配对密钥、配置和收件留在你自己的设备上（默认归 `--data-dir` 管理）。Hub 将任务、快捷剪贴和有界 SSE 回放保存在[本机 state.db](packages/state-store/README.md)。
- **CLI 和模型服务由你选择。** HyperADE 不收集、不留存、不上传产品遥测。模型请求由本地 CLI 直接发往你选的模型服务商，受你自己的账号和服务商的 ZDR 策略约束。主动配置的外部集成另计：BYO STT 将音频发往你指定的服务，Web Push 经浏览器的推送服务送达。

## 能力矩阵

下表按开发里程碑分组，版本号不代表已发布标签。[v1.4.0](CHANGELOG.md#140--2026-12-22)（2026-12-22，**Project Clarity**）将 SQLite 架构升级至 v18（在 v17 基础上新增 `automation_runs.digest_json`），带来 Agent-Ready 零说明书配置、429 双轨治理与自动化替补、三段式「口袋晨报」及全站大白话减负。界面仅维护简体中文（`zh-CN`）和英语（`en`）。

| 版本 | 工作流 | 能力与边界 |
| --- | --- | --- |
| v0.6.0 | Commander 与可写 Git Diff | 搜索会话、导出脱敏 Markdown/HTML、查看检查点、使用隔离工作树。暂存、取消暂存、丢弃与撤销、提交、合并、推送和创建 PR 仅限本机桌面主回环入口，手机和隧道不可写。 |
| v0.6.0 | Handoff 交接、分屏与赛马 | 预览脱敏的任务和可选补丁，再交给另一个 Agent。`patch_sha256` 用于完整性校验，不证明发送者身份。桌面支持 2–3 栏分屏；主动发起赛马（Fan-out）时，2–3 个目标在独立工作树执行同一提示，各自消耗额度。 |
| v0.6.0 | [扩展系统 v1.2](docs/extension-agent-guide.md) | 6 类 UI 槽位、配置、热重载和上下文提供器。[可选模块](modules/README.md)按需安装，例如 `hyperade ext install local-rag`。核对扫描结果和目录哈希后，运行 `hyperade ext enable local-rag --accept-warnings` 启用 `@rag`。 |
| v0.6.0 | SSH 与临时算力 | 通过 OpenSSH 连接已核对主机密钥、具备 Python 3.10+ 的远端，或邀请 Colab / RunPod 工作节点。Quick Tunnel 可选，执行命令需显式开启。 |
| v0.6.0 | [内置 MCP Server](packages/mcp-server/README.md) | `hyperade mcp` 默认使用 stdio，也可启用需认证的回环 HTTP。支持列出节点与任务、准备或应用 Handoff、发送 Drop 和请求审批；默认不开启派生工作进程。 |
| v0.6.0 | 双向 Drop v2 | 上传可断点续传，共享发件箱支持限时下载。`64 KiB` 指 Drop 引擎读写缓冲，**不代表 Hub 全链路内存上限**。 |
| v0.6.1 | 统一「等你决定」收件箱 | 在一处处理适配器审批、提问与外部 MCP 审批请求。被过滤的敏感项不可批准或回答。MCP 断连后取消待决请求，重启不复活。 |
| v0.6.1 | 单聊 Second Look | 请另一位 Agent 复核最新一条已完成回复，可附带差异。跨节点或目标跳过权限检查需确认，差异中疑似含敏感内容时还要单独确认。只读保障见下表。 |
| v0.6.1 | 任务三段摘要与 `made` 产出物白名单 | 摘要分列进展、卡住的任务和待决事项。本机 `made` 接口只列出明确登记的产出物，每个任务最多 12 条、每项最多 2 MiB；下载时复核 SHA-256。 |
| v0.6.1 | 环境诊断与 SSH/WSL 加固 | CLI 探测区分未找到程序、超时、非零退出等原因。Windows 防火墙探测免提权、只读，不代表端口一定可达。SSH 固定远端解释器并限制 `.pyz` 回滚；WSL 仅列出运行中的发行版，不冷启动已停止的虚拟机。 |
| v0.7.0 | Commander 输入 | `CommanderView` 已内置拖拽上传和图片粘贴。用 `@file` 补全工作区路径，用 `/review` 等斜杠模板展开提示词，也可接入自选语音转写服务（BYO STT）。 |
| v0.7.0 | PWA 与本机终端 | RFC 8291 Web Push 要求 Hub 启用可选加密功能，并在安全上下文中授权浏览器订阅。Windows ConPTY / POSIX PTY 终端按需加载，仅限本机桌面主回环入口的所有者，手机和隧道不可用。 |
| v0.7.0 | 桌面入口与模块 | Windows 提供 Full / Lite 安装器；macOS 与 Linux 通过桌面快捷方式打开浏览器。原有 5 个可选模块之外增加 `quota-panel`、`bot-bridge`。 |
| v0.8.0 | 多 Agent 任务室 | 独立账本记录席位、任务、消息和实时输出。权限检查与轮次上限约束无人干预时的执行。 |
| v0.8.0 | 任务室协作 | Git 仓库中的非只读席位使用独立工作树；只读席位及符合条件的本机非 Git 工作区可沿用原工作区。`divide` 用于分工实现与复核。`independent` 模式下，只有未用 `@` 指定席位的提问才会先盲答再合成。 |
| v0.8.0 | [Room MCP](docs/architecture.md#room-mcp) | 5 个工具仅支持 stdio，限制提问次数并检测循环等待。`structuredContent` 均为对象，席位列表返回 `{"peers": [...]}`。v1.2.0 为 `claude-code` 和 `codex` 按轮注入临时 `--room-only` 配置，不改用户设置。 |
| v0.8.0 | 自动化 | 支持定时 `interval` ≥ 60s 和 `custom_v2` / `github` Webhook，使用 HMAC-SHA256 验签。仅显式开启后才脱敏注入本机工作区的 `SOUL.md` / `MEMORY.md`（合计最多 16 KiB）。不自动推送或合并。 |
| v0.9.0 | SVG 地图与 Chronicle 脉络 | 地图显示席位互动；Chronicle 将里程碑按 5 分钟（5m）分组，结束超过 30 分钟（30m）的组默认折叠。v1.2.0 从房间事件记录分页读取，每页最多 200 条。 |
| v0.9.0 | 11 个官方可选模块 | 加入 `design-picker`、`issue-tracker`、`cloud-vm-recipes`、`model-gateway` 后共 11 个，均按需安装、默认关闭。 |
| v0.9.0 | LAN AEAD v2 | 首次配对经 HTTP 明文交换配对码与节点身份信息，仅限可信私网。两端均须启用可选加密功能。配对后的 LAN Mesh 会话强制使用 AEAD v2（RFC 8439 ChaCha20-Poly1305）加密请求与响应消息体，不允许回退到 v1。 |
| v1.4.0 | Project Clarity 清晰度升级 | Cloudflare、多渠道推送与 SSH 全面支持 AI 代配提示词 + JSON 一键填表；429 前端实时接力 + 后台每日自动化替补重跑（SQLite v18 `digest_json` 与 `GET /api/automations/brief`）；手机三段式「口袋晨报」与桌面紧凑晨报条；总指挥减负、空闲去噪与全站大白话。 |

**升级前请停服，完整备份每个数据目录。** 禁止在共用或已迁移的数据目录上原地降级；回滚时将对应旧版本的备份恢复到独立目录。混部时[先升级 Node，再升级 Hub](docs/packaging.md#install-or-upgrade)。旧节点对 `/handshake/v2` 的错误响应若不是 `404` 或 `405`，可能阻塞握手。详见 [Mesh 协商规则](docs/architecture.md#aead-v2-message-body-encryption)。在 v1.0.0 安装过 `bot-bridge` 的用户还需[升级或重装 `bot-bridge 0.2.0`](CHANGELOG.md#101--2026-12-20)。

**一键极简模式：** 标准版顶栏的 EN/ZH 开关旁可将立绘切换为几何纹章。此操作只改变显示，不会从安装包移除立绘。

**离开电脑时：** 可通过 Tailscale 或可选的 Cloudflare Access [手机扫码接入](docs/mobile-guide.zh-CN.md)。通知支持飞书、钉钉、企微、Telegram、Bark、ntfy 和 Webhook。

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

官方预构建产物内置 `web-dist/`——**运行核心无需安装 Node.js，也无需 `pip install`**。追加 `--commercial`（macOS/Linux）或 `-Commercial`（Windows）获取排除非商用立绘、保留第三方声明的构建。一键安装脚本会在解包前自动按 `SHA256SUMS.txt` 校验下载的文件；手动下载时，请计算文件的 SHA-256 并对照清单中的同名条目（见[校验说明](docs/packaging.md#check-the-download-before-extracting-or-running-it)）。

### 方式一：macOS / Linux 一键便携安装（免 Node.js）

只需本机有 Python 3.10+ 与 POSIX Shell。自动安装至 `~/.local/share/hyperade/current` 并创建 `~/.local/bin/hyperade`，不修改你的 Shell 启动文件或 `PATH`：

```sh
# 标准个人版（含可选角色立绘，顶栏一键可关）
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" --

# 商用构建（排除非商用立绘，保留第三方声明）
installer=$(curl -fsSL https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.sh) && sh -c "$installer" -- --commercial

# 启动（如 ~/.local/bin 已在 PATH 中，直接运行 hyperade up --open）
~/.local/bin/hyperade up --open
```

*支持参数：`--standard`、`--commercial`、`--version <tag>`。*

macOS 和 Linux 当前提供 **CLI + PWA**。用 `hyperade desktop install` 创建 Linux 菜单入口或 macOS `.command` 启动脚本。`hyperade up --app` 优先使用浏览器应用窗口。[用户服务可选](docs/packaging.md#desktop-entry-and-optional-user-service)。这两个平台的原生桌面壳推迟到 v1.1，欢迎社区贡献。

### 方式二：Windows 一键安装或手动下载

在 PowerShell 中一键安装到 `%LOCALAPPDATA%\HyperADE\app`（首次安装默认用标准 Lite 版；用 `-Edition full` 选择内置 Python 与 .NET 8 的包）。Windows 两个版本均使用 WebView2 Evergreen。

```powershell
# 标准 Lite 便携版（复用系统 Python 3.10+ 与 .NET 8 Desktop Runtime x64）
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content))

# Full 商用构建（无需另装 Python / .NET / Node.js）
& ([scriptblock]::Create((Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/M47E1/HyperADE/main/scripts/install.ps1').Content)) -Edition full -Commercial
```

*支持参数：`-Edition full|lite`、`-Commercial`、`-Commercial:$false`、`-Version <tag>`、`-InstallDir <目录>`、`-SkipShortcut`。*

手动下载时请核对 [GitHub Releases](https://github.com/M47E1/HyperADE/releases/latest) 的版本标签。v1.4.0 构建生成 8 份应用安装包，另有[独立模块归档和目录](modules/README.md)：

- **Windows Full / Lite Setup EXE（2 份）：** 仅提供标准版。直接运行安装程序，没有 `-commercial` Setup EXE。
- **Windows Full / Lite 便携 ZIP（4 份）：** Full 和 Lite 均提供标准版及 `-commercial` 版。解压后运行 `HyperADEShell.exe`。
- **macOS / Linux 便携 `.tar.gz`（2 份）：** 提供标准版和 `-commercial` 版。见方式一和[打包指南](docs/packaging.md)。

- **自动探测本地 CLI：** 启动后自动扫描 `PATH` 及常见目录并做真实协议握手；安装或登录新 CLI 后无需重启即可重新检测。
- **两台电脑零命令行配对：** 接入同一 Tailscale 私网，在**多机拓扑图**用 6 位单次配对码即可双向互通。
- **手机扫码接入：** 在本机 Hub 的**设置 → 常规与系统**（`#settings/general`）点**手机扫码接入**，选择 Cloudflare Tunnel + Access 或 Tailscale 纯内网。

### 方式三：从源码启动（Windows、macOS、Linux）

准备 Python 3.10+ 和 Node.js，只需构建一次前端：

```sh
cd packages/web-ui
npm install
npm run build   # 如需排除可选立绘，改用 npm run build:commercial
cd ../..
python3 scripts/hyperade.py up --open
```

也可用 `python3 scripts/hyperade.py --build-ui up --open` 一次完成构建和启动（Windows 如只有 `python` 请替换；`python3 scripts/hyperade.py doctor` 可一键自检）。Hub 数据默认写入 Windows 的 `%LOCALAPPDATA%\HyperADE\hub-data`，或其他系统的 `$XDG_STATE_HOME/hyperade/hub-data`（未设置时用 `~/.local/state/hyperade/hub-data`）。

### 方式四：可选，让 AI Agent 帮你配置

<details>
<summary>复制提示词给 Codex、Claude Code 或 AGY ACP</summary>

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

## 适配器实测分级与 Second Look 只读保障

| 验证层级 | 适配器 |
| --- | --- |
| 已做真实 CLI 联调 | Codex（`codex`）、Claude Code（`claude-code`）、AGY ACP（`agy-acp`） |
| 仅做协议和契约验证 | OpenCode（`opencode`）、Gemini CLI（`gemini-cli`）、Pi RPC（`pi-rpc`）、DeepSeek Harness（`dsh`） |
| 实验性 ACP 预设 | Kimi Code（`kimi-code`）、Qwen Code（`qwen-code`）、Goose（`goose`）、Augment Code（`auggie`）、Cline（`cline`）、GitHub Copilot（`copilot`） |

只有第一档代表真实 CLI 联调，不等于全部能力可用。例如 [Claude Code](packages/adapters/claude-code/README.md) 当前不支持在此逐条答复交互审批。自定义 ACP（`HYPERADE_ACP_CUSTOM`）需单独验证。

**注意 CLI 同名冲突：** `goose`、`auggie`、`cline` 和 `copilot` 已是内置保留 ID，**升级前**请先给同名的自定义 ACP 项改名。启用预设前，在每台 Node 上核对可执行文件路径和发布方；遇到重名时，指定目标 CLI 的绝对路径并重新检测。详见[预设命令](docs/packaging.md#cli-name-conflicts)。

| Second Look 模式 | 工作区受到什么保护？ |
| --- | --- |
| `enforced` | 目标适配器明确强制只读，且未启用跳过权限检查。 |
| `prompt_only` | 仅通过提示词要求复核、不修改，目标仍可能写文件。内置适配器未明确报告强制只读时，按这一档处理。 |

**欢迎[提交适配器实测 Issue](https://github.com/M47E1/HyperADE/issues/new?template=adapter-live-test.yml)**，也可用 PR 补充回归用例。请在临时工作区使用真实 CLI，注明适配器 ID、系统、Python、CLI 和 HyperADE 版本及连接方式，提供探测、发起一轮、恢复会话、停止和审批的复现步骤及脱敏结果。不支持和未测的动作请分别标注，勿上传凭据、私有路径或原始会话记录。

[适配器指南](docs/adapter-guide.md)介绍预设和自定义配置。HyperADE 面向**个人或受信任的单一操作者**，不面向公网直开或多租户托管。各代理沿用自身权限策略；能读取桌面端历史，不等于能接管桌面端正在运行的那一轮。演示模式只是模拟，不代表适配器联调结果。

## 验证与实测数据

[v0.6.1 真机烟雾清单](docs/smoke-checklist.md)只覆盖 v1.4.0 的部分能力。`scripts/audit_compliance.py --check-bundle` 校验 Web UI 首屏 JS + CSS 的 gzip 体积：软目标为 `< 60 KiB`（61,440 B，未达标仅告警），发布硬门槛为 `< 75 KiB`（76,800 B，未达标阻断发布）。请在候选构建上运行 `scripts/bench_baseline.py`，记录提交和环境，不要把历史基准当作本次实测。

## 开源许可与可选立绘说明

- 项目源码 [MIT](LICENSE)，`-commercial` 构建排除非商用立绘并保留[第三方声明](THIRD_PARTY_NOTICES.md)。随包分发的依赖和运行时仍适用各自的条款。
- **可选角色立绘：** 标准版默认展示，**不适用 MIT 许可证，仅限非商业使用**。立绘衍生自 [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)），原角色设计归 **ZipZipPipe（胖次狐）** 与 **上善无形** 所有。详见[逐角色署名](packages/web-ui/public/theme/sprites/LICENSE.md)。使用 `npm run build:commercial` 或 `scripts/package-win.ps1 -Commercial` 可剔除立绘并禁用内置立绘加载。
