"""Inspect HyperADE readiness without starting services or adapter CLIs."""

import argparse
import ipaddress
import json
import shutil
import socket
import sys

from .launcher import DEFAULT_LISTEN, parse_listen, resolve_web_dist

ADAPTERS = (
    ("codex", "codex"), ("claude-code", "claude"), ("agy-acp", "agy"),
    ("opencode", "opencode"), ("gemini-cli", "gemini"), ("kimi-code", "kimi"),
    ("qwen-code", "qwen"), ("pi-rpc", "pi"), ("dsh", "dsh"),
    ("goose", "goose"), ("auggie", "auggie"), ("cline", "cline"), ("copilot", "copilot"),
)
_ACCEPT_SCRIPT = (".exe", ".cmd", ".ps1")
_ACCEPT_BATCH = (".exe", ".cmd", ".bat", ".ps1")
_WINDOWS_SUFFIXES = {
    "claude-code": _ACCEPT_SCRIPT, "dsh": _ACCEPT_SCRIPT, "pi-rpc": _ACCEPT_BATCH,
    "opencode": _ACCEPT_BATCH, "gemini-cli": _ACCEPT_BATCH, "kimi-code": _ACCEPT_BATCH,
    "qwen-code": _ACCEPT_BATCH, "goose": _ACCEPT_BATCH, "auggie": _ACCEPT_BATCH,
    "cline": _ACCEPT_BATCH, "copilot": _ACCEPT_BATCH,
}


def _port_in_use(host, port):
    if not port or ipaddress.ip_address(host).is_unspecified:
        return False
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.15)
        return probe.connect_ex((host, port)) == 0


def _tailscale(runner):
    try:
        from hyperade_hub_gateway.tailscale import discover_peers
    except ImportError:
        status = {"tailscale_available": False, "self": None, "peers": []}
    else:
        status = discover_peers([], runner=runner)
    return {
        "available": status["tailscale_available"],
        "self_ip": (status["self"] or {}).get("tailscale_ip"),
        "peer_count": len(status["peers"]),
        "online_peers": sum(peer["online"] is True for peer in status["peers"]),
    }


def run_doctor(*, repo_root=None, web_dist=None, listen=DEFAULT_LISTEN,
               runner=None, which=None, port_probe=None) -> dict:
    host, port = parse_listen(listen)
    lookup = which if which is not None else shutil.which
    find_cli = None
    if which is None:
        try:
            from hyperade_adapter_base.discovery import find_cli
        except ImportError:
            pass  # Adapter discovery is optional for standalone diagnostics.
    probe = port_probe if port_probe is not None else _port_in_use
    warnings = []
    python = {"version": sys.version.split()[0], "executable": sys.executable,
              "ok": sys.version_info >= (3, 10)}
    if not python["ok"]:
        warnings.append("Use Python 3.10 or newer.")
    git_path = lookup("git")
    if not git_path:
        warnings.append("Put Git on PATH to enable Git integration.")
    tailscale = _tailscale(runner)
    if not tailscale["available"] or not tailscale["self_ip"]:
        warnings.append("Start and sign in to Tailscale if you need direct tailnet access.")
    adapters = []
    for adapter, command in ADAPTERS:
        path = find_cli(command, windows_suffixes=_WINDOWS_SUFFIXES.get(adapter)) if find_cli else lookup(command)
        adapters.append({"id": adapter, "command": command, "available": bool(path), "path": path})
    missing = [row["command"] for row in adapters if not row["available"]]
    if missing:
        warnings.append("Put any adapter CLI you need on PATH: " + ", ".join(missing) + ".")
    dist = resolve_web_dist(web_dist, repo_root=repo_root)
    if dist is None:
        warnings.append("Web UI is not built. Run npm run build in packages/web-ui, pass --web-dist, or use up --demo.")
    try:
        in_use = bool(probe(host, port))
    except OSError:
        in_use = None
        warnings.append("Could not check the listen address; verify the IP and port manually.")
    if in_use:
        warnings.append("The listen address already accepts TCP connections. Choose another --listen address for up.")
    return {
        "python": python, "git": {"available": bool(git_path), "path": git_path},
        "tailscale": tailscale, "adapters": adapters,
        "web_ui": {"built": dist is not None, "path": str(dist) if dist else None,
                   "index_html": str(dist / "index.html") if dist else None},
        "listen": {"host": host, "port": port, "in_use": in_use},
        "ok": python["ok"] and dist is not None, "warnings": warnings,
    }


def format_doctor_report(report) -> str:
    python, git, tail, web, listen = (report[key] for key in ("python", "git", "tailscale", "web_ui", "listen"))
    host = f"[{listen['host']}]" if ":" in listen["host"] else listen["host"]
    status = {True: "accepting TCP", False: "no TCP listener detected", None: "not verified"}
    lines = [
        "HyperADE doctor: " + ("ready" if report["ok"] else "not ready"),
        f"Python: {python['version']} ({python['executable']})",
        "Git: " + (git["path"] or "not found"),
        f"Tailscale: {tail['self_ip'] or ('no local IP' if tail['available'] else 'unavailable')}"
        f" ({tail['online_peers']}/{tail['peer_count']} peers online)",
        "Web UI: " + (web["index_html"] or "not built"),
        f"Listen: {host}:{listen['port']} ({status[listen['in_use']]})",
        "Adapters:",
    ]
    lines.extend(f"  {row['id']} ({row['command']}): {row['path'] or 'not found'}" for row in report["adapters"])
    lines.extend("Warning: " + warning for warning in report["warnings"])
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--web-dist")
    parser.add_argument("--listen", default=DEFAULT_LISTEN, help="IP:port to probe (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        report = run_doctor(web_dist=args.web_dist, listen=args.listen)
    except (OSError, ValueError) as exc:
        print(f"hyperade doctor: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else format_doctor_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
