# 30 秒启动 HyperADE

使用本机 Python 3.10+ 从源码启动，无需 pip、Node.js 或 .NET。以下命令从仓库根目录运行。请先确认本机端口 `18089` 未被占用。

## LIVE DEMO：不启动真实代理

在第一个终端启动网关，保持它运行；在第二个终端用同一脚本打开浏览器。脚本会申请一次性登录票据，不必复制本机凭据。

**Windows PowerShell 5.1**

```powershell
# 第一个终端
.\examples\quickstart-single-node\start-demo.ps1
# 第二个终端
.\examples\quickstart-single-node\start-demo.ps1 -Open
```

**Linux / macOS**

```sh
# 第一个终端
sh examples/quickstart-single-node/start-demo.sh
# 第二个终端
sh examples/quickstart-single-node/start-demo.sh --open
```

访问地址是 `http://127.0.0.1:18089/`。演示启动时启用 `--demo`：代理响应、审批和 Drop 都是模拟，不连接真实节点或保存上传内容。留在演示模式即可，不必切换到真实节点。

## 真实本机模式

先在第一个终端按 Ctrl+C 停止演示，再运行：

```powershell
.\examples\quickstart-single-node\start-demo.ps1 -Local
# 第二个终端
.\examples\quickstart-single-node\start-demo.ps1 -Local -Open
```

```sh
sh examples/quickstart-single-node/start-demo.sh --local
# 第二个终端
sh examples/quickstart-single-node/start-demo.sh --local --open
```

真实模式不传 `--demo`，仍只监听回环地址，默认仅有本机节点。操作真实代理需要本机相应的 CLI 和账号；启动网关本身不需要它们。

已有 `packages/web-ui/dist/index.html` 时会加载完整界面。否则用内置页：可以体验 LIVE DEMO，也可以启动真实网关并访问 `/api/health`，但内置页不能操作真实代理。两种模式的示例状态与登录凭据分别放在 `data/quickstart/demo` 和 `data/quickstart/local`，不写入桌面壳的默认凭据目录。需要指定解释器时，在两个终端中都把 `HYPERADE_PYTHON` 设为本机 Python 的绝对路径。
