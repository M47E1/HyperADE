# HyperADE Rules

## 红线
- 纯净: 零遥测/`dependencies = []`;禁私路径/代号/凭据/版权
- 零入侵: 收口 `packages/adapters/`,仅 CLI/ACP/MCP/`stdin`/`git`;禁写 `~/.claude`/`~/.codex` 及读 auth/`state_*.sqlite*`(见`audit_compliance`);禁 `LD_PRELOAD`/`PATH` shim/`.git/hooks/`/`~/.gitconfig`
- UI: 禁左侧竖边/弧形色条

## Spec
- Worktree: `git worktree`+`hyperade/<task-id>`;删前 `git status --porcelain`,脏拒删
- 状态机: 落盘(`IDLE->RUNNING->WAITING_APPROVAL->DONE/ABORTED`);高危审批/MCP禁超时放行
- 交接: MCP传JSON(`repo_ref`/`patch_sha256`/`done_items`/`next_step`),脱敏验哈希,禁日志/env
- 看板: 只读投影,缺 `N/A`,断连不断

## 分工(2:1 省AGY)
- AGY薄总管极省Token:少思考/不写代码/不读大文件,重活外包;2-3 `worktree`并发Codex;传增量diff禁贴原文;验收合`main`
- Codex(2/3):后端/协议/落盘单测/`codex_review`;Gemini MCP(1/3):前端/规划/文案/审图/调研(总管/Codex落盘)

## 校验
- `python -B -X utf8 scripts/run_all_tests.py`
- `python -B -S -X utf8 scripts/audit_compliance.py` (`--check-bundle`)
- `npm --prefix packages/web-ui run build && node --test packages/web-ui/tests/*.test.mjs packages/drop-v2/ts/dropClient.test.mjs`
- `dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release`

## 触发器
- `adapters/`->`docs/adapter-guide.md`;协议/网关->`docs/architecture.md`
- `release.yml`/`package-win.ps1`/`installer.iss`->先确认;`git push`/发版/删数据/改密钥->先批准
