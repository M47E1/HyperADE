"""Run or diagnose HyperADE from a source checkout."""

import argparse
from pathlib import Path
import sys


def add_package_paths():
    packages = Path(__file__).resolve().parents[1] / "packages"
    sys.path[:0] = [str(path) for root in (packages, packages / "adapters")
                    for path in sorted(root.iterdir()) if path.is_dir()]


def main():
    parser = argparse.ArgumentParser(description=__doc__, usage="%(prog)s {hub,node,demo,up,doctor} [args...]")
    parser.add_argument("mode", choices=("hub", "node", "demo", "up", "doctor"))
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments forwarded to the selected command")
    args = parser.parse_args()
    if args.mode == "doctor":
        sys.dont_write_bytecode = True
    add_package_paths()
    if args.mode == "node":
        from hyperade_node_agent.__main__ import main as run
    elif args.mode == "up":
        from hyperade_ops_dx.launcher import main as run
    elif args.mode == "doctor":
        from hyperade_ops_dx.doctor import main as run
    else:
        from hyperade_hub_gateway.__main__ import main as run
    sys.argv = [f"{parser.prog} {args.mode}", *(["--demo"] if args.mode == "demo" else []), *args.args]
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
