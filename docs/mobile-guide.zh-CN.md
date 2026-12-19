# 用手机连接 HyperADE

[English](mobile-guide.md) · [项目首页](../README.zh-CN.md)

## 推荐：Cloudflare Tunnel + Access

手机通过 HTTPS 域名访问 HyperADE，5G 和 Wi-Fi 都能用，不需要额外安装或切换手机 VPN。桌面端的连接器主动连 Cloudflare，不用开放公网入站端口，也不用设置路由器端口转发。准备一个由 Cloudflare 管理的域名、可操作的 Zero Trust 控制台，以及一台运行在真实模式的 HyperADE Hub。

Tunnel 只转发到独立的本机回环监听（默认 `127.0.0.1:18091`），不会转发到桌面主端口。HyperADE 检查公网域名，并用 RS256 验证 Access JWT 的签名、签发方、应用 AUD、允许邮箱和有效期。这个入口不提供本机设置、浏览器票据或临时接入。二维码只有 `https://<hostname>/`。Tunnel 与 Access 都是自选的 Cloudflare 服务；手机请求会经过 Cloudflare。

HyperADE 会异步预取 Access 公钥。**仅在网络传输出错时**，才可能复用距上次成功取钥不超过 **24 小时**的旧公钥；不会延长 JWT 本身的有效期，也不会对 HTTP 或 TLS 错误、无效密钥、未知密钥 ID 放宽校验。连接器崩溃、物理网卡地址变化或持续不就绪时，守护程序会切换出站路径。Windows 最多四级：首选物理 IPv4、其他可用物理 IPv4、不绑网卡直连固定端点、不绑网卡由 DNS 发现。macOS、Linux 只使用后两级。固定端点是尽力尝试，不保证每个网络都能到达。

## 五步设置

在本机桌面 Hub 的**设置 → 常规与系统**（`#settings/general`）点**手机扫码接入**。两种接入方式都在这个面板里。

1. **在 Hub 电脑安装 `cloudflared`**（至少 2025.4.0，支持令牌文件）。Windows：`winget install --id Cloudflare.cloudflared -e`；macOS：`brew install cloudflared`；Linux 参阅 [Cloudflare 下载页](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/)。然后打开**手机扫码接入 → Cloudflare 公网入口 → 配置教程**，点**重新检测 cloudflared**。应用内教程可以离线阅读；安装和 Cloudflare 配置需要联网。
2. **创建托管 Tunnel。** 在 Zero Trust 的 **Networks → Tunnels**（也可能显示为 **Networking → Tunnels**）创建 Tunnel，从连接器指引复制 Token。添加 **Public Hostname / Published application route**，例如 `mobile.example.com`，服务指向 `http://127.0.0.1:18091`。Cloudflare 和 HyperADE 填同一个隔离端口；保留原公网 Host，不要改成 localhost。无需执行控制台的连接器安装命令，HyperADE 会启动并管理自己的连接器。
3. **用 Access 保护域名。** 在 **Access → Applications** 为同一个域名建 **Self-hosted** 应用，登录方式启用 **One-Time PIN**，在 **Allow** 策略里只允许自己的邮箱，不设 Bypass。复制 Team 域名（例如 `team.cloudflareaccess.com`）和应用的 **AUD** 标签。可参考 [Cloudflare 自托管应用指南](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)。
4. **在 Hub 保存并启动。** 在 **Cloudflare 公网入口**填好公网域名、隔离端口、Tunnel Token、Access Team 域名、AUD 和允许邮箱，点**保存并启动隧道**。Token 只保存在本机私有文件里，不作为进程命令行参数传递。以后编辑时，Token 留空就保留原值。看到**已就绪**再扫码。
5. **用手机扫码并登录。** 用邮箱验证码完成 Cloudflare Access 登录，然后添加到主屏幕：
   - **iPhone / iPad：**用 Safari 打开，点**分享 → 添加到主屏幕**，如看到**作为网页 App 打开**则开启，再点**添加**。参见 [Apple 的 Safari 指南](https://support.apple.com/zh-cn/guide/iphone/iphea86e5236/ios)。
   - **Android：**用 Chrome 打开，在菜单选择**安装并创建快捷方式 → 安装**；有些版本显示为**添加到主屏幕**。参见 [Chrome 的 Android 指南](https://support.google.com/chrome/answer/9658361?co=GENIE.Platform%3DAndroid&hl=zh-Hans)。

   如果主屏幕应用使用独立的浏览器存储，或 Access 会话过期，再次打开时可能需要重新登录。

## 备选：Tailscale / 纯内网

不想发布公网域名，就让 Hub 电脑和手机都连同一个受信任的 Tailscale 私网。在 Hub 的**手机扫码接入 → Tailscale / 纯内网**一键开启手机私网接入，再扫码。私网访问规则要允许这台手机访问页面显示的 Hub 端口；使用时手机须连着 Tailscale。公网手机入口不会取代电脑配对和跨节点管理使用的 Tailscale 私网。

## 常见问题

| 现象 | 怎么查 |
| --- | --- |
| 找不到 `cloudflared` | 确认把它装在 Hub 电脑，点**重新检测 cloudflared**。可用 `cloudflared --version` 确认版本，旧版不支持令牌文件时先升级。 |
| 隔离端口启动失败 | 不要填主网关端口（默认 `18089`）。换用空闲的本机端口，并同步改 Cloudflare 路由。示范模式不启动隧道。 |
| 一直显示**连接中** | 确认 Token 属于当前 Tunnel，并检查 Hub 能否通过 TCP `7844` 出站连 Cloudflare。Hub 的代理或 VPN 会影响路线，等守护程序切换后再试。 |
| 403、401 或反复登录 | 确认公网域名一致、没有覆盖 Host；检查 Team 域名、AUD、允许邮箱、Hub 时钟。建议在 Safari 或 Chrome 完成验证码登录，而不是扫码工具内置浏览器。 |
| 隧道已就绪，网页仍报网关错误 | 确认 Cloudflare 路由使用 HTTP，地址是 `127.0.0.1` 和页面显示的隔离端口。已就绪只表示连接器连上 Cloudflare，不代表站点路由或 Access 策略正确。 |
| 没有二维码 | 请保存配置并启动隔离监听。关闭或未配置时不会生成二维码。 |

点**停止隧道**会关闭并停用此连接器，不影响主 Hub 或 Tailscale 私网入口。
