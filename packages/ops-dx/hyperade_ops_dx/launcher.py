"""Start a local or tailnet HyperADE Hub and optionally open a browser."""

import argparse
import http.client
import ipaddress
import secrets
import sys
import webbrowser
from pathlib import Path
from threading import Event, Thread

DEFAULT_LISTEN = "127.0.0.1:18089"


def resolve_web_dist(explicit=None, *, repo_root=None) -> Path | None:
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[3]
    candidates = [Path(explicit)] if explicit is not None else []
    candidates.extend((root / "web-dist", root / "packages" / "web-ui" / "dist"))
    return next((path.absolute() for path in candidates if (path / "index.html").is_file()), None)


def _ip_literal(host):
    if not isinstance(host, str) or "%" in host:
        raise ValueError("Expected an unscoped IP literal")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        if ":" not in host:
            raise ValueError("Only an IPv6 address may use brackets")
    return ipaddress.ip_address(host)


def parse_listen(listen):
    host, sep, port = listen.rpartition(":")
    if not sep or not port.isascii() or not port.isdecimal() or len(port) > 5 or int(port) > 65535:
        raise ValueError("Expected --listen IP:port, with port in 0..65535")
    return str(_ip_literal(host)), int(port)


def _authority(ip, port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Expected port in 1..65535")
    return f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"


def build_ingress_url(host, port, *, scheme="http") -> str:
    from hyperade_qr import build_mobile_connect_url

    return build_mobile_connect_url(host, port, scheme=scheme)


def mint_loopback_ticket(host, port, token, *, timeout=2.0) -> str:
    from hyperade_loopback_auth import HEADER_TOKEN, checked, verify_peer

    ip = _ip_literal(host)
    if not ip.is_loopback:
        raise ValueError("Browser tickets may only be minted over loopback")
    authority = _authority(ip, port)
    conn = http.client.HTTPConnection(str(ip), port, timeout=timeout)
    try:
        verify_peer(conn, token, host=authority)  # Pins the proven socket; auto-reconnect is disabled.
        conn.request("POST", "/api/browser/ticket", headers={"Host": authority, HEADER_TOKEN: token})
        with conn.getresponse() as response:
            if (response.status != 200 or response.headers.get_all("Content-Length") != ["64"]
                    or response.headers.get_all("Transfer-Encoding") is not None or response.length != 64):
                raise ConnectionError(f"Browser ticket exchange failed (HTTP {response.status})")
            body = response.read(64)
            if len(body) != 64 or not response.isclosed():
                raise ConnectionError("Incomplete browser ticket response")
            return checked(body.decode("ascii"))
    finally:
        conn.close()


def _save_qr(path, svg):
    from hyperade_artifact_sandbox.policy import sensitive_segment
    from hyperade_drop.fs import Part
    from hyperade_drop.protocol import plain_segment

    path = Path(path).absolute()
    if not plain_segment(path.name) or sensitive_segment(path.name):
        raise ValueError("Use a plain, non-sensitive QR output filename")
    # Drop's non-overwriting publish pins the parent and refuses existing entries,
    # including links and Windows reparse points; no QR is written through them.
    part = Part(path.parent, ".hyperade-qr-" + secrets.token_hex(16) + ".tmp")
    try:
        part.write((svg + "\n").encode("utf-8"))
        part.commit(path.name)
    except BaseException:
        part.discard()
        raise
    finally:
        part.close()
    return str(path)


def run_up(args, *, open_browser=None, stop_event=None, out=None) -> dict:
    desktop = getattr(args, "parent_stdin", False)
    dist = args.web_dist if desktop else resolve_web_dist(args.web_dist)
    if not desktop and not args.demo and dist is None:
        raise RuntimeError("Web UI is not built. Run npm run build in packages/web-ui, pass --web-dist, or use --demo.")
    if not args.qr and (args.qr_host is not None or args.qr_svg is not None):
        raise ValueError("--qr-host and --qr-svg require --qr")

    from hyperade_hub_gateway.extensions import resolve_ext_dirs
    from hyperade_hub_gateway.gateway import Gateway
    from hyperade_hub_gateway.server import GatewayServer
    from hyperade_mesh_auth import is_allowed_ip
    from hyperade_qr import build_mobile_connect_url, mobile_connect_qr

    stop = stop_event if stop_event is not None else Event()
    out = out if out is not None else sys.stdout
    open_browser = open_browser if open_browser is not None else webbrowser.open
    dirs = getattr(args, "ext_dir", None)
    hub = Gateway(data_dir=args.data_dir, config=args.config, web_dist=dist, demo=args.demo,
                  ext_dirs=dirs if desktop else resolve_ext_dirs(dirs))
    server = worker = None
    warnings = []
    try:
        if desktop:
            from .updater import UpdateManager

            hub.updater = UpdateManager(hub.data)

            def watch_parent():
                try:
                    while sys.stdin.buffer.read(4096):
                        pass
                finally:
                    stop.set()

            Thread(target=watch_parent, daemon=True).start()
        host, port = parse_listen(args.listen or hub.registry["hub"].get("listen") or DEFAULT_LISTEN)
        bind = _ip_literal(host)
        loopback = bind.is_loopback
        base_url = build_mobile_connect_url(host, port or 1)  # Validate before binding, even with an ephemeral port.
        # Gateway stores its effective allowed_cidrs as ip_network objects.
        cidrs = tuple(map(str, hub.networks))
        if loopback and not is_allowed_ip(host, cidrs):
            cidr = f"{bind}/{bind.max_prefixlen}"
            raise RuntimeError(f"Loopback address {host} is denied by Hub ingress; add {cidr} to allowed_cidrs "
                               "or use an allowed loopback address.")
        if args.qr and loopback and not args.qr_host:
            raise ValueError("A loopback bind requires --qr-host with the intended phone ingress IP")
        qr_host = str(_ip_literal(args.qr_host or host)) if args.qr else None
        if qr_host is not None:
            build_mobile_connect_url(qr_host, port or 1)
        qr_address = qr_host if qr_host != host else None
        for label, address in (("Bind IP", host if not loopback else None), ("--qr-host", qr_address)):
            if address is not None and not is_allowed_ip(address, cidrs):
                warnings.append(f"{label} {address} is outside allowed_cidrs. Hub checks the client source IP: "
                                "direct clients from that disallowed network get 403 ingress_denied. "
                                "Explicitly configure allowed_cidrs for the intended client network.")

        server = GatewayServer((host, port), hub, isolated_token=args.isolated_token)
        if port == 0:
            base_url = build_mobile_connect_url(host, server.server_port)
        open_url = base_url
        qr_url = qr_svg = qr_svg_path = None
        if args.qr:
            title = build_mobile_connect_url(qr_host, server.server_port)
            qr = mobile_connect_qr(qr_host, server.server_port, light="white", title=title)
            qr_url, qr_svg = qr["url"], qr["svg"]
            if loopback:
                warnings.append("Hub is listening on loopback only. Remote phones cannot connect directly; "
                                "bind a Tailscale/LAN IP or use a reverse proxy.")
            elif qr_host != host:
                warnings.append("QR host differs from the listen IP; verify routing and the proxy's Host header.")
            if hub.ingress == "cloudflare-access":
                warnings.append("Remote clients require Cloudflare Access authentication.")
            warnings.append("A QR code does not verify phone reachability; check routing and Hub allowed_cidrs.")
            if args.qr_svg is not None:
                qr_svg_path = _save_qr(args.qr_svg, qr_svg)

        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        print(f"HyperADE Hub listening: {base_url}", file=out, flush=True)
        if qr_url:
            print(f"Phone QR: {qr_url}", file=out, flush=True)
        for warning in warnings:
            print(f"Warning: {warning}", file=out, flush=True)
        if qr_url:
            print(f"QR SVG: {qr_svg_path}" if qr_svg_path else qr_svg, file=out, flush=True)
        if args.open:
            if loopback:
                ticket = mint_loopback_ticket(host, server.server_port, server.token)
                open_url = build_mobile_connect_url(host, server.server_port, ticket)
            open_browser(open_url)
        while worker.is_alive() and not stop.wait(0.1):
            pass
    except KeyboardInterrupt:
        if worker is None or worker.ident is None:
            raise
    finally:
        try:
            if server is not None:
                try:
                    if worker is not None and worker.is_alive():
                        server.shutdown()
                        worker.join()
                finally:
                    server.server_close()
        finally:
            if not hub.closed.is_set():
                hub.close()
    return {"host": host, "port": server.server_port, "url": base_url, "open_url": open_url,
            "qr_url": qr_url, "qr_svg": qr_svg, "qr_svg_path": qr_svg_path, "warnings": warnings}


def main(argv=None) -> int:
    from hyperade_hub_gateway.paths import default_data_dir

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", help=f"IP:port (default: config or {DEFAULT_LISTEN}; 0 picks a free port)")
    parser.add_argument("--data-dir", default=str(default_data_dir()), help="Hub state (default: user-local hub-data)")
    parser.add_argument("--config")
    parser.add_argument("--web-dist")
    parser.add_argument("--ext-dir", action="append", help="Explicit extension directory or collection root")
    parser.add_argument("--parent-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--qr-host", help="IP encoded in the QR code")
    parser.add_argument("--qr-svg", help="Write a new SVG file at this path")
    for flag in ("demo", "isolated-token", "open", "qr"):
        parser.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    try:
        run_up(args)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
        print(f"hyperade up: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
