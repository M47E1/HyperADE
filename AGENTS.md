# HyperADE Rules

## 红线
- 纯净: 本地优先/零遥测/`dependencies = []`;禁私路径/代号/凭据/版权素材
- 零入侵: 收口 `packages/adapters/`,仅 CLI/ACP/MCP/`stdin`/`git`;禁 `~/.claude`/`~/.codex`/`state_*.sqlite*`/`LD_PRELOAD`/`PATH` shim/`.git/hooks/`/`~/.gitconfig`
- UI: 禁左侧彩色竖边/弧形色条

## Spec
- Worktree: `git worktree` + `hyperade/<task-id>`;删前 `git status --porcelain`,脏拒删
- 状态机/审批: 落盘(`IDLE->RUNNING->WAITING_APPROVAL->DONE/ABORTED`);高危审批/MCP,禁超时放行
- 交接: MCP 传 JSON(`repo_ref`/`patch_sha256`/`done_items`/`next_step`),脱敏验哈希;禁日志/env
- 看板: 只读投影,缺填 `N/A`,断连不中断

## 分工(2:1)
- 单总管开 2-3 `worktree` 并发派 Codex,验收合本地 `main`
- Codex(2/3): 后端/协议/落盘单测/`codex_review`;Gemini App MCP(1/3): 偏前端 UI/CSS/文案/审图/调研(总管/Codex 落盘)

## 校验
- `python -B -X utf8 scripts/run_all_tests.py`
- `python -B -S -X utf8 scripts/audit_compliance.py` (`web-ui/src` 加 `--check-bundle`)
- `npm --prefix packages/web-ui run build && node --test packages/web-ui/tests/*.test.mjs packages/drop-v2/ts/dropClient.test.mjs`
- `dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release`

## 触发器
- `packages/adapters/` -> `docs/adapter-guide.md`;协议/认证/网关 -> `docs/architecture.md`
- `release.yml`/`package-win.ps1`/`installer.iss` -> 先确认;`git push`/发版/删数据/改密钥 -> 先批准
