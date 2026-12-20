# Codex 适配器

默认沿用 Codex 自身权限。仅当主机所有者在启动 HyperADE 前设置环境变量 `HYPERADE_CODEX_FULL_ACCESS=1` 时，常驻和 Room 的新 Codex 进程均以 `danger-full-access`、`approval_policy=never` 启动。此设置也影响经配对设备提交的任务；仅在信任全部调用方时启用。移除变量并重启服务可恢复默认行为。

Python 3.10+，仅用标准库和同仓的 `hyperade_adapter_base`。把 `packages/adapters/base` 和本目录加入 `PYTHONPATH`，再导入 `from hyperade_adapter_codex import CodexAdapter`。无需安装依赖。

- 默认从 PATH 查找 `codex`，Windows 不搜索当前目录或相对路径。可用 `exe=` 和 `codex_home=` 指定二进制和子进程的数据目录。`health()` 不启动进程；`online` 表示发现了可用路径，`connected` 单独表示已握手的进程仍存活。
- 首次需要 RPC 时启动常驻 app-server。仅在启动参数被明确拒绝时用无特性参数的命令重试。连接一旦断开，后续独立请求可重连，但不会补发失败的写请求。提交时请带稳定的 `request_id`；在内存账本有效期内，同一个 ID 返回原回执或原错误。
- 工作区来自本地全局配置中的 `local-projects` 和已连接进程支持的 `project/list`；适配器不直接打开历史数据库。图片附件接受 Codex 的 `image`（`url`）和 `localImage`（`path`）格式。
- 审批应使用事件或详情返回的 `request_id`，不要使用原生 RPC ID。命令、文件审批接受 `accept`、`decline`、`cancel`；提问接受 `{"question-id":{"answers":["answer"]}}`。旧连接上的审批不会转发给新连接。
- 关闭时调用 `close()`。协议参考：[Codex App Server](https://learn.chatgpt.com/docs/app-server)。

主机协调器设置好上述 `PYTHONPATH` 后，从仓库根执行：

```sh
python -m unittest discover -s packages/adapters/codex/tests -v
```

测试使用进程内管道和伪服务器，不启动真正的 Codex CLI。
