# HyperADE Hub Gateway

Python 3.10+，只用标准库和工作区包，不需要安装依赖。下面的命令从仓库根目录运行：

```powershell
$env:PYTHONPATH = (@(
    "packages/hub-gateway", "packages/protocol", "packages/mesh-auth",
    "packages/loopback-auth", "packages/artifact-sandbox", "packages/drop-v2",
    "packages/adapters/base", "packages/adapters/codex", "packages/adapters/claude-code"
) | ForEach-Object { Join-Path $PWD $_ }) -join [IO.Path]::PathSeparator

python -B -m hyperade_hub_gateway --demo --data-dir .\data
```

- 不带 `--demo` 即为单节点。没有 `nodes.json` 也能启动。将 `packages/node-agent` 加入 `PYTHONPATH` 即可内嵌 `NodeApp`，不启动第二个监听服务；不可导入时使用轻量本机宿主。两者默认启用可导入的 Codex、Claude Code 适配器。两台演示节点不启动 CLI、不连接真实节点，Drop 只模拟收件，不保存上传内容。
- 用 `--web-dist PATH` 服务正式 SPA；不指定时显示内置演示页。其他参数是 `--listen HOST:PORT`（默认 `127.0.0.1:18089`）、`--config PATH`（默认 `DATA_DIR/nodes.json`）、`--data-dir PATH`、`--isolated-token`、`--parent-stdin`。后者在父进程管道到达 EOF 时关停。
- 本机浏览器由桌面壳领票；也可以在另一终端执行 `python -B -c "from hyperade_loopback_auth import browser_ticket; print(browser_ticket())"`，立即访问 `http://127.0.0.1:18089/?ticket=<输出>`。票据仅用一次。默认使用工作区已有的本机 token 存储约定；隔离模式不写 token 文件，可由父进程传入 `HYPERADE_LOOPBACK_TOKEN`。
- 局域网直连用监听地址对应的 IP 访问，来源必须命中配置的 CIDR。公网不直接开放；启用 Cloudflare Access 后，非回环请求还必须通过 JWT 和所有者邮箱校验。入口按实际 TCP 源地址判断，不信任转发 IP 请求头；把代理部署在独立的可信地址，并显式配置允许的 CIDR。

## 对接

- Hub 配对：`POST /api/mesh/pair` 接收 `{"code":"123456","peer":{"tailscale_ip":"100.64.0.2","port":18090}}`，也接受扁平字段。六位码在远端生成；仅向 Tailscale 地址发起配对。保存 `nodes.json` 和私有目录 `DATA_DIR/identity/`，否则已配对节点不再认可 Hub 身份。
- 节点接口：将 `/api/nodes/{id}` 替换为 `/node/v1`，保留原始 path/query；适配器 health 从节点级 `/node/v1/health` 中提取。节点事件走 `/node/v1/events?since=N`。握手后使用 session MAC。Drop 块使用 Wave 3A 的 `metadata_sha256` 模式，签名绑定会话、偏移、长度和内容摘要；`X-HyperADE-Content-SHA256` 携带内容摘要。节点的 `401` 必须发生在业务处理前；传输失败不重发 POST。
- 可注入本机节点：`Gateway(local_node=...)` 接收带 `node_id`、`name`、`adapters`、`request(method, target, headers, body)` 和 `close()` 的对象。返回 `(status, headers, bytes)`。Drop 块的 `body` 是可增量读取的输入；其他 POST 是 bytes。事件可提供 `events(since)`（产出线协议字典），或使用适配器的 `stream_events(since_seq=...)`。
- 聚合 SSE 用 `id` / JSON 中的 `seq` 续读，接受 `since` 和 `Last-Event-ID`。游标出窗口返回 `409`，重新获取页面数据后可不带游标重连。切换真实/演示模式会断开旧流并清空回放，避免跨模式回放内容。
- `GET /api/theme` 返回主题偏好和 `files`，`POST /api/theme` 保存部分更新。上传可用浏览器 FormData，也可向 `POST /api/theme/upload` 发送原始图片，加上 `Content-Type` 和 `X-HyperADE-Filename`（可 URL 编码）。传 `X-HyperADE-Theme-Kind: wallpaper` 可直接设置壁纸；用 `node_icon` 时同时传 `X-HyperADE-Node-Id`。两种上传均返回同源 `url` 和更新后的 `theme`。
- 独立本机宿主的 `POST .../media` 接受 PNG/JPEG/WebP 原始字节，返回供 Codex 使用的 `media_id`。内嵌或远端 Wave 3A 节点按其约定使用 `application/octet-stream` 与 `X-HyperADE-Media-Name`。

## 测试

复用上面的 `PYTHONPATH`；测试只使用临时目录、回环 mock 和测试公钥，不会访问 Tailscale 或 Cloudflare。

```powershell
python -B -m unittest discover -s packages/hub-gateway/tests -v
```
