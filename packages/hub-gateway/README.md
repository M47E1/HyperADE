# HyperADE Hub Gateway

Python 3.10+，核心只用标准库和工作区包，不需要安装依赖。下面的命令从仓库根目录运行：

```powershell
$env:PYTHONPATH = (@(
    "packages/hub-gateway", "packages/node-agent", "packages/protocol", "packages/mesh-auth",
    "packages/loopback-auth", "packages/artifact-sandbox", "packages/drop-v2",
    "packages/notify", "packages/git-diff", "packages/git-ops", "packages/state-store", "packages/qr-svg", "packages/ops-dx",
    "packages/ephemeral-worker",
    "packages/adapters/base", "packages/adapters/acp", "packages/adapters/agy-acp",
    "packages/adapters/codex", "packages/adapters/claude-code", "packages/adapters/dsh", "packages/adapters/pi-rpc"
) | ForEach-Object { Join-Path $PWD $_ }) -join [IO.Path]::PathSeparator

python -B -m hyperade_hub_gateway --demo --web-dist packages/web-ui/dist --data-dir .\data
```

- 不带 `--demo` 即为真实模式。没有 `nodes.json` 也能启动。内嵌 `NodeApp` 不启动第二个监听服务，依次注册 Codex、Antigravity ACP、Claude Code，再发现可选引擎。缺少 `hyperade_node_agent` 时，本机节点操作返回 `503 node_agent_unavailable`，演示和远端节点仍可用。演示不启动 CLI、不连接真实节点，Drop 不保存上传内容。
- 先构建 `packages/web-ui/dist`，用 `--web-dist PATH` 服务同一套 Web UI。省略该参数时仅显示启动提示。其他参数是 `--listen HOST:PORT`（默认 `127.0.0.1:18089`）、`--config PATH`（默认 `DATA_DIR/nodes.json`）、`--data-dir PATH`、`--isolated-token`、`--parent-stdin`。后者在父进程管道到达 EOF 时关停。
- 本机浏览器由桌面壳领票；也可以在另一终端执行 `python -B -c "from hyperade_loopback_auth import browser_ticket; print(browser_ticket())"`，立即访问 `http://127.0.0.1:18089/?ticket=<输出>`。票据仅用一次。默认使用工作区已有的本机 token 存储约定；隔离模式不写 token 文件，可由父进程传入 `HYPERADE_LOOPBACK_TOKEN`。
- 局域网直连用监听地址对应的 IP 访问，来源必须命中配置的 CIDR。公网不直接开放；启用 Cloudflare Access 后，非回环请求还必须通过 JWT 和所有者邮箱校验。入口按实际 TCP 源地址判断，不信任转发 IP 请求头；把代理部署在独立的可信地址，并显式配置允许的 CIDR。

## 对接

