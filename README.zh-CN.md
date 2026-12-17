<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>一套本地优先的控制台，统一调度 GPU 和 AI 代理。</strong><br/>电脑和手机 PWA 都能调度代理，也能通过私有网络传输单个最高 100 GiB 的文件。
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/MIT-License-0f766e" alt="MIT License" /></a>
  <a href="#零遥测与本地优先-zdr"><img src="https://img.shields.io/badge/Zero_Telemetry-Local--First_ZDR-0f766e" alt="零遥测 / 本地优先 ZDR" /></a>
  <a href="#30-秒快速上手"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python 3.10+" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker-0f766e" alt="Zero Docker" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/Zero-Electron-0f766e" alt="Zero Electron" /></a>
  <a href="https://github.com/M47E1/HyperADE/releases/latest"><img src="https://img.shields.io/badge/Windows-Portable-334155" alt="Windows 便携版" /></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="#30-秒快速上手">快速上手</a> · <a href="docs/mobile-guide.zh-CN.md">手机接入指南</a> · <a href="docs/architecture.md">架构与安全模型</a> · <a href="docs/adapter-guide.md">编写适配器</a> · <a href="THIRD_PARTY_NOTICES.md">第三方声明与立绘署名</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/hero-light.png" />
    <img src="docs/hero-dark.png" alt="HyperADE v0.4.1 桌面与移动端界面" width="100%" />
  </picture>
</p>

---

## 为什么做 HyperADE？

- **零产品遥测，不依赖 HyperADE 云端：** 在本机运行，配对自己的设备。HyperADE 不做产品分析，不设云端中转或留存服务。
- **电脑和手机共用一套控制台：** 跟进会话、处理审批，并引导 Codex、Antigravity、Claude Code 等受支持的代理。
- **私有组网与 100 GiB 互传：** 通过 Tailscale 配对；文件分块传输，会话有效时支持续传，HTML 和图片在沙箱中预览。
- **轻量原生界面：** Windows WebView2 搭配手机 PWA，无需 Electron、Docker 或必装 pip 包。GPU 调度、人工接管等业务流程可由外部扩展提供。

## 零遥测与本地优先 ZDR

