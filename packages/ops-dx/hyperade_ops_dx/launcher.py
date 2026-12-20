"""Start a local or tailnet HyperADE Hub and optionally open a browser."""

import argparse
import http.client
import ipaddress
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import webbrowser
from html.parser import HTMLParser
from pathlib import Path
from threading import Event, Thread
from urllib.parse import unquote

DEFAULT_LISTEN = "127.0.0.1:18089"


class _EntryScripts(HTMLParser):
    CDATA_CONTENT_ELEMENTS = HTMLParser.CDATA_CONTENT_ELEMENTS + ("noscript",)

    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        if tag != "script":
            return
        src = (dict(attrs).get("src") or "").strip()
        if not src or src.lower().startswith(("http:", "https:", "data:", "blob:", "//")):
            return
        self.paths.append(unquote(src.split("?", 1)[0].split("#", 1)[0]).lstrip("/"))


def _entry_scripts(data):
    if len(data) > 8 << 20:
        raise ValueError("Invalid index.html")
    parser = _EntryScripts()
    parser.feed(data.decode("utf-8"))
    parser.close()
    return dict.fromkeys(parser.paths)


def _entry_path(name):
    relative = Path(name)
    if relative.anchor or ":" in name or "\\" in name or ".." in relative.parts or name.endswith("/"):
        raise ValueError("Unsafe entry path")
    return relative


def web_cache_error(cache):
    """Validate what the Hub can actually serve, not just the files on disk."""
    if error := cache.validation_error:
        return error
    # AssetCache stops at either limit, even if index.html was admitted first.
    size = sum(len(raw) + len(zipped or b"") for raw, zipped, *_ in cache.files.values())
    if len(cache.files) >= 8192 or size >= 64 << 20:
        return "Web UI asset cache budget exhausted. Use a smaller bundle."
    try:
        for name in _entry_scripts(cache.files["/index.html"][0]):
            entry = cache.files.get("/" + _entry_path(name).as_posix())
            if not entry or not entry[0]:
                return "Missing or unsafe Web UI entry script. Check the asset cache budget and rebuild."
    except (ValueError, AssertionError):
        return "Invalid /index.html. Rebuild the Web UI."
    return None


def validate_web_dist(dist) -> list[str]:
    """Check local entry scripts without executing HTML or following links."""
    from hyperade_drop.fs import Directory

    missing = []
    try:
        root = Path(dist).absolute()
        # Inspect the supplied chain before any expansion (including Windows junctions).
        for path in (*reversed(root.parents), root):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return ["index.html"]
        with Directory(root) as base:
            with base.open_read("index.html") as index:
                scripts = _entry_scripts(index.read((8 << 20) + 1))
            for name in scripts:
                try:
                    relative = _entry_path(name)
                    with Directory(base.path / relative.parent) as parent, parent.open_read(relative.name) as script:
                        base.same_location()
                        if not script.read(1):
                            raise ValueError("Empty entry script")
                except (OSError, ValueError, RuntimeError):
                    missing.append(name or "index.html")
    except (OSError, ValueError, RuntimeError, AssertionError):
        return ["index.html"]
    return missing


def web_dist_candidates(explicit=None, *, repo_root=None):
    root = Path(repo_root) if repo_root is not None else Path(__file__).absolute().parents[3]
    candidates = [Path(explicit)] if explicit is not None else []
    candidates.extend((root / "web-dist", root / "packages" / "web-ui" / "dist"))
    for path in candidates:
        if (path / "index.html").is_file():
            yield path.absolute()


def resolve_web_dist(explicit=None, *, repo_root=None) -> Path | None:
    candidates = web_dist_candidates(explicit, repo_root=repo_root)
    return next((path for path in candidates if not validate_web_dist(path)), None)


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


class _HubModeMismatch(RuntimeError):
    """The verified Hub is not in the requested mode."""


