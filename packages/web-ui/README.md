# HyperADE Web UI · Wave 3C

同一份 Preact 界面适配桌面和手机：宽屏是侧栏，小于 768 px 改用底部导航。四个页面通过 `import()` 按需加载；默认打开指挥台，其他页面在首次访问时才下载。入口只负责状态栏、导航、共享状态与页面装载。

## 开发与构建

在协调端准备好 `package.json` 里的依赖后，从本目录跑 `npm run build`，先执行严格类型检查，再写入 `dist/`。`npm run dev` 可用于界面开发；联调时由 Hub 同源提供静态文件和 `/api/`，或者使用受控的同源开发代理。不要用跨域代理转发桌面凭据。首页清单供移动浏览器添加到主屏幕；不缓存私有会话，不提供离线代理操作。

## 外观与文件

- `obsidian`、`slate`、`daylight` 都是 CSS 渐变；默认节点徽标和代理图标是内联几何 SVG。壁纸和节点图标可从主题页上传 PNG、JPEG 或 WebP。
- 可选伙伴由网关静态提供 `/theme/sprites/<prefix>_<suffix>.webp`。`codex`、`agy-acp`、`claude-code` 分别映射为 `gpt`、`gemini`、`claude`；`idle` 使用 `smile`，`focus` 和 `happy` 保持不变。默认关闭，文件缺失时不显示，不打包任何伙伴图片。
- Drop v2 逐个文件以 8 MiB 或更小的分块发送，单文件最高 100 GiB，进度以服务端确认字节数为准。目录递归读取后在目标端按文件名平铺。取消停止客户端，并尽力清理已知会话；完成回执丢失时，以接收端为准。

## 网关联调

`src/api.ts` 是 HTTP 映射，`src/types.ts` 是客户端 wire 类型。以下是前端使用的映射；Drop 分块、回执和工件能力路径参考共享协议：

| 功能 | 当前客户端映射 |
| --- | --- |
| Mesh | `GET /api/mesh/state` 支持代理 ID 或含状态和能力的对象；`GET /api/mesh/discover` 提供配对目标；`POST /api/mesh/pair` 接收 `{tailscale_ip, port, code}`，未发现端口时使用 `18090`。 |
| Commander | `/api/nodes/{id}/agents/{adapter}` 下 `GET /health`、`/workspaces`、`/threads`、`/threads/{thread}`；`POST /turns`；在 `/threads/{thread}` 下 `POST /steer`、`/stop`、`/approve`。 |
| Drop 最近文件 | `GET /api/nodes/{id}/drop/recent` → `{files, truncated?}`；时间使用 Unix 秒。 |
| Theme | `POST /api/theme/upload` 直传图片原始字节；通过 `Content-Type`、`X-HyperADE-Filename`（URI 编码）、`X-HyperADE-Theme-Kind` 和可选 `X-HyperADE-Node-Id` 传元数据。返回 `theme` 时应用网关配置；仅返回 `url` 时更新当前界面，不再发一次写请求。独立主题配置的持久化仍取决于网关是否支持 `POST /api/theme`。 |
| LIVE DEMO | `POST /api/demo/toggle` 发送 `{enabled}`；随后重新读取 Mesh 状态。Hub 负责实际隔离，前端只重置界面、会话和事件连接。 |

SSE 使用 Hub 的全局递增事件序号，以 `/api/events?since=<seq>` 重连。`fetch` 仅向同源 API 发请求，使用同源凭据；可由可信桌面壳提供 `window.hyperadeRequestHeaders(method, path)`。原生 `EventSource`、图片与 iframe 不附加这个钩子的请求头，需由 Hub 提供同源浏览器会话。HTML 工件只在匹配节点的能力 URL 和 `sandbox="allow-scripts"`、`referrerpolicy="no-referrer"` 的 iframe 中加载；网关仍须原样发送工件读接口的 CSP 和其他安全响应头。