- Hub 配对：`POST /api/mesh/pair` 接收 `{"code":"123456","peer":{"tailscale_ip":"100.64.0.2","port":18090}}`，也接受扁平字段。六位码在远端生成，地址字段沿用 `tailscale_ip`。默认只向 Tailscale 地址发起配对；成功响应含 `transport`（`tailscale` 或 `lan`）。保存 `nodes.json` 和私有目录 `DATA_DIR/identity/`，否则已配对节点不再认可 Hub 身份。
- LAN 直连配对只在受信任私网中通过 `hub.lan_pair_cidrs` 显式启用（例如 `["192.168.1.0/24"]`）。目标和 Hub 的 LAN 源地址都必须命中此名单，远端 Node 也须通过 `--allow-cidr` 允许 Hub 源地址。该名单只控制 Hub 向外配对，不改变 `hub.allowed_cidrs` 的 HTTP 入站限制；仅添加入站网段也不会开启 LAN 配对。
- 首次配对经 HTTP 交换配对码与节点身份信息，此时尚未建立加密会话。配对后的 LAN Mesh 会话强制使用 AEAD v2（RFC 8439 ChaCha20-Poly1305）加密请求与响应消息体，两端均须启用可选的 `hyperade[crypto]`，不允许回退到 v1。
- 自 `v1.0.1` 起，CLI、`HyperADEShell.exe`、`install.sh` 和 Homebrew 的启动器默认以 `-I -S -B` 隔离启动。需要 LAN AEAD v2 或 Web Push 时，请显式执行 `hyperade crypto enable` 并重启 Hub。真实模式下，启动器会自动验证私有 `crypto-venv`，仅在验证通过后才用该环境的解释器以 `-I -B` 启动 Hub。
- 源码用户仍可在源码根目录执行 `pip install '.[crypto]'`，再用该 Python 环境启动 Hub。LAN 对端的 Node 也须在启用了 `hyperade[crypto]` 的环境中启动，仅在 Hub 上启用并不会配置对端。
- 节点接口：将 `/api/nodes/{id}` 替换为 `/node/v1`，保留原始 path/query。远端适配器 health、扩展遥测和 Drop 能力来自会话认证的 `GET /node/v1/status`，不是公开的 `GET /node/v1/health`。首次收到有效快照前，远端引擎列表为空，Drop 不可用。
- Drop 块用 session MAC 签名绑定会话、偏移、长度和内容摘要，标准 8 MiB 块不落临时盘。只有节点返回 `401` 且带 `X-HyperADE-Auth-Failed: 1` 时才重新握手并重试；适配器错误和传输失败不会触发 POST 重发。
- 可注入本机节点：`Gateway(local_node=...)` 接收带 `node_id`、`name`、`adapters`、`request(method, target, headers, body)` 和 `close()` 的对象。返回 `(status, headers, bytes)`。Drop 块的 `body` 是可增量读取的输入；其他 POST 是 bytes。事件可提供 `events(since)`（产出线协议字典），或使用适配器的 `stream_events(since_seq=...)`。
- 聚合 SSE 用 `id` / JSON 中的 `seq` 续读。显式传 `since` 时，会取它和 `Last-Event-ID` 中较新的游标；出窗口返回 `409`。重新获取页面数据后，不带 `since` 从实时位置重连。空闲时收到浏览器可监听的 `heartbeat`，不改变游标。切换真实/演示模式会断开旧流并清空回放。
- `GET /api/theme` 返回缓存的主题偏好和 `files`，`POST /api/theme` 保存部分更新。上传只接受 `POST /api/theme/upload` 的原始图片字节，加上 `Content-Type` 和 `X-HyperADE-Filename`（可 URL 编码）。用 `X-HyperADE-Theme-Kind: wallpaper` 设置壁纸；用 `node_icon` 时同时传 `X-HyperADE-Node-Id`。返回同源 `url` 和更新后的 `theme`。主题文件总限额为 64 MiB / 64 个，不含单独限额的偏好文件。
- 本机和远端的 `POST .../media` 都使用 `application/octet-stream` 与 `X-HyperADE-Media-Name`，返回节点媒体文件的收据。

## SSH 主机（源码运行）

仅限真实模式下已认证的本机回环主监听器。Hub 使用本机 OpenSSH 批处理认证；请先配置免交互登录和已知主机密钥。远端需要支持 POSIX 命令引用的 shell、Python 3.10+（`python3`）和本地端口转发，无须安装常驻服务。

- `GET /api/mesh/ssh/config-hosts` 列出 SSH 配置里的具体别名。`POST /api/mesh/ssh/probe` 可用 `{"host":"build-host"}` 检查连接和 Python 版本。仅在明确传入 `"accept_new_host_key":true` 时允许探测接受新主机密钥；上传、启动和重连始终严格检查。
- `POST /api/mesh/ssh` 例如 `{"host":"build-host","name":"Build","user":"dev","port":22}`。必填 `host`、`name`，可选 `id`、`user`、`port` 和上述一次性确认。不要发送密码或私钥。成功后，Hub 将连接信息单独保存至 `DATA_DIR/ssh-nodes.json`，重启时恢复。用 `GET /api/mesh/ssh` 查看，或 `POST /api/mesh/ssh/{id}/reconnect` 主动重连。
- `DELETE /api/mesh/ssh/{id}` 停止重连并移除登记。默认保留远端缓存；加 `?cleanup_remote=1` 会删除该远端帐号共享的整个 `~/.cache/hyperade/agent/`，不删除节点数据。远端进程收到父管道 EOF 后有 120 秒宽限期。

可单独运行 `python -B -S -X utf8 scripts/build_node_pyz.py --output dist/hyperade-node.pyz` 生成归档和 SHA-256 文件。Hub 按摘要检查远端缓存，只有缺失或不匹配才上传。

## 测试

复用上面的 `PYTHONPATH`；测试只使用临时目录、回环 mock 和测试公钥，不会访问 Tailscale 或 Cloudflare。

```powershell
python -B -m unittest discover -s packages/hub-gateway/tests -v
```
