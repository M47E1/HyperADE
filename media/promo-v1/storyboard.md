# HyperADE · One row too many / 多出来的那一行

**72 秒 · 5 镜 · 16:9 · 1920 × 1080（1080p）· 30 fps**。主线：一份 CSV 的末行重复了。跟随同一条任务，从找窗口、给上下文到决定是否运行测试，最后看清谁改、谁复核。

**制作状态**：本分镜展示已合入 `main` 的 [Unreleased](../../CHANGELOG.md#unreleased) 功能。`v1.0.0` 仍待最终审批发布。影片尚未渲染，画面待最终候选构建逐镜核实；未核实的画面标注 **Preview / 功能预览**，不冒充实测。

制作两条语言轨：每版只读对应语言的旁白，按表中时间切换字幕，不把两种旁白串读。字幕居中放在底部安全区，避开输入框与审批按钮。用自制示例数据、几何徽标和明暗层次；不拍真实账号、路径、密钥或会话。

## 01 · 00:00–00:11 · 哪个窗口在等我？

| 时间 | 画面、镜头动作与 UI | English subtitles | 简体中文字幕 |
| --- | --- | --- | --- |
| 00:00–00:05 | 放大 CSV 末尾两行相同的 `item-42`。拉远，三个终端叠在一起，光标在窗口间来回找。 | One duplicate row. Three terminals. Which one needs me? | 末行重复了。三个终端，哪个在等我？ |
| 00:05–00:11 | 双击 Windows 单一启动入口 `HyperADEShell.exe`。窗口收拢为一张拓扑图。定格角标 `Lite ZIP target / 压缩包目标 < 2.5 MiB`。 | One launcher. No required Python packages. | 一个启动入口，核心无需第三方 Python 包。 |

**旁白 EN** — The last row appears twice. Before I even get to the bug, I'm hunting for the right terminal. Let's open HyperADE.

**旁白简中** — 导出表格，最后一行多了一份。还没开始查错，我先得找对终端。打开 HyperADE。

**节奏与声音**：三次短促切窗声，启动时停半拍，接入轻鼓点。单个可执行文件是启动入口，不把 Lite 拍成自包含二进制；它复用 Python 3.10+、.NET 8 Desktop 和 WebView2，核心可用 `python -S`。

## 02 · 00:11–00:27 · 把问题交给对的会话

| 时间 | 画面、镜头动作与 UI | English subtitles | 简体中文字幕 |
| --- | --- | --- | --- |
| 00:11–00:15 | 沿 Mesh 连线推进，掠过 SSH 主机和运行中的 WSL 发行版，切进目标会话的 Commander。 | Find the right session across machines. | 跨机器找到要继续的会话。 |
| 00:15–00:21 | 在支持附件的 `CommanderView` 拖入示例文件、粘贴局部图片。输入 `@` 选中 `@export.py`，另起一行展开 `/review`。 | Drop a file, paste an image, pick a review template. | 拖入文件，粘贴图片，选用复核模板。 |
| 00:21–00:27 | 在本机用已配置的 BYO STT 补一句“仅末行重复”，确认转写后发送。时间切至回复完成，点 **Second Look**，停在复核目标选择页。 | Dictate the clue. Get a second opinion. | 说出线索，再请一位 Agent 复核。 |

**旁白 EN** — I pick the session, attach the example and point to the export code. I dictate one clue: only the last row repeats. Then I ask another agent to check the answer.

**旁白简中** — 选中会话，附上样例，用文件名指到导出代码。再口述一条线索：只有最后一行重复。等它答完，换一位 Agent 复核。

**节奏与声音**：跟着鼓点依次落下附件和 `@file` 路径建议。斜杠模板展开时轻响，口述段压低配乐。拖拽上传和图片粘贴是已有能力；不把提供给转写服务的音频标成离线处理。

## 03 · 00:27–00:40 · 通知不是同意

| 时间 | 画面、镜头动作与 UI | English subtitles | 简体中文字幕 |
| --- | --- | --- | --- |
| 00:27–00:31 | 手机 PWA 收到可选 Web Push。点通知进入「等你决定」，画面并列适配器提问和外部 MCP 审批。 | One inbox for questions and approvals. | 提问和审批，都在「等你决定」。 |
| 00:31–00:35 | 推近外部工具的“运行导出测试？”请求。先读范围，再明确回应；不让通知本身触发操作。 | A notification is not permission. | 收到提醒，不等于已经批准。 |
| 00:35–00:40 | 硬切回本机桌面。点击 Commander 的终端按钮才加载抽屉，手动运行示例测试，定格两条相同的末行。 | Open a terminal on the local desktop. | 回到本机桌面，按需打开终端。 |

**旁白 EN** — My phone tells me a tool wants to run the test. I decide in the inbox. Back at my desk, I can reproduce the duplicate.

**旁白简中** — 手机提醒我，外部工具想跑测试。要不要运行，由我在收件箱决定。回到桌面，我在本机终端复现了重复行。

**节奏与声音**：通知只响一次，审批前留白一拍，键盘声接下一镜。小字提示 `RFC 8291 Web Push · hyperade[crypto]`；终端为懒加载的本机 ConPTY / PTY，不在手机展示远程 Shell。

## 04 · 00:40–01:00 · 分工，还是各自想一遍？

| 时间 | 画面、镜头动作与 UI | English subtitles | 简体中文字幕 |
| --- | --- | --- | --- |
| 00:40–00:45 | 任务室 A 选 `divide`。在同一 Git 仓库设置两个非只读席位，并排展示两个 `git worktree`；镜头从修复席移到复核席。 | Two separate worktrees in this example. | 本例两席使用独立工作树。 |
| 00:45–00:50 | SVG 地图上，复核席通过 Room MCP 问“空表呢？”。沿问答箭头往返一次，示意图标出每条用户根消息的 20 次提问预算与多跳等待环拦截。 | Ask a teammate. Stop circular waits. | 席位轻量互问，拦住循环等待。 |
| 00:50–00:55 | 切到 `independent` 任务室 B，提出同一问题，不用 `@` 指定席位。盲答收集时不展示互问连线或对方答案，合成阶段才汇总。 | Or collect independent answers before combining them. | 也可以先独立盲答，再合成结论。 |
| 00:55–01:00 | 回 A，展开 Chronicle 的一组里程碑。转场到定时与 Webhook 规则，最后匹配剪辑到只剩一行的 `item-42`，不显示自动合并。 | Trace the review. Schedule the next check. | 回看复核经过，安排下次检查。 |

**拍摄说明**：Git 仓库中的非只读席位使用独立工作树；只读席位及符合条件的本机非 Git 工作区可沿用原工作区。

**旁白 EN** — One agent fixes the export. Another checks it and asks, “What about an empty file?” For a fresh take, I can collect answers independently. The timeline shows how we got here. A schedule or webhook can start the next check.

**旁白简中** — 一位改导出逻辑，另一位复核，顺手追问：“空表呢？”想听独立意见，就先盲答再汇总。沿着时间线能看清复核经过。下次检查，可以定时触发，也可以交给 Webhook。

**节奏与声音**：左右声道各落一声代表问与答，盲答阶段抽掉应答音。Chronicle 按 5 分钟分组，结束超过 30 分钟的组默认折叠。用展开动作带回主旋律。

## 05 · 01:00–01:12 · 零入侵，邀你实测

| 时间 | 画面、镜头动作与 UI | English subtitles | 简体中文字幕 |
| --- | --- | --- | --- |
| 01:00–01:04 | 从修正后的 CSV 拉远，原 CLI 仍在。叠加简图：适配器经公开接口连接，不写第三方 CLI 配置。 | Keep your CLI and its settings. | 继续用原来的 CLI，不改它的配置。 |
| 01:04–01:08 | Mesh 连线旁标 `LAN AEAD v2 · hyperade[crypto]`，说明这项可选依赖在局域网直连时两端都需要。切至模块目录，显示按需安装、默认关闭。 | LAN requires AEAD v2. 11 optional modules. | 局域网直连须加密，11 个官方模块按需安装。 |
| 01:08–01:12 | 静止片尾：**HyperADE · Open source / 开源**、`github.com/M47E1/HyperADE` 和 **Adapter live test / 适配器实测**。 | Try your CLI. Share a redacted test report. | 用你的 CLI 跑一遍，分享脱敏实测结果。 |

**旁白 EN** — Your CLI settings stay yours. Choose the modules you need. Try HyperADE with your own CLI and tell us what worked, or what didn't.

**旁白简中** — 不改你的 CLI 配置，模块也由你挑。欢迎试用开源的 HyperADE，把跑通的步骤，或卡住的那一步，告诉我们。

**节奏与声音**：回收开场的三次切窗声，合成一声轻响。片尾留足四秒读仓库地址，最后一秒淡出。

## 后续可选 Remotion 渲染说明

本次仅交付分镜、字幕与旁白文案。后续如获批准，可在 `media/` 下单独制作 Remotion 工程，按表中时间换算帧区间（起帧含、止帧不含），分别校对英、中配音和字幕。先核验候选构建与[社区实测表单](../../.github/ISSUE_TEMPLATE/adapter-live-test.yml)，再录入画面；只用可分发的配乐与素材。`media/` 不随便携包分发。

项目源码 MIT，`-commercial` 构建排除非商用立绘并保留第三方声明。MIT-licensed source; the `-commercial` build excludes non-commercial portraits and retains third-party notices. See [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md).
