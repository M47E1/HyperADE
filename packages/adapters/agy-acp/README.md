# Antigravity ACP 适配器

Python 3.10+，没有第三方 pip 依赖。把本目录及 `packages/adapters/base`、`packages/adapters/acp`、`packages/protocol`、`packages/drop-v2`、`packages/ops-dx` 加入 `PYTHONPATH`，再导入 `from hyperade_adapter_agy_acp import AgyAcpAdapter`。无需安装依赖。

- 默认从 PATH 查找 `agy`。可指定 `exe=`、`app_data_dir=`、`brain_dir=` 和 `workspace_roots=`；也可用 `AGY_WORKSPACE_ROOTS` 配置工作区（Windows 用分号，macOS 和 Linux 用冒号）。没有配置时使用当前目录。应用数据目录默认是 `~/.gemini/antigravity`，历史目录默认是其下的 `brain`。
- `health()`、工作区和历史读取不启动 ACP。历史只读本地 transcript，跳过未写完的行，并拒绝链接、重解析点和不安全的路径。磁盘会话的历史不包含可靠工作区时，续聊可显式指定 `workspace_id`，否则使用默认工作区。
- 默认保留 CLI 的权限检查；仅获准的集成可在受信任的工作区显式传入 `skip_permissions=True`。默认将 ACP 权限请求转为人工审批事件，不代理客户端文件系统或终端。上游要求登录时返回 `503 auth_required`，与 Hub 的会话过期分开。
- 提交返回的是接收回执，实际结果看终止事件。停止发送 ACP `session/cancel` 通知，等原 prompt 的终止回执确认；steer 等原轮取消后在同一会话重发。附件使用 ACP 内容块；模型和推理强度只在会话声明对应选项时可指定。
- 断线后只为新请求建连接；已有会话可重新加载，但不自动补发旧 prompt。重试查询同一提交时使用相同的 `request_id`。使用完调用 `close()`。协议参考：[ACP v1 Prompt Turn](https://agentclientprotocol.com/protocol/v1/prompt-turn)。

主机协调器设置好上述 `PYTHONPATH` 后，从仓库根执行：

```sh
python -m unittest discover -s packages/adapters/agy-acp/tests -v
```

测试使用进程内管道和伪服务器，不启动真正的 Antigravity CLI。
