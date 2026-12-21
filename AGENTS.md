# HyperADE Rules

## 红线
- 纯净: 零遥测/`dependencies = []`;禁私路径/代号/凭据/版权
- 零入侵: 收口 `packages/adapters/`,仅 CLI/ACP/MCP/`stdin`/`git`;禁写 `~/.claude`/`~/.codex` 及读 auth/`state_*.sqlite*`(见`audit_compliance`);禁 `LD_PRELOAD`/`PATH` shim/`.git/hooks/`/`~/.gitconfig`
- UI: 禁左侧竖边/弧形色条;右上角3颗v8斜菱形主题色块与右下角版本号永久常驻;顶栏常态仅「🔍开始+3色块+⚙」禁嵌套下拉
- 边界: 零依赖 stdlib 下不追本机同权限微秒级 TOCTOU; 脱敏优先句柄/结构隔离, 禁为极端编码手写 NFA 或无界回溯正则; 跨端规则单源权威; 连 2 轮返工未收敛禁第 3 轮补丁(只准重构不变量/改契约或豁免)

## Spec
- Worktree: `git worktree`+`hyperade/<task-id>`;删前 `git status --porcelain`,默认脏拒删;`force=True` 强删等高危操作仅限本机桌面所有者明确批准
- 状态机: 落盘(`IDLE->RUNNING->WAITING_APPROVAL->DONE/ABORTED`);高危审批/MCP禁超时放行
- 交接: MCP传JSON(`repo_ref`/`patch_sha256`/`done_items`/`next_step`),脱敏验哈希,禁日志/env
- 看板: 只读投影,缺 `N/A`,断连不断

## 分工(临时模式:GPT暂不可用)
- L0/L1主线程仅调度:冻结契约/切分worktree/不亲自堆业务代码/传增量diff/跑最终门禁并合`main`
- Neon Medium/High子线程执行:暂停`codex-bridge`;常规微修/样式/单测派`Neon Medium`,多文件核心/协议安全/独立只读审查派`Neon High`,子线程直接在自身worktree落盘编码与自测
- 终审裁决:总管结合独立`Neon High`只读审查+真Chrome CDP核验后合并决策

## 校验
- `python -B -X utf8 scripts/run_all_tests.py`
- `npm --prefix packages/web-ui run build` 后 `node --test packages/web-ui/tests/*.test.mjs packages/drop-v2/ts/dropClient.test.mjs`
- `python -B -S -X utf8 scripts/audit_compliance.py` (构建后加 `--check-bundle`)
- 模块: `python -B -S -X utf8 scripts/build_modules.py --check`
- `dotnet build packages/desktop-shell-win/HyperADEShell.csproj -c Release`

## 触发器
- `adapters/`->`docs/adapter-guide.md`;协议/网关->`docs/architecture.md`
- 修改/执行 `release.yml`/`package-win.ps1`/`installer.iss`->先确认(只读核验/测试免确认);`git push`/发版/删数据/改密钥->先批准