- **不做产品分析，不集成遥测 SDK。** Hub、Node Agent 和 WebView2 桌面壳不主动回传数据，也不在后台跟踪使用情况。Python 3.10+ 后端可用纯标准库运行（`python -S`，0 个必装 pip 包）；通过审计的 Web UI 首屏构建产物 gzip 后均 **小于 60 KiB**。
- **通过受支持的 CLI 接口操作，不碰宿主凭据和私有存储。** HyperADE 调用本地 CLI（`codex`、`claude`、ACP、Pi RPC、`dsh`），严格禁止读写 `~/.claude.json`、`~/.codex/auth.json` 和 `state_*.sqlite*`。[产物沙箱](docs/architecture.md#artifact-sandbox-grant-a-file-never-a-directory) 也会拦截敏感路径，包括 `state_5.sqlite*`、`.env` 与 `.env.*`、`.key`/`.pem`/`.pfx` 文件、`.ssh` 和 `nodes.json`。
- **仅有三项只读例外。** [`scripts/audit_compliance.py`](scripts/audit_compliance.py) 的 `ZI_LEGACY_READONLY_HOME` 白名单允许用 `.claude/local` 发现 CLI（可用 `cli_path` 跳过）、用 `.claude/projects` 读取会话投影（可用 `projects_dir=` 改路径）、用 `.codex/.codex-global-state.json` 读取工作区信息（可用 `CODEX_HOME` 或 `codex_home=` 指定其他目录）。这些例外不允许写入，也不允许访问上面列出的禁用文件。
- **不经 HyperADE 云中转，不在云端留存。** Hub 默认绑定 `127.0.0.1:18089`。已配对设备经你的 Tailscale 私网通信，使用 1-RTT Ed25519 + X25519 握手和分方向 HMAC-SHA256 验签。Drop v2 在设备间流式传输，不经云存储。配对密钥、配置和收件留在你自己的设备上（默认归 `--data-dir` 管理）；SSE 回放仅限有界内存。
- **CLI 和模型服务由你选择。** HyperADE 不收集、不留存、不上传产品遥测。模型请求由本地 CLI 直接发往你选的模型服务商，受你自己的账号和服务商的 ZDR 策略约束。主动配置的外部集成不在此承诺范围内。

## 本仓库的 MIT 开源核心包含什么？（v0.4.1）

开源核心包含 **19 个 Python 包**，另有 `web-ui` 和 `desktop-shell-win`。仓库提供对称式 Hub 与节点运行时、Windows 原生 WebView2 桌面壳、斜切战情室 Web 界面（暗夜/浅粉/极客三套预设 + 本地分主题壁纸与节点图标）、**Extension API v1**（由 `ExtensionHost` 挂载的 6 类 UI 扩展槽，以及有界节点遥测）、多引擎代理适配器、Tailscale 配对与组网认证（公开 `/node/v1/health` 与认证后 `/node/v1/status` 严格隔离）、**Drop v2** 与沙箱预览及 **Drop → 总指挥媒体交接**、**只读 Git Diff**、**7 渠道推送通知**（飞书/钉钉/企微/Telegram/Bark/ntfy/Webhook）、**移动端扫码接入**，以及可选的 Cloudflare Access JWT 校验。私有 GPU 切模调度器、客服接管流程、个人简报流、CNG 设备身份与私有手机网关部署**不随本仓库提供**，而是通过 `--ext-dir` 外部插件热插拔挂载。

开源界面支持跟进会话、查看工作区只读 Git Diff、处理审批，以及在适配器支持时引导或停止任务。可以创建项目、发送聊天附件；模型和思考力度选项取决于适配器。每个会话的写租约防止写入冲突。LIVE DEMO 使用模拟节点，不需要登录代理。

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

### 方式一：Windows Full 完整包（推荐）

1. 从 [GitHub Releases](https://github.com/M47E1/HyperADE/releases/latest) 下载 **`HyperADE-*-win-x64-full.zip`**。完整包自带 Python 和 .NET 8，不用另装 Python、.NET、Node.js 或 pip。已经有 Python 3.10+ 和 .NET 8 Desktop Runtime x64，可选 **`HyperADE-*-win-x64-lite.zip`**（小于 2 MiB）。
2. 解压后双击 `HyperADEShell.exe`，直接进入真实模式。两种包都使用 Windows 的 WebView2 Evergreen Runtime，更新过的 Windows 通常已预装。
3. 在**本机接入与系统配置**（`#theme`）点击**创建桌面快捷方式**。HyperADE 会自动从 PATH 和常见安装位置查找受支持的 CLI，并在后台做真实协议握手。Agent 诊断会区分已连通、未安装、待登录和启动异常；安装或登录后不用重启就能重新检测。

**两台电脑不用敲命令就能配对：**让两台都连入同一 Tailscale 私网，再从**多机拓扑图**打开配对面板。两端支持时，默认一个配对码就能双向互通。配对后在 **Agent 管理**中选本机或对端，即可查看、重扫和配置目标电脑的 Agent。

**手机扫码：**在配置页点击**手机扫码接入**。推荐按[手机接入指南](docs/mobile-guide.zh-CN.md)配置 Cloudflare Tunnel + Access，手机用 5G 或 Wi-Fi 都能访问，不用切换 VPN；也可在同一弹窗选择 Tailscale 纯内网。

### 方式二：从源码启动（Windows、macOS、Linux）

准备 Python 3.10+ 和 Node.js，只需构建一次前端：

```sh
cd packages/web-ui
npm install
npm run build
cd ../..
```

启动真实模式。默认在本机回环地址启动，自动换取一次性票据并打开浏览器：

```sh
python3 scripts/hyperade.py up --open
```

也可用 `python3 scripts/hyperade.py --build-ui up --open` 一次完成构建和启动。
从其他目录调用时，传入 `scripts/hyperade.py` 的绝对路径即可。脚本会定位仓库；显式传入的相对数据或配置路径仍以当前目录为准。

如果 `PATH` 上的命令是 `python`，用它替换 `python3`。运行 `python3 scripts/hyperade.py doctor` 可一键自检。Hub 数据默认写入 Windows 的 `%LOCALAPPDATA%\HyperADE\hub-data`，或其他系统的 `$XDG_STATE_HOME/hyperade/hub-data`（未设置时用 `~/.local/state/hyperade/hub-data`）。要继续使用旧源码环境的数据，请显式传入原来的 `--data-dir`。

### 方式三：可选，让 AI Agent 帮你配置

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

## v0.2 适配器与验证范围

| 适配器 | 验证层级 |
| --- | --- |
| Codex、Claude Code、Antigravity（`agy-acp`） | 已做真实 CLI 联调 |
| 通用 ACP 引擎预设：OpenCode、Gemini CLI | 已做协议和契约验证，待真实 CLI 联调 |
| 原生 Pi RPC（`pi-rpc`）、通用 DeepSeek Harness（`dsh`） | 已做协议和契约验证，待真实 CLI 联调 |
| 通用 ACP 引擎预设：Kimi Code、Qwen Code | 实验性，待真实 CLI 联调 |
| 自定义 ACP（`HYPERADE_ACP_CUSTOM`） | 自备兼容 ACP 的 CLI，使用前验证所需能力 |

[适配器指南](docs/adapter-guide.md)介绍预设和自定义配置。HyperADE 面向**个人或受信任的单一操作者**，不面向公网直开或多租户托管。各代理沿用自身权限策略；能读取桌面端历史，不等于能接管桌面端正在运行的那一轮。演示模式只是模拟，不代表适配器联调结果。

## 验证与实测数据

| 维度 | 结果 | 基线 |
| --- | --- | --- |
| 后端验证 | **19 套纯标准库测试**（`python -S`）；Python 3.10+ 运行时 **0 个必装 pip 包** | v0.4.1（`01f76bc`） |
| Web UI 单测 | **77/77 通过** | v0.4.1（`01f76bc`） |
| Web UI 体积（gzip） | 入口 JS + CSS **41.55 KiB** · 默认路由 **52.79 KiB** · 手机拓扑 **58.79 KiB** · 桌面云状 **58.46 KiB**（均 `< 60 KiB`） | v0.4.1（`01f76bc`） |
| Windows 桌面便携包 | **2.95 MiB**（不含系统运行时）；`HyperADEShell.exe` **148.5 KiB** | 历史数据（`184a09c`） |
| 组网控制面握手 | Ed25519 + X25519 **1-RTT** 前向保密握手 **13.56 ms** | 历史数据（`184a09c`） |
| 组网数据面验签 | 标准库 HMAC-SHA256 **15.5 µs/次**，是微基准，不是端到端耗时 | 历史数据（`184a09c`） |
| Drop v2 大文件互传 | 本地 64 MiB 流式测试 **2,409 MiB/s** | 历史数据（`184a09c`） |

## 开源许可与可选立绘说明

- **项目源码：** [MIT 许可证](LICENSE)。
- **可选角色立绘包（`packages/web-ui/public/theme/sprites/`）：** 标准非商业构建默认展示（可在外观页随时关闭），且**不适用 MIT 许可证**。立绘衍生自 [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)），原角色设计归 **ZipZipPipe（胖次狐）** 与 **上善无形** 所有——**仅限非商业使用并须保留署名**。如需按 MIT 进行商业分发，请使用 `npm run build:commercial` 或 `scripts/package-win.ps1 -Commercial` 自动剔除全部立绘并关闭内置立绘加载。完整逐角色出处与条款见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md)。
