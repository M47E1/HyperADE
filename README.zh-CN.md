<h1 align="center">HyperADE</h1>

<p align="center">
  <strong>轻量内核的多机 AI Agent 战情室 + 100 GiB 局域网分块互传。</strong><br/>无 Docker · 无 Electron · 零第三方 pip 依赖。用你手头已有的电脑，在一个界面里统一指挥多台机器上的编码代理。
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/MIT-License-0f766e" alt="MIT License" /></a>
  <a href="#30-秒快速上手"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab" alt="Python 3.10+" /></a>
  <a href="docs/architecture.md"><img src="https://img.shields.io/badge/Zero-Docker-0f766e" alt="Zero Docker" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/Zero-Electron-0f766e" alt="Zero Electron" /></a>
  <a href="packages/desktop-shell-win/README.md"><img src="https://img.shields.io/badge/2.48%20MiB-Windows%20Portable-334155" alt="2.48 MiB Windows Portable" /></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="docs/architecture.md">架构与安全模型</a> · <a href="docs/adapter-guide.md">编写适配器</a> · <a href="THIRD_PARTY_NOTICES.md">第三方声明与立绘署名</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.svg" />
    <img src="docs/hero-light.svg" alt="HyperADE dual-node Tailscale mesh visual" width="100%" />
  </picture>
</p>

---

## 为什么做 HyperADE？

在主力工作站、备用轻薄本和手机之间同时调度多个 AI 编码代理时，传统方案往往离不开笨重的 Docker 镜像、上百 MB 的 Electron 壳，或脆弱的终端转发。**HyperADE** 反其道而行之，把内核压到极致干净：

- **一套界面统管桌面与手机：** 跟进 **Codex**、**Claude Code** 和 **Agy ACP** 的会话，发送指令、停止运行、处理代理支持的审批，并在沙箱里预览工件。
- **新建项目、切换模型、随消息发附件：** 可在节点的工作区下建项目，并按需初始化 Git；在适配器支持时切换模型和思考力度，也可沿用默认设置。附件支持选择文件、拖放文件和粘贴图片，每轮最多 8 个，每个不超过 25 MiB。
- **全适配器中途引导：** Codex 和演示模式原生接收补充指令；Claude Code 和 Agy ACP 会中止当前轮次、带上下文继续，发送前界面会提示。
- **纯 Python 3.10+ 标准库零依赖：** `hub-gateway` 与 `node-agent` 均不依赖任何第三方 pip 包（`dependencies = []`），无需容器、无需折腾虚拟环境。
- **对称式多机 Tailscale 组网：** 自动发现同一 tailnet 内的设备，6 位一次性配对码 60 秒建链；控制面走纯标准库 **1-RTT Ed25519 + X25519** 前向保密握手，数据面高频请求全部切到 C 加速 **HMAC-SHA256** 验签。
- **百 GiB 级 Drop v2 互传与沙箱预览：** 8 MiB 分块、64 KiB 恒定流式缓冲、原子落盘永不覆盖；HTML 与图片工件统一经严格 CSP 与 `sandbox="allow-scripts"` 隔离预览。
- **内置 LIVE DEMO 与自由换肤：** 无需登录任何代理 CLI，一行命令即可体验完整界面；支持暗夜/岩灰/日光预设、本地上传自定义壁纸与节点图标，也可按需开启社区开源立绘挂件。

```mermaid
flowchart LR
    Browser["桌面浏览器 / 手机 PWA"] --> Hub["hub-gateway：界面、API、SSE"]
    Shell["Windows WebView2 桌面壳"] -->|"回环 Nonce/Proof + Job Object"| Hub
    Hub -->|"默认同进程内嵌 NodeApp"| Local["本机节点"]
    Hub -->|"Tailscale 上 1-RTT 握手 + HMAC-SHA256"| Remote["远端 node-agent"]
    Local --> Agents["Codex · Claude Code · Agy ACP"]
    Remote --> RemoteAgents["远端 CLI 适配器"]
```

## 极致轻量，v0.1 全项实测