def _check_startup(conn, authority, token, demo, settings):
    """Read the startup snapshot on the already verified, non-reconnecting socket."""
    from hyperade_hub_gateway.paths import startup_id
    from hyperade_loopback_auth import HEADER_NONCE, accepts
    from hyperade_loopback_auth.auth import _fixed_body, _pinned
    from hyperade_protocol import decode_json

    if settings is None:
        raise _HubModeMismatch("Cannot reuse the existing Hub without startup settings.")
    sock = conn.sock
    fd = sock.fileno()
    conn.request("GET", "/api/health?startup", headers={"Host": authority, HEADER_NONCE: secrets.token_hex(24)})
    with conn.getresponse() as response:
        if response.status == 409:
            raise _HubModeMismatch("Cannot reuse the existing Hub: data directory changed. Retry startup.")
        health = decode_json(_fixed_body(response, 4096))
    _pinned(conn, sock, fd)
    epoch = health.get("mode_epoch") if isinstance(health, dict) else None
    if type(epoch) is int and epoch >= 0 and health.get("demo_mode") is demo:
        expected = startup_id(token, **settings, demo=demo, mode_epoch=epoch,
                              address=(conn.host, conn.port), loopback_only=True)
        if accepts(expected, health.get("startup")):
            return expected
    raise _HubModeMismatch("Cannot reuse the existing Hub: listener, data directory or configuration mismatch. "
                           "Check --listen, --data-dir, --config, --web-dist, --ext-dir and --demo.")


def mint_loopback_ticket(host, port, token, *, timeout=2.0, expected_demo=None, expected_startup=None) -> str:
    from hyperade_loopback_auth import HEADER_TOKEN, checked, verify_peer

    ip = _ip_literal(host)
    if not ip.is_loopback:
        raise ValueError("Browser tickets may only be minted over loopback")
    authority = _authority(ip, port)
    conn = http.client.HTTPConnection(str(ip), port, timeout=timeout)
    try:
        body = verify_peer(conn, token, host=authority)  # Pins the socket; no auto-reconnect.
        headers = {"Host": authority, HEADER_TOKEN: token}
        if expected_demo is not None:
            from hyperade_hub_gateway.paths import STARTUP_HEADER
            from hyperade_protocol import decode_json

            health = decode_json(body)
            if not isinstance(health, dict) or health.get("demo_mode") is not expected_demo:
                mode = "demo" if expected_demo else "live"
                raise _HubModeMismatch(f"Cannot reuse the existing Hub: expected {mode} mode. "
                                       "Check --demo or choose another --listen address.")
            headers[STARTUP_HEADER] = _check_startup(conn, authority, token, expected_demo, expected_startup)
        conn.request("POST", "/api/browser/ticket", headers=headers)
        with conn.getresponse() as response:
            if response.status == 409:
                raise _HubModeMismatch("Cannot reuse the existing Hub: mode or configuration changed. Retry startup.")
            if (response.status != 200 or response.headers.get_all("Content-Length") != ["64"]
                    or response.headers.get_all("Transfer-Encoding") is not None or response.length != 64):
                raise ConnectionError(f"Browser ticket exchange failed (HTTP {response.status})")
            body = response.read(64)
            if len(body) != 64 or not response.isclosed():
                raise ConnectionError("Incomplete browser ticket response")
            return checked(body.decode("ascii"))
    finally:
        conn.close()


def _app_candidates():
    for name, commands in (
        ("Google Chrome", ("google-chrome", "google-chrome-stable", "chrome")),
        ("Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable", "msedge")),
        ("Brave Browser", ("brave-browser", "brave-browser-stable", "brave")),
    ):
        if sys.platform == "darwin":
            for folder in (Path("/Applications"), Path.home() / "Applications"):
                yield str(folder / (name + ".app") / "Contents/MacOS" / name)
        yield from commands


def _browse(url, browser, *, app):
    from hyperade_loopback_auth import ENV_TOKEN

    # Launch errors can contain the whole command, including the one-use URL.
    try:
        clean_env = os.environ.copy()
        clean_env.pop(ENV_TOKEN, None)
        if app:
            for candidate in _app_candidates():
                executable = shutil.which(candidate)
                if not executable:
                    continue
                try:
                    subprocess.Popen([executable, "--app=" + url], shell=False, env=clean_env,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                except OSError:
                    continue
        if browser is None or browser is webbrowser.open:
            # Isolate the default handler without changing the Hub's environment or putting the URL in argv.
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c",
                 "import sys, webbrowser; raise SystemExit(0 if webbrowser.open(sys.stdin.read()) else 1)"],
                input=url, encoding="utf-8", env=clean_env, shell=False, timeout=15,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            opened = result.returncode == 0
        else:
            opened = browser(url)
    except Exception:
        raise RuntimeError("Unable to launch the browser") from None
    if opened is False:
        raise RuntimeError("Unable to open the browser. Configure a default browser and retry hyperade up --open.")


