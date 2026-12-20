"""Run or diagnose HyperADE from a source checkout."""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_UI = REPO_ROOT / "packages" / "web-ui"


def build_ui():
    npm = shutil.which("npm.cmd" if sys.platform == "win32" else "npm")
    if not npm:
        raise RuntimeError("npm not found. Install Node.js, then try again.")
    if not (WEB_UI / "node_modules").is_dir():
        subprocess.run([npm, "install"], cwd=WEB_UI, check=True)
    subprocess.run([npm, "run", "build"], cwd=WEB_UI, check=True)


def add_package_paths():
    packages = REPO_ROOT / "packages"
    sys.path[:0] = [str(path) for root in (packages, packages / "adapters")
                    for path in sorted(root.iterdir()) if path.is_dir()]


def main():
    modes = ("hub", "node", "demo", "up", "doctor", "ext", "mcp", "desktop", "crypto")
    usage = "%(prog)s [--build-ui] [{" + ",".join(modes) + "}] [args...]"
    parser = argparse.ArgumentParser(description=__doc__, usage=usage)
    parser.add_argument("--build-ui", action="store_true", help="build the Web UI before launching")
    parser.add_argument("mode", nargs="?", default="up", choices=modes)
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments forwarded to the selected command")
    args = parser.parse_args()
    if args.build_ui:
        try:
            build_ui()
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            parser.exit(1, f"Web UI build failed: {exc}\n")
    if args.mode in ("doctor", "ext", "desktop", "crypto", "up", "hub", "demo"):
        sys.dont_write_bytecode = True
    add_package_paths()
    if args.mode == "node":
        from hyperade_node_agent.__main__ import main as run
    elif args.mode == "up":
        from hyperade_ops_dx.launcher import main as run
    elif args.mode == "desktop":
        from hyperade_ops_dx.desktop_entry import main as run
        return run(args.args, launcher=Path(__file__).absolute())
    elif args.mode == "crypto":
        from hyperade_ops_dx.crypto_env import main as run
        return run(args.args)
    elif args.mode == "doctor":
        from hyperade_ops_dx.doctor import main as run
    elif args.mode == "ext":
        from hyperade_ops_dx.ext_cli import main as run
    elif args.mode == "mcp":
        from hyperade_mcp_server.__main__ import main as run
    else:
        from hyperade_hub_gateway.__main__ import main as run
    forwarded = args.args
    if args.build_ui and args.mode in ("up", "hub", "demo") and not any(
        arg == "--web-dist" or arg.startswith("--web-dist=") for arg in forwarded
    ):
        forwarded = ["--web-dist", str(WEB_UI / "dist"), *forwarded]
    sys.argv = [f"{parser.prog} {args.mode}", *(["--demo"] if args.mode == "demo" else []), *forwarded]
    if args.mode in ("up", "hub", "demo"):
        return run(launcher=Path(__file__).absolute())
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