| 维度 | HyperADE（v0.1 实测） | 重型方案参考 |
| --- | --- | --- |
| 后端运行环境 | Python 3.10+，**0 个必装 pip 包**（`python -S` 纯标准库实测通过） | [Docker 部署](https://docs.docker.com/learn/content/what-is-a-container/)需容器运行时与数百 MB 镜像 |
| Web UI 首屏体积（gzip，本次指挥席更新） | 入口 JS **17.07 KiB** · 入口 JS + CSS **21.06 KiB** · 入口 + 默认指挥席共 **28.70 KiB**（预算 `< 60 KiB`） | Preact + Vite；4 个懒加载路由分块 |
| Windows 桌面便携包 | 完整绿色包（桌面壳 + 后端 + 前端）共 **2.48 MiB**；`HyperADEShell.exe` 仅 **148.5 KiB** | [Electron](https://www.electronjs.org/docs/latest/) 常见 **~150+ MiB**（仅作量级参考，非同一应用对照） |
| 组网控制面握手 | 纯标准库 RFC 8032 Ed25519 + RFC 7748 X25519 **1-RTT** 前向保密握手 **13.56 ms**（会话默认 **30 分钟**） | 零依赖纯标准库实现；如环境已装 `cryptography` 会自动加速 Ed25519 |
| 组网数据面验签 | C 加速标准库 [HMAC-SHA256](https://docs.python.org/3.10/library/hmac.html#hmac.digest) **15.5 µs/次**（**64,424 次/秒**，比逐次 Ed25519 快 **328 倍**） | 与逐次 Ed25519 验签微基准对照 |
| Drop v2 大文件互传 | 本地 64 MiB 流式实测 **2,409 MiB/s**；单文件上限 **100 GiB**，默认 **8 MiB** 分块，**64 KiB** 恒定缓冲 | Hub 对标准 8 MiB 块走内存快路径不落临时盘；双端原子落盘永不覆盖 |

*以上 Python 指标均在 **Python 3.10.11 零 pip 依赖环境（`python -S`）**下实测。Windows 便携包体积不含系统级 .NET 8 Desktop Runtime、WebView2 Evergreen Runtime 与 Python。桌面壳启动时先完成回环 Nonce/Proof 校验并换取一次性浏览器票据，并将自启 Hub 纳入 Windows Job Object 管理，退出或异常崩溃时由系统干净回收整棵子进程树。*

## 30 秒快速上手

在仓库根目录打开 PowerShell，确保 `PATH` 上有 Python 3.10+（无需 `pip install`）。下面用到的每个终端先设置一次导入路径：

```powershell
$env:PYTHONPATH = @(
  'packages/hub-gateway', 'packages/node-agent', 'packages/protocol',
  'packages/loopback-auth', 'packages/mesh-auth', 'packages/drop-v2',
  'packages/artifact-sandbox', 'packages/adapters/base',
  'packages/adapters/codex', 'packages/adapters/claude-code', 'packages/adapters/agy-acp'
) -join [IO.Path]::PathSeparator
```

### 方式一：LIVE DEMO（不用代理 CLI、账号或第二台机器）

演示需要已构建的前端；如果没有构建产物，先按方式二的命令构建。运行演示本身不需要 Node.js。

```powershell
python -B -m hyperade_hub_gateway --demo --data-dir ./data-demo --web-dist packages/web-ui/dist
```

### 方式二：真实单节点模式（单 Hub 进程内嵌本机节点，无需配对）

先构建一次前端（Node.js 仅用于构建），确保要用的 CLI（`codex`、`claude` 或 `agy`）已登录并在 `PATH` 上，再启动 Hub（不要与演示模式共用默认令牌同时启动）：

```powershell
Push-Location packages/web-ui
npm install
npm run build
Pop-Location
python -B -m hyperade_hub_gateway --data-dir ./data-local --web-dist packages/web-ui/dist
```

### 在浏览器中安全打开（一次性票据免泄令牌）

Hub 在 `127.0.0.1:18089` 就绪后，另开一个终端设置相同的 `PYTHONPATH` 执行以下命令。工具会先验证 Hub 的 Nonce/Proof 身份，再换取 30 秒有效的一次性浏览器票据：

```powershell
$ticket = python -B -c 'from hyperade_loopback_auth import browser_ticket; print(browser_ticket())'
if ($LASTEXITCODE -eq 0) { Start-Process "http://127.0.0.1:18089/?ticket=$ticket" }
```

> 想要无边框原生 Windows 桌面客户端？运行 `scripts/package-win.ps1` 即可生成仅 **2.48 MiB** 的 `dist/HyperADE-win-x64/` 绿色便携目录，详见 [`packages/desktop-shell-win/README.md`](packages/desktop-shell-win/README.md)。

## Tailscale 自动发现 + 6 位码一键配对

1. 让两台电脑登录同一个 Tailscale tailnet，仅允许**受信任的操作者与设备**访问节点的 TCP `18090` 端口。[发现模块](packages/hub-gateway/hyperade_hub_gateway/tailscale.py)直接读取 `tailscale status --json`，不扫端口。
2. 在远端电脑设置同样的 `PYTHONPATH`，绑定 Tailscale IPv4 启动 `node-agent` 并打印 6 位配对码：

   ```powershell
   python -B -m hyperade_node_agent --host (tailscale ip -4) --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. 在 Hub 的**节点组网**页面选中发现的设备，点击**输入配对码**，在 **60 秒**内输入 6 位码（含前导 `0`；单次有效、错 5 次作废、默认连接 `18090` 端口）。
4. 通过可信渠道核对双方 Ed25519 公钥。Hub（`identity/`）与 Node Agent（`node.key`，受 Windows DACL 或 POSIX `0600` 保护）都会默认持久化身份密钥，重启无需重新配对。

## 5 个可单独搬走的零依赖基础包

底层安全、组网、大文件传输与桌面壳模块完全解耦，可直接复制到其他 Python 3.10+ 或 .NET 8 项目复用：

| 基础包 | 拿走即可直接用 |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | 私有回环令牌（Windows DACL / POSIX `0600`）、Nonce/Proof 防端口劫持、一次性浏览器票据 |
| [`mesh-auth`](packages/mesh-auth/README.md) | 纯标准库 RFC 8032 Ed25519 + RFC 7748 X25519 1-RTT 会话协商与分方向 HMAC-SHA256 验签 |
| [`drop-v2`](packages/drop-v2/README.md) | 100 GiB 分块传输引擎、原子落盘永不覆盖、Windows NTFS 目录联接与 8.3 短路径防御 |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | 限时能力链接、严格 HTML/图片沙箱 CSP 策略、敏感文件黑名单 |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | Windows x64 WPF + WebView2 轻量原生壳，带 Job Object 进程树回收与系统托盘 |

## 内置三大适配器与 v0.1 边界

三大适配器遵循同一套统一契约，并共享同一套 `AdapterContractMixin` 契约测试。行数仅统计生产 `.py` 源码（不含测试与文档）：

| 适配器 | 会话与原生通道 | 中途引导 | 实现行数 |
| --- | --- | --- | ---: |
| [`codex`](packages/adapters/codex/README.md) | 通过常驻 `codex app-server --listen stdio://` 访问其提供的 CLI 与 Desktop 会话 | 原生 | 693 行 |
| [`agy-acp`](packages/adapters/agy-acp/README.md) | 读取本机 Antigravity GUI 历史，通过常驻 `agy acp` 执行 CLI 轮次；适配器可用时默认注册，并保留 CLI 的权限检查 | 重启续发 | 722 行 |
| [`claude-code`](packages/adapters/claude-code/README.md) | 按轮调用 `claude -p --output-format stream-json`，续聊附带 `--resume` | 重启续发 | 447 行 |
| 演示模式 | 内存模拟，不调用 CLI、不创建真实目录或 Git 仓库 | 原生 | — |

v0.1 定位为**个人/受信操作者的多机控制台**，不面向公网直开或多租户托管。各代理沿用自身权限策略；能读取桌面端历史，不等于能接管桌面端正在运行的那一轮。Agy ACP 只在会话声明了对应选项时才应用指定的模型和思考力度。自定义进程内适配器可通过 `PluginRegistry` 注册（见 [`docs/adapter-guide.md`](docs/adapter-guide.md)）；Gemini CLI、OpenCode 与 Cursor 列在后续路线图中。

## 开源许可与可选立绘说明

- **项目源码：** [MIT 许可证](LICENSE)。
- **可选角色立绘包（`packages/web-ui/public/theme/sprites/`）：** 界面默认关闭，且**不适用 MIT 许可证**。立绘衍生自 [`lmy414/ai-chan-sheets`](https://github.com/lmy414/ai-chan-sheets)（[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)），原角色设计归 **ZipZipPipe（胖次狐）** 与 **上善无形** 所有——**仅限非商业使用并须保留署名**。如需按 MIT 进行商业分发，请先删除该目录再构建。完整逐角色出处与条款见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 [`packages/web-ui/public/theme/sprites/LICENSE.md`](packages/web-ui/public/theme/sprites/LICENSE.md)。