def _ticket_url(host, port, token, **expected):
    from hyperade_qr import build_mobile_connect_url

    try:
        ticket = mint_loopback_ticket(host, port, token, **expected)
        return build_mobile_connect_url(host, port, ticket)
    except ConnectionRefusedError:
        if expected.get("expected_demo") is not None:
            return None  # Stale credential, but no listener. Normal foreground startup is safe.
    except _HubModeMismatch:
        raise
    except (OSError, RuntimeError, ValueError, http.client.HTTPException):
        pass
    # Never print a response body, status line or exception supplied by the peer.
    raise RuntimeError("Hub verification or browser ticket exchange failed")


def _reuse_app(args, browser, *, paths=None):
    from hyperade_hub_gateway.paths import read_registry, startup_paths
    from hyperade_loopback_auth import current

    # Resolve the same listener as Gateway, without opening its database, loading
    # extensions, or creating a second embedded node just to probe a running one.
    data, config, dirs, web = paths or startup_paths(
        args.data_dir, getattr(args, "config", None), getattr(args, "ext_dir", None),
        getattr(args, "web_dist", None), shared_token=True)
    registry = read_registry(config)
    host, port = parse_listen(args.listen or registry["hub"].get("listen") or DEFAULT_LISTEN)
    if not port or not _ip_literal(host).is_loopback:
        return None
    try:
        token = current()
    except FileNotFoundError:
        from .doctor import _port_in_use

        if _port_in_use(host, port):
            raise RuntimeError("Cannot verify the existing listener without a local Hub credential") from None
        return None
    expected = {}
    if getattr(args, "app", False) or getattr(args, "open", False):
        expected["expected_startup"] = dict(data=data, config=config, registry=registry, ext_dirs=dirs, web_dist=web)
    url = _ticket_url(host, port, token, expected_demo=args.demo, **expected)
    if url is None:
        return None
    base = build_ingress_url(host, port)
    _browse(url, browser, app=getattr(args, "app", False))
    return {"host": host, "port": port, "url": base, "open_url": base,
            "qr_url": None, "qr_svg": None, "qr_svg_path": None, "warnings": []}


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
    from hyperade_loopback_auth.shutdown import shutdown_signals

    with shutdown_signals() as requested:
        return _run_up(args, open_browser, stop_event, out, requested)


