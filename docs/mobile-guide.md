# Connect your phone to HyperADE

[简体中文](mobile-guide.zh-CN.md) · [Project README](../README.md)

## Recommended: Cloudflare Tunnel + Access

Use an HTTPS hostname to reach HyperADE over 5G or Wi-Fi without installing another VPN on your phone. The desktop connector makes outbound connections to Cloudflare, so you do not open a public inbound port or forward a port on your router. You need a domain on Cloudflare, access to its Zero Trust dashboard, and a running HyperADE Hub in real mode.

The Tunnel forwards to a separate loopback-only listener (default `127.0.0.1:18091`). It is not the desktop Hub port. HyperADE checks the public hostname and validates the Access JWT with RS256, including the issuer, application audience, owner email, and token expiry. Local setup, browser tickets, and temporary ingress remain unavailable on that listener. The QR contains only `https://<hostname>/`. Access and Tunnel are opt-in Cloudflare services; mobile requests travel through Cloudflare.

HyperADE warms the Access signing keys in the background. It can reuse a previously fetched key for up to **24 hours from the last successful fetch**, only for network transport errors. This does not extend JWT lifetime and does not apply to HTTP or TLS errors, invalid keys, or unknown key IDs. The connector watchdog uses local readiness checks and can rotate egress paths after a crash, an interface change, or persistent loss of readiness. On Windows it tries up to four kinds of paths: preferred physical IPv4, alternate physical IPv4 if available, unbound with fixed edge endpoints, and unbound with DNS discovery. macOS and Linux use the two unbound options. Fixed edge endpoints are a best-effort fallback choice, not a guarantee of reachability on every network.

## Five steps

On the local desktop Hub, open **Settings → General & system** (`#settings/general`) → **Connect by QR code**. The same panel offers both access methods.

1. **Install `cloudflared` on the Hub computer** (2025.4.0 or newer for token-file support). Windows: `winget install --id Cloudflare.cloudflared -e`. macOS: `brew install cloudflared`. For Linux, see [Cloudflare downloads](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/). Then open **Scan to connect your phone → Cloudflare public access → Setup guide**. Click **Check again** in the guide or **Check cloudflared again** in the form below. The in-app tutorial also works without internet; the installer and Cloudflare setup require it.
2. **Create a managed Tunnel.** Under **Networks → Tunnels** in Zero Trust (also labeled **Networking → Tunnels**), create a Tunnel and copy its Token from the connector instructions. Add a **Public Hostname / Published application route**, for example `mobile.example.com`, with service `http://127.0.0.1:18091`. Use the same port here and in HyperADE. Keep the public Host header unchanged; do not override it to localhost. Do not run the connector install command shown in the dashboard: HyperADE starts and owns its own connector.
3. **Protect the hostname with Access.** Open **Access → Applications**, create a **Self-hosted** application for that exact hostname, and enable **One-Time PIN** for login. Set an **Allow** policy that includes only your email; do not set a Bypass rule. Copy the Team domain (such as `team.cloudflareaccess.com`) and the application's **AUD** tag. See [Cloudflare's self-hosted application guide](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/).
4. **Save and start on the Hub.** In **Cloudflare public access**, fill in the public hostname, isolated port, Tunnel Token, Access Team domain, AUD, and allowed email. Click **Save & start tunnel**. The Token stays in private local storage and is passed to the connector by file, not as a command-line argument. Leave the Token field blank later to keep the saved token. Wait for **Ready** before using the QR.
5. **Scan and sign in.** Scan the QR on your phone and enter the email code from Cloudflare Access. Then add HyperADE to the home screen:
   - **iPhone / iPad:** Open the site in Safari, tap **Share → Add to Home Screen**, turn on **Open as Web App** if shown, then tap **Add**. See [Apple's Safari instructions](https://support.apple.com/guide/iphone/iphea86e5236/ios).
   - **Android:** Open the site in Chrome. In its menu, choose **Install and create shortcut → Install** (or **Add to Home screen**, depending on the version). See [Chrome's Android instructions](https://support.google.com/chrome/answer/9658361?co=GENIE.Platform%3DAndroid).

   The installed shortcut may ask you to sign in again if its browser storage is separate or the Access session expires.

## Tailscale / private network fallback

If you do not want a published hostname, connect the Hub and phone to the same trusted Tailscale tailnet. On the Hub, open **Scan to connect your phone → Tailscale / private network**, click **Enable mobile access via Tailscale** if prompted, and scan the QR. Allow the phone to reach the reported Hub port in your tailnet rules. The phone needs Tailscale connected for this option. Public mobile access does not replace the Tailscale mesh used to pair and manage desktop nodes.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `cloudflared` is not found | Install it on the Hub computer, then click **Check cloudflared again**. Check `cloudflared --version` and update if it does not support token files. |
| Isolated port will not start | Do not use the primary Hub port (default `18089`). Choose an unused local port and update the Cloudflare route to match. Demo mode never starts the tunnel. |
| Connector stays in **Connecting** | Check that the Token is for the right Tunnel and that the Hub can reach Cloudflare over outbound TCP `7844`. A proxy or VPN on the Hub can affect these routes. Retry after the watchdog rotates paths. |
| 403, 401, or repeated login | Check the exact hostname and keep the public Host header. Check the Team domain, AUD, allowed email, and Hub clock. Complete the OTP flow in Safari or Chrome rather than a QR scanner's in-app browser. |
| Tunnel is ready but the page has a gateway error | Check that the Cloudflare route uses HTTP to `127.0.0.1` and the displayed isolated port. Readiness only confirms the connector's edge connection, not the route or Access policy. |
| No QR | Save the configuration and start the isolated listener. A QR is never shown for a disabled or unconfigured listener. |

Use **Stop tunnel** to disable and stop this connector without changing the primary Hub or Tailscale access.
