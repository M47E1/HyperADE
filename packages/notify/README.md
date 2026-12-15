# HyperADE 事件通知

Python 3.10+，只用标准库。将本目录放入 Python 导入路径即可使用 `hyperade_notify`；不必安装其他 HyperADE 包。

```python
from hyperade_notify import NotifyDispatcher

config = {"type": "webhook", "url": "https://example.invalid/events"}
with NotifyDispatcher([config]) as notifier:
    notifier.enqueue({
        "type": "turn.completed", "node_id": "node-1", "adapter_id": "codex",
        "thread_id": "thread-1", "seq": 1, "ts": "2026-12-15T09:00:00Z",
        "payload": {"turn_id": "turn-1", "summary": "Task finished"},
    })
    notifier.flush()
```

- 默认接收 `turn.completed`、`turn.failed`、`turn.approval_required`、`node.offline`、`node.online`。审批别名 `approval.requested` 统一输出为 `turn.approval_required`；优先用 `payload.request_id` 去重。也可预先调用 `normalize_agent_event(..., allowed_types=...)`。
- `enqueue` 返回是否入队，不等待网络；满队或已关闭时直接丢弃。去重和限速均不重试；限速按渠道跳过发送。`stats()` 提供送达尝试、失败、去重、限速、丢弃等计数。一次成功指 HTTP 层发送成功，不代表平台已接受消息。
- `flush` 返回是否已排空；`close` 停止接收并继续排空，两者都可能因等待超时返回 `False`。自定义传输签名为 `transport(request, *, timeout)`，入参有 `url`、`headers`、`body`，失败应抛异常。

| type | 配置字段 |
| --- | --- |
| `feishu` | `webhook_url`、可选 `secret` |
| `dingtalk` | `webhook_url`、可选 `secret` |
| `wecom` | `webhook_url`、可选 `format`（`text` 或 `markdown`） |
| `telegram` | `bot_token`、`chat_id`、可选 `api_base` |
| `bark` | `server_url`、`device_key`、可选 `group`、`level`、`url` |
| `ntfy` | `server_url`、`topic`、可选 `token`、`priority`、`tags` |
| `webhook` | `url`、可选 `secret`、`headers` |

渠道地址必须来自受信配置，不能取自事件。默认 HTTPS；只有明确设 `allow_http: True` 的本地、RFC1918 或 Tailscale 地址接受 HTTP。默认传输不跟随重定向，不读取系统代理设置，设置网络操作超时，响应最多读取 16 KiB。HTTPS 域名按系统 DNS 解析，不是供不受信用户提交地址的通用 SSRF 代理。输出诊断前用 `redacted_config(channels)`，不要记录原始配置、请求或票据。
