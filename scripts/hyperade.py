"""Run the Hub, Node Agent, or live demo from a source checkout."""

import argparse
from pathlib import Path
import sys


def add_package_paths():
    packages = Path(__file__).resolve().parents[1] / "packages"
    sys.path[:0] = [str(path) for root in (packages, packages / "adapters")
                    for path in sorted(root.iterdir()) if path.is_dir()]


def main():
    parser = argparse.ArgumentParser(description=__doc__, usage="%(prog)s {hub,node,demo} [args...]")
    parser.add_argument("mode", choices=("hub", "node", "demo"))
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments forwarded to the selected command")
    args = parser.parse_args()
    add_package_paths()
    if args.mode == "node":
        from hyperade_node_agent.__main__ import main as run
    else:
        from hyperade_hub_gateway.__main__ import main as run
    sys.argv = [f"{parser.prog} {args.mode}", *(["--demo"] if args.mode == "demo" else []), *args.args]
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
