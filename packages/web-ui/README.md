# HyperADE Web UI (v1.2.0)

同一份 Preact 界面适配桌面和手机，仅维护简体中文（`zh-CN`）和英语（`en`）。主要页面与扩展面板通过 `import()` 懒加载，默认首页为「多机拓扑图」（`#topology`，保留 `#mesh` 兼容别名）。`scripts/audit_compliance.py --check-bundle` 校验桌面、云状和手机布局的首屏 JS + CSS 的 gzip 体积：软目标为 `< 60 KiB`（61,440 B，未达标仅告警），发布硬门槛为 `< 75 KiB`（76,800 B，未达标阻断发布）。

macOS 和 Linux 当前提供 CLI + PWA，原生桌面壳推迟到 v1.1，欢迎社区贡献。手机接入入口：本机桌面「设置 → 常规与系统」（`#settings/general`）→「手机扫码接入」。

Web Push 需要在 Hub 端运行 `hyperade crypto enable`。`HyperADEShell.exe`、`install.sh` 和 Homebrew 启动器以及 `hyperade up`、`hyperade hub` 均支持该私有虚拟环境，详见 [2026-12-20 升级说明](../../CHANGELOG.md#101--2026-12-20)。

## 开发与构建

- 标准构建：`npm run build`（含可选的 28 张社区开源立绘 `public/theme/sprites/`，仅限非商业使用，见根目录 `THIRD_PARTY_NOTICES.md`）。
- 商用零立绘构建：`npm run build:commercial`（剔除所有非商立绘，输出纯几何图标与 MIT 代码）。
- 联调时由 Hub 同源提供静态文件与 `/api/`，或使用受控同源开发代理；不要用跨域代理转发桌面凭据。

## 外观、立绘与插件槽

- 内置三套斜切战情室预设：`dark`（暗夜紫粉）、`light`（奶油浅粉）、`geek`（冰蓝极客），均支持分主题上传本地壁纸（`wallpaper_dark`/`wallpaper_light`/`wallpaper_geek`）与节点自定义图标（PNG / JPEG / WebP / SVG）。
- 标准构建默认展示社区开源立绘（可在主题页随时关闭）；商用构建或图片缺失时自动降级为内联几何徽标。
- [Extension API v1.2](../../docs/extension-agent-guide.md) 支持 6 类插槽：`nav_tab`、`topology_header_widget`、`topology_node_card`、`patch_bay_item`、`commander_hero_widget` 和 `fleet_compute_card`。

## 网关联调

以下列出部分 HTTP 接口，客户端契约见 `src/types.ts`：

| 功能 | 当前客户端映射 |
| --- | --- |
| Mesh 与扩展 | `GET /api/mesh/state`、`GET /api/mesh/discover`、`POST /api/mesh/pair`、`POST /api/mesh/unpair`；`GET /api/extensions`、`GET/POST /api/ext/{id}/*`、`/api/nodes/{node}/ext/{id}/*`。 |
| Commander | `/api/nodes/{id}/agents/{adapter}` 下 `GET /health`、`/workspaces`、`/threads`、`/threads/{thread}`；`POST /turns`、`/steer`、`/stop`、`/approve`。 |
| Git Diff | `GET /api/nodes/{id}/agents/{adapter}/git/summary?workspace_id=...`、`GET .../git/diff?workspace_id=...&scope=...`。Git 写操作仅限本机桌面主回环入口。 |
| Drop v2 & 交接 | 分块流式上传（最高 100 GiB，8 MiB 分块）、`GET /api/nodes/{id}/drop/recent`、`POST /api/drop/handoff`（同机直转或跨机中继至 Commander 媒体附件，上限 25 MiB）。 |
| 多渠道推送通知 | `GET/POST /api/notify/config`、`POST /api/notify/test`（飞书/钉钉/企微/Telegram/Bark/ntfy/Webhook；GET 自动脱敏；Demo 下禁写/禁测）。 |
| 移动端扫码接入 | `GET /api/onboarding/qr`（懒加载 `QrModal`，用 `<img src="data:image/svg+xml;charset=utf-8,...">` 渲染，绝不包含回环票据）。 |
| Theme & Demo | `GET/POST /api/theme`、`POST /api/theme/upload`；`POST /api/demo/toggle`。 |

SSE 初连和断线恢复从 `/api/events` 建立同源流并识别心跳注释；HTML/图片产物仅在严格 CSP 与 `sandbox="allow-scripts"` 的能力 URL 中预览。
