# HyperADE Rules

## 红线
- 开源纯净: 本地优先、零遥测、`dependencies = []`；禁私人路径/主机代号/凭据/版权素材。
- 零入侵: 外部交互收口 `packages/adapters/`，仅公开 CLI/ACP/MCP/`stdin`/`git`；禁 `~/.claude`/`~/.codex`/`state_*.sqlite*`/`LD_PRELOAD`/`PATH` shim/`.git/hooks/`/`~/.gitconfig`。
- UI: 禁左侧彩色竖边/弧形色条。

## Spec
- Worktree: `git worktree` + `hyperade/<task-id>`；删前查 `git status --porcelain`，有改动拒删。
- 状态机/审批: 落盘自有目录(`IDLE->RUNNING->WAITING_APPROVAL->DONE/ABORTED`)；高危走审批单/MCP Tool，禁超时放行。
- 跨机交接: MCP 仅传版本化 JSON(`repo_ref`/`patch_sha256`/`done_items`/`next_step`)，导出脱敏、导入验 Schema+哈希；禁日志/env。
- 看板: 状态机只读投影，缺字段 `N/A`，断连不中断任务。

## 校验
- Python: `python -B -X utf8 scripts/run_all_tests.py`
- 合规: `python -B -S -X utf8 scripts/audit_compliance.py`
- Web: `npm --prefix packages/web-ui run build && node --test packages/web-ui/tests/*.test.mjs packages/drop-v2/ts/dropClient.test.mjs`
- Win: `dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release`

## 触发器
- `packages/adapters/` -> 读 `docs/adapter-guide.md`
- 协议/认证/网关 -> 读 `docs/architecture.md`
- `packages/web-ui/src/` -> `audit_compliance.py --check-bundle`
- `release.yml`/`package-win.ps1`/`installer.iss` -> 先确认
- `git push`/发版/删数据/改密钥 -> 先批准