def _run_up(args, open_browser, stop_event, out, requested):
    from hyperade_hub_gateway.paths import DEFAULT_WEB, startup_paths
    from . import startup_path

    desktop = getattr(args, "parent_stdin", False)
    app = getattr(args, "app", False)
    if not args.qr and (args.qr_host is not None or args.qr_svg is not None):
        raise ValueError("--qr-host and --qr-svg require --qr")
    if app and args.qr:
        raise ValueError("Use --open instead of --app when generating a phone QR")
    dirs = getattr(args, "ext_dir", None)
    data, config, extensions, web = startup_paths(
        args.data_dir, args.config, dirs, args.web_dist, shared_token=not args.isolated_token)
    if args.qr_svg is not None:
        startup_path(args.qr_svg)
    dist = args.web_dist if desktop else resolve_web_dist(args.web_dist)
    effective_web = startup_path(dist or DEFAULT_WEB)
    if (app or args.open) and not (desktop or args.isolated_token or args.qr):
        if args.web_dist and dist != web:
            raise _HubModeMismatch("Web UI configuration mismatch. Check --web-dist for a valid build.")
        reused = _reuse_app(args, open_browser, paths=(data, config, extensions, effective_web))
        if reused is not None:
            return reused
    if not desktop and not args.demo and dist is None:
        from hyperade_hub_gateway.paths import INSTANCE_LOCK
        from hyperade_loopback_auth.fs import instance_lock

        # Prefer the actionable duplicate error, but don't initialize a new directory without UI.
        marker = data / INSTANCE_LOCK
        if marker.is_file():
            instance_lock(marker).close()
        raise RuntimeError("Web UI is not built. Check index.html and entry scripts, run npm run build in "
                           "packages/web-ui, pass --web-dist, or use --demo.")

    from hyperade_hub_gateway.gateway import Gateway
    from hyperade_hub_gateway.server import GatewayServer
    from hyperade_mesh_auth import is_allowed_ip
    from hyperade_qr import build_mobile_connect_url, mobile_connect_qr

    stop = stop_event if stop_event is not None else Event()
    out = out if out is not None else sys.stdout
    if os.name == "posix" and not args.isolated_token:
        from hyperade_loopback_auth.fs import default_token_path, ensure_state_dir

        ensure_state_dir(default_token_path().parent)
    hub = Gateway(data_dir=data, config=config, web_dist=effective_web, demo=args.demo, ext_dirs=dirs)
    server = worker = None
    warnings = []
    try:
        if hub.web_error:
            message = f"Web UI unavailable: {hub.web_error}"
            if desktop or not args.demo:
                raise RuntimeError(message)
            warnings.append(message)
        if desktop:
            from .updater import UpdateManager

            hub.updater = UpdateManager(hub.data)

            def watch_parent():
                try:
                    # Avoid holding a BufferedReader lock at interpreter shutdown.
                    stream = getattr(sys.stdin.buffer, "raw", sys.stdin.buffer)
                    while stream.read(4096):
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
        if not (args.open or app or desktop):
            print("Browser access requires authentication. Use hyperade up --open with the same startup options.",
                  file=out, flush=True)
        if qr_url:
            print(f"Phone QR: {qr_url}", file=out, flush=True)
        for warning in warnings:
            print(f"Warning: {warning}", file=out, flush=True)
        if qr_url:
            print(f"QR SVG: {qr_svg_path}" if qr_svg_path else qr_svg, file=out, flush=True)
        if args.open or app:
            if loopback:
                expected = dict(data=data, config=config, registry=hub.registry, ext_dirs=extensions,
                                web_dist=effective_web)
                open_url = _ticket_url(host, server.server_port, server.token,
                                       expected_demo=args.demo, expected_startup=expected)
                if open_url is None:
                    raise RuntimeError("Cannot reach the newly started Hub.")
            _browse(open_url, open_browser, app=app)
            if app:
                open_url = base_url
        while worker.is_alive() and not requested() and not stop.wait(0.1):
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


def main(argv=None, *, launcher=None) -> int:
    from hyperade_hub_gateway.paths import default_data_dir, startup_paths

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", help=f"IP:port (default: config or {DEFAULT_LISTEN}; 0 picks a free port)")
    parser.add_argument("--data-dir", default=str(default_data_dir()), help="Hub state (default: user-local hub-data)")
    parser.add_argument("--config")
    parser.add_argument("--web-dist")
    parser.add_argument("--ext-dir", action="append", help="Explicit extension directory or collection root")
    parser.add_argument("--parent-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--app", action="store_true", help="reuse a verified local Hub and open an app window or browser")
    parser.add_argument("--qr-host", help="IP encoded in the QR code")
    parser.add_argument("--qr-svg", help="Write a new SVG file at this path")
    for flag in ("demo", "isolated-token", "open", "qr"):
        parser.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    try:
        if launcher is not None:
            from .crypto_env import relaunch_hub

            data, *_ = startup_paths(args.data_dir, args.config, args.ext_dir, args.web_dist,
                                     shared_token=not args.isolated_token)
            code = relaunch_hub(data, launcher, ["up", *(sys.argv[1:] if argv is None else argv)])
            if code is not None:
                return code
        run_up(args)
    except KeyboardInterrupt:
        pass
    except sqlite3.DatabaseError as exc:
        from hyperade_hub_gateway.__main__ import database_diagnostic

        print(f"hyperade up: {database_diagnostic(exc)}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
        print(f"hyperade up: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
