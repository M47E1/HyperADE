"""Inspect HyperADE readiness without starting services or adapter CLIs."""

import argparse
import importlib.util
import ipaddress
import json
import shutil
import socket
import sys

from .launcher import DEFAULT_LISTEN, parse_listen, resolve_web_dist, validate_web_dist, web_dist_candidates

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
    if ipaddress.ip_address(host).is_unspecified:
        return None
    if not port:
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
    runtime_hints, listen_hints, agent_hints = [], [], []
    python = {"version": sys.version.split()[0], "executable": sys.executable,
              "ok": sys.version_info >= (3, 10)}
    if not python["ok"]:
        runtime_hints.append("Use Python 3.10 or newer.")
    git_path = lookup("git")
    if not git_path:
        runtime_hints.append("Put Git on PATH to enable Git integration.")
    crypto = importlib.util.find_spec("cryptography") is not None
    if not crypto:
        runtime_hints.append("Install hyperade[crypto] (cryptography) for LAN pairing with AEAD v2.")
    tailscale = _tailscale(runner)
    if not tailscale["available"] or not tailscale["self_ip"]:
        warnings.append("Start and sign in to Tailscale if you need direct tailnet access.")
    adapters = []
    for adapter, command in ADAPTERS:
        path = find_cli(command, windows_suffixes=_WINDOWS_SUFFIXES.get(adapter)) if find_cli else lookup(command)
        adapters.append({"id": adapter, "command": command, "available": bool(path), "path": path})
    missing = [row["command"] for row in adapters if not row["available"]]
    available = [row["id"] for row in adapters if row["available"]]
    if not available:
        agent_hints.append("Put an agent CLI on PATH or configure custom ACP in Settings → Agents & ACP.")
    elif missing:
        agent_hints.append("Put any adapter CLI you need on PATH: " + ", ".join(missing) + ".")
    dist = resolve_web_dist(web_dist, repo_root=repo_root)
    web_ready = dist is not None
    missing_assets = []
    if dist is None:
        dist = next(web_dist_candidates(web_dist, repo_root=repo_root), None)
        if dist is None:
            runtime_hints.append("Web UI is not built. Run npm run build in packages/web-ui, pass --web-dist, or use up --demo.")
        else:
            missing_assets = validate_web_dist(dist)
            runtime_hints.append("Web UI entry files missing, unreadable or unsafe: " + ", ".join(missing_assets)
                                 + ". Rebuild packages/web-ui or restore the complete web-dist.")
    try:
        in_use = probe(host, port)
    except OSError:
        in_use = None
    if in_use is None:
        listen_hints.append("Could not check the listen address; verify the IP and port manually.")
    elif in_use:
        listen_hints.append("The listen address already accepts TCP connections. Choose another --listen address "
                            "or reuse a verified Hub with hyperade up --open.")
    listen_info = {"host": host, "port": port, "in_use": in_use}
    ok = python["ok"] and web_ready
    return {
        "python": python, "git": {"available": bool(git_path), "path": git_path},
        "tailscale": tailscale, "adapters": adapters,
        "web_ui": {"built": dist is not None, "path": str(dist) if dist else None,
                   "index_html": str(dist / "index.html") if dist else None},
        "listen": listen_info,
        "ok": ok, "warnings": warnings + runtime_hints + listen_hints + agent_hints,
        "dimensions": {
            "runtime": {
                "ok": ok, "status": "ready" if ok else "not_ready", "python_ok": python["ok"],
                "web_ui_built": dist is not None, "web_ui_assets_ok": web_ready, "missing_assets": missing_assets,
                "git_available": bool(git_path), "crypto_available": crypto, "hints": runtime_hints,
            },
            "listen": {
                **listen_info, "ok": in_use is False, "hints": listen_hints,
                "status": {True: "in_use", False: "available", None: "unverified"}[in_use],
            },
            "agents": {
                "ok": bool(available), "status": "available" if available else "none",
                "available_count": len(available), "total_count": len(adapters),
                "available": available, "missing_count": len(missing), "hints": agent_hints,
            },
        },
    }


def format_doctor_report(report) -> str:
    python, git, tail, web, listen = (report[key] for key in ("python", "git", "tailscale", "web_ui", "listen"))
    host = f"[{listen['host']}]" if ":" in listen["host"] else listen["host"]
    runtime, listener, agents = (report["dimensions"][key] for key in ("runtime", "listen", "agents"))
    lines = [
        "HyperADE doctor: " + ("ready" if report["ok"] else "not ready"),
        f"Runtime: {runtime['status']}",
        f"  Python: {python['version']} ({python['executable']})",
        "  Git: " + (git["path"] or "not found"),
        "  Crypto dependency (cryptography): " + ("detected" if runtime["crypto_available"] else "not found"),
        f"  Tailscale: {tail['self_ip'] or ('no local IP' if tail['available'] else 'unavailable')}"
        f" ({tail['online_peers']}/{tail['peer_count']} peers online)",
        "  Web UI: " + (web["index_html"] or "not built"),
        f"Listen: {'no TCP listener detected' if listener['ok'] else listener['status']} ({host}:{listen['port']})",
        f"Agents: {agents['status']} ({agents['available_count']}/{agents['total_count']})",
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
