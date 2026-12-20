# HyperADE Rules

## 红线
- 纯净: 零遥测/`dependencies = []`;禁私路径/代号/凭据/版权
- 零入侵: 收口 `packages/adapters/`,仅 CLI/ACP/MCP/`stdin`/`git`;禁写 `~/.claude`/`~/.codex` 及读 auth/`state_*.sqlite*`(见`audit_compliance`);禁 `LD_PRELOAD`/`PATH` shim/`.git/hooks/`/`~/.gitconfig`
- UI: 禁左侧竖边/弧形色条
- 边界: 零依赖 stdlib 下不追本机同权限微秒级 TOCTOU; 脱敏优先句柄/结构隔离, 禁为极端编码手写 NFA 或无界回溯正则; 跨端规则单源权威; 连 2 轮返工未收敛禁第 3 轮补丁(只准重构不变量/改契约或豁免)

## Spec
- Worktree: `git worktree`+`hyperade/<task-id>`;删前 `git status --porcelain`,默认脏拒删;`force=True` 强删等高危操作仅限本机桌面所有者明确批准
- 状态机: 落盘(`IDLE->RUNNING->WAITING_APPROVAL->DONE/ABORTED`);高危审批/MCP禁超时放行
- 交接: MCP传JSON(`repo_ref`/`patch_sha256`/`done_items`/`next_step`),脱敏验哈希,禁日志/env
- 看板: 只读投影,缺 `N/A`,断连不断

## 分工(2:1 省AGY)
- AGY仅调度:少思考/不写代码/不读大文件,传增量diff,按裁决合`main`
- Codex执行:编码/单测/校验/`codex_review`/落盘
- Gemini MCP裁决:最终验收/代码优化精简/合并决策,兼前端/规划/文案/审图/调研

## 校验
- `python -B -X utf8 scripts/run_all_tests.py`
- `npm --prefix packages/web-ui run build` 后 `node --test packages/web-ui/tests/*.test.mjs packages/drop-v2/ts/dropClient.test.mjs`
- `python -B -S -X utf8 scripts/audit_compliance.py` (构建后加 `--check-bundle`)
- 模块: `python -B -S -X utf8 scripts/build_modules.py --check`
- `dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release`

## 触发器
- `adapters/`->`docs/adapter-guide.md`;协议/网关->`docs/architecture.md`
- 修改/执行 `release.yml`/`package-win.ps1`/`installer.iss`->先确认(只读核验/测试免确认);`git push`/发版/删数据/改密钥->先批准
