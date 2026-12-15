# HyperADE Web UI (v0.3.5)

同一份 Preact 界面适配桌面和手机：宽屏（`> 890px`）采用顶栏三栏战情室拓扑与平铺工作区，`≤ 890px` 切换为底部导航（中央突出切角「总指挥」入口）。主要页面与扩展面板全部通过 `import()` 懒加载，默认首页为「多机拓扑图」（`#topology`，保留 `#mesh` 兼容别名），桌面/云状/手机首屏 gzip 体积均控制在 `< 60 KiB`。

## 开发与构建

- 标准构建：`npm run build`（含可选的 28 张社区开源立绘 `public/theme/sprites/`，仅限非商业使用，见根目录 `THIRD_PARTY_NOTICES.md`）。
- 商用零立绘构建：`npm run build:commercial`（剔除所有非商立绘，输出纯几何图标与 MIT 代码）。
- 联调时由 Hub 同源提供静态文件与 `/api/`，或使用受控同源开发代理；不要用跨域代理转发桌面凭据。

## 外观、立绘与插件槽

- 内置三套斜切战情室预设：`dark`（暗夜紫粉）、`light`（奶油浅粉）、`geek`（冰蓝极客），均支持分主题上传本地壁纸（`wallpaper_dark`/`wallpaper_light`/`wallpaper_geek`）与节点自定义图标（PNG / JPEG / WebP / SVG）。
- 标准构建默认展示社区开源立绘（可在主题页随时关闭）；商用构建或图片缺失时自动降级为内联几何徽标。
- Extension API v1 支持 4 类插槽：`nav_tab`（含 `short_label` 与 `badge_endpoint` 未读角标）、`topology_header_widget`、`topology_node_card`（`before_agents` / `after_agents`）、`patch_bay_item`，并提供命名空间 PCB 连线注册与布局/徽标刷新通知；零插件时零额外运行时开销。

## 网关联调（v0.3.5）

`src/api.ts` 维护全量 HTTP 映射，`src/types.ts` 维护客户端契约：

| 功能 | 当前客户端映射 |
| --- | --- |
| Mesh 与扩展 | `GET /api/mesh/state`、`GET /api/mesh/discover`、`POST /api/mesh/pair`、`POST /api/mesh/unpair`；`GET /api/extensions`、`GET/POST /api/ext/{id}/*`、`/api/nodes/{node}/ext/{id}/*`。 |
| Commander | `/api/nodes/{id}/agents/{adapter}` 下 `GET /health`、`/workspaces`、`/threads`、`/threads/{thread}`；`POST /turns`、`/steer`、`/stop`、`/approve`。 |
| 只读 Git Diff | `GET /api/nodes/{id}/agents/{adapter}/git/summary?workspace_id=...`、`GET .../git/diff?workspace_id=...&scope=...`（懒加载 `GitDiffModal`）。 |
| Drop v2 & 交接 | 分块流式上传（最高 100 GiB，8 MiB 分块）、`GET /api/nodes/{id}/drop/recent`、`POST /api/drop/handoff`（同机直转或跨机中继至 Commander 媒体附件，上限 25 MiB）。 |
| 多渠道推送通知 | `GET/POST /api/notify/config`、`POST /api/notify/test`（飞书/钉钉/企微/Telegram/Bark/ntfy/Webhook；GET 自动脱敏；Demo 下禁写/禁测）。 |
| 移动端扫码接入 | `GET /api/onboarding/qr`（懒加载 `QrModal`，用 `<img src="data:image/svg+xml;charset=utf-8,...">` 渲染，绝不包含回环票据）。 |
| Theme & Demo | `GET/POST /api/theme`、`POST /api/theme/upload`；`POST /api/demo/toggle`。 |

SSE 初连和断线恢复从 `/api/events` 建立同源流并识别心跳注释；HTML/图片产物仅在严格 CSP 与 `sandbox="allow-scripts"` 的能力 URL 中预览。
