# HyperADE

**用自己的电脑，在一个界面里指挥多个编码代理。**

[![MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB)
![无需 Docker](https://img.shields.io/badge/Docker-not_required-16803c)
![无需 Electron](https://img.shields.io/badge/Electron-not_required-16803c)

[English](README.md) · [架构说明](docs/architecture.md) · [编写适配器](docs/adapter-guide.md)

用同一套桌面和手机网页跟进编码会话、处理受支持的审批、预览工件，还能把文件投递到另一台电脑。Python 3.10+ 后端只用标准库（`dependencies = []`），不用 Docker、Electron 或重型后端框架。真跑任务时，所用代理的 CLI 仍需单独安装并登录。

```mermaid
flowchart LR
    Browser["桌面浏览器 / 手机 PWA"] --> Hub["hub-gateway：界面、API、SSE"]
    Shell["Windows WebView2 桌面壳"] -->|"回环身份验证"| Hub
    Hub -->|"导入路径包含 node-agent 时内嵌运行"| Local["本机节点"]
    Hub -->|"经 Tailscale 连接已配对节点"| Remote["远端 node-agent"]
    Local --> Agents["本机 CLI 适配器"]
    Remote --> RemoteAgents["远端 CLI 适配器"]
```

## 轻量设计，v0.1 实测

| 项目 | HyperADE | Electron / Docker 重型方案参考 |
| --- | --- | --- |
| 后端运行环境 | Python 3.10+，**0 个必装 pip 包**，不用容器镜像 | [Docker 部署](https://docs.docker.com/learn/content/what-is-a-container/)需要容器运行时和镜像，体积取决于具体方案 |
| Web UI 入口 gzip 体积 | JS（`index` 分块）**15.5 KiB**；JS + CSS **19.3 KiB**，约为 **60 KB** 预算的三分之一 | 未做同等界面体积测试 |
| 前端构建 | Preact + Vite，Vite 构建约 **194 ms**；**4** 个懒加载页面分块，gzip 后各 **1.9–5.5 KiB** | 未做同等构建测试 |
| Windows 桌面 | `HyperADEShell.exe` **148.5 KiB**；.NET 8 WebView2 壳完整 Release 目录 **2.10 MiB** | [Electron](https://www.electronjs.org/docs/latest/)约 **150+ MiB**，仅供体积参考，非同一应用对照 |
| 组网握手 | 标准库 Ed25519 + X25519，具备前向保密性的 **1-RTT** 握手耗时 **13.56 ms**；会话默认有效 **30 分钟** | 无跨框架对照 |
| 组网请求认证 | 走 C 加速的标准库 [HMAC-SHA256](https://docs.python.org/3.10/library/hmac.html#hmac.digest)，**15.5 µs/次**（**64,424 次请求认证/秒**，比逐次 Ed25519 认证快 **328 倍**） | 对照的是 Ed25519 微基准，不是 HTTP 吞吐 |
| Drop v2 | 本地流式处理 **64 MiB** 实测 **2,409 MiB/s**；单文件上限 **100 GiB**，默认分块 **8 MiB**，流式缓冲 **64 KiB** | 本地流式基准，不代表局域网或容器吞吐 |

Python 基准环境为 **Python 3.10.11，零 pip 依赖**。桌面壳体积不含单独安装的 .NET Desktop 和 WebView2 运行时，也不含 Python 和 Hub。桌面壳先用回环 Nonce/Proof 验证后端，再通过无名 stdin 管道管理自己启动的进程。同一套响应式网页适配桌面与手机，支持添加到主屏幕（不支持离线操作代理），没有左侧彩色强调边。默认页面也按需加载，因此入口体积不含该页面的分块。

## 30 秒快速上手

在仓库根目录打开 PowerShell，确保 `PATH` 上有 Python 3.10+。不用 `pip install`。下面用到的每个终端都先设置导入路径：

```powershell
$env:PYTHONPATH = @(
  'packages/hub-gateway', 'packages/node-agent', 'packages/protocol',
  'packages/loopback-auth', 'packages/mesh-auth', 'packages/drop-v2',
  'packages/artifact-sandbox', 'packages/adapters/base',
  'packages/adapters/codex', 'packages/adapters/claude-code'
) -join [IO.Path]::PathSeparator
```

**LIVE DEMO：不用 Node.js、代理 CLI、账号或远端节点。** 启动内置演示页和两个模拟节点。可以试着发一轮消息或投递文件；演示上传不会存入接收目录。

```powershell
python -B -m hyperade_hub_gateway --demo --data-dir ./data-demo
```

**真实单节点：一个 Hub 进程，不用配对。** 要用完整的浏览器界面，先构建前端（Node.js 和 npm 仅用于构建）。确保 `PATH` 上有已登录的 Codex 或 Claude Code CLI，然后运行下列命令，**不要与演示同时启动**：

```powershell
Push-Location packages/web-ui
npm install
npm run build
Pop-Location
python -B -m hyperade_hub_gateway --data-dir ./data-local --web-dist packages/web-ui/dist
```

**两种模式都这样打开。** Hub 在 `127.0.0.1:18089` 运行后，另开一个终端，设置同样的导入路径，再执行下面的命令。工具会先验证 Hub，再申请一次性浏览器票据；票据 30 秒后失效。

```powershell
$ticket = python -B -c 'from hyperade_loopback_auth import browser_ticket; print(browser_ticket())'
if ($LASTEXITCODE -eq 0) { Start-Process "http://127.0.0.1:18089/?ticket=$ticket" }
```

同一用户配置下只运行一个使用默认令牌的 Hub。即便指定不同数据目录，演示和真实模式仍共用本机令牌位置。不加 `--web-dist` 时只提供内置演示入口，不提供真实指挥台。启动参数、前端开发和原生桌面安装分别见 [Hub Gateway](packages/hub-gateway/README.md)、[Web UI](packages/web-ui/README.md) 和 [Windows 桌面壳](packages/desktop-shell-win/README.md)。

## Tailscale 自动发现 + 6 位码配对

1. 让 Hub 所在电脑和新节点登录同一个 tailnet。Hub 保持真实模式并使用完整 Web UI；节点的 TCP `18090` 只允许**受信任的操作者和设备**访问。[发现功能](packages/hub-gateway/hyperade_hub_gateway/tailscale.py)读取 [`tailscale status --json`](https://tailscale.com/docs/reference/tailscale-cli#status)，显示 tailnet 设备，不扫描哪些设备启动了 HyperADE。
2. 在另一台电脑的仓库根目录设置导入路径，把节点绑定到它的 Tailscale IPv4 地址。节点 ID 不要重复，状态目录和接收目录不要放在不受信任的位置：

   ```powershell
   python -B -m hyperade_node_agent --host (tailscale ip -4) --node-id workbench --name Workbench --data-dir ./data-node --drop-dir ./received --print-pair-code
   ```

3. 在 Hub 的**节点组网**页面找到这台设备，点**输入配对码**，在 **60 秒**内原样输入六位码（不要漏掉开头的 `0`）。配对码只能成功使用一次，失败五次即失效。发现列表不会提供端口，这套界面流程用 `18090`。成功后在已配对节点列表里确认。
4. 通过可信渠道核对对端身份和公钥；六位码不能替代传输保护。保留 Hub 的注册表和 `identity/` 目录。Windows 上独立启动的远端节点默认只在内存里保存密钥，重启会换身份；要固定身份，请看 [Node Agent 内嵌选项](packages/node-agent/README.md)。

## 可独立复用的包

Python 包复制导入目录即可复用，也可以把包根目录加到 `PYTHONPATH`。各包说明写明了接入边界和额外运行条件。

| 包 | 可以拿来做什么 |
| --- | --- |
| [`loopback-auth`](packages/loopback-auth/README.md) | 本机私有令牌、Nonce/Proof 和一次性浏览器票据 |
| [`mesh-auth`](packages/mesh-auth/README.md) | RFC 8032 Ed25519 身份、RFC 7748 X25519 密钥交换、分方向的 HMAC-SHA256；可选的 `cryptography` 只加速 Ed25519 |
| [`drop-v2`](packages/drop-v2/README.md) | 分块上传、原子落盘不覆盖、Windows NTFS 目录联接和 8.3 短路径检查 |
| [`artifact-sandbox`](packages/artifact-sandbox/README.md) | 有范围限制的工件链接、沙盒响应策略、敏感路径检查 |
| [`desktop-shell-win`](packages/desktop-shell-win/README.md) | 依赖系统运行时的 Windows x64 WPF/WebView2 壳；搬运整个 Release 目录，不能只拷 exe |

## v0.1 范围与插件路线图

三个内置适配器通过同一套 `AdapterContractMixin` 的六项测试。代码行数只统计 Python 实现，不含测试与文档。

| 适配器 | 原生协议或命令 | 行数 |
| --- | --- | ---: |
| [`codex`](packages/adapters/codex/README.md) | 常驻 `codex app-server --listen stdio://` | 539 |
| [`agy-acp`](packages/adapters/agy-acp/README.md) | 常驻 `agy acp`；Hub 默认本机设置不启用它 | 549 |
| [`claude-code`](packages/adapters/claude-code/README.md) | 每轮运行 `claude -p --output-format stream-json`，续聊时加 `--resume` | 450 |

v0.1 面向受信任的操作者，不适合公网直开或多租户托管。代理仍遵循各自的能力范围和权限规则；启用 ACP 前请看对应的权限提示。现在可以在 Node Agent 里显式注册进程内适配器。Gemini CLI、OpenCode、Cursor 是候选方向，不是现有集成。通用插件扫描、在默认 Hub/UI 里直接使用新适配器 ID、第三方请求钩子都未交付。哪些能直接接、哪些要改宿主，见[适配器指南](docs/adapter-guide.md)。

[MIT 许可证](LICENSE) · [第三方声明与精灵图发布阻塞项](THIRD_PARTY_NOTICES.md)
