"""Run the node as a local daemon."""

import argparse
import json
import math
import os
import sys
from ipaddress import ip_network
from threading import TIMEOUT_MAX, Thread

from hyperade_mesh_auth import parse_public_key
from hyperade_protocol import DEFAULT_ALLOWED_CIDRS

from . import NodeApp, NodeServer
from .extensions import resolve_ext_dirs


def _allow_cidr(value):
    address, _, prefix = value.partition("/")
    if "%" in address or not prefix.isascii() or not prefix.isdecimal():
        raise argparse.ArgumentTypeError("expected an IP network in CIDR notation")
    try:
        network = ip_network(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a valid CIDR without host bits") from exc
    if network.prefixlen == 0:
        raise argparse.ArgumentTypeError("all-address CIDRs are not allowed")
    return str(network)


def _grace(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected a finite nonnegative duration")
    return seconds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18090)
    parser.add_argument("--node-id", default="local")
    for option in ("--name", "--data-dir"):
        parser.add_argument(option)
    parser.add_argument("--drop-dir", help="Receive directory (default: DATA_DIR/drop)")
    parser.add_argument("--artifact-root", action="append", type=os.path.abspath,
                        help="Allowed artifact directory (repeatable; replaces DATA_DIR/artifacts)")
    parser.add_argument("--allow-cidr", action="append", type=_allow_cidr, default=[],
                        help="Additional allowed source CIDR (repeatable; keeps the default allowlist)")
    pairing = parser.add_mutually_exclusive_group()
    pairing.add_argument("--print-pair-code", action="store_true")
    pairing.add_argument("--ephemeral-peer", type=parse_public_key)
    parser.add_argument("--print-bound", action="store_true")
    parser.add_argument("--parent-stdin", action="store_true")
    parser.add_argument("--parent-stdin-grace", type=_grace, default=0.0)
    parser.add_argument("--ext-dir", action="append", help="Explicit extension directory or collection root")
    args = parser.parse_args()
    if args.print_pair_code and (args.print_bound or args.port == 0):
        parser.error("bound JSON and pairing code cannot share stdout")
    app = NodeApp(args.node_id, args.name or args.node_id, data_dir=args.data_dir, drop_dir=args.drop_dir,
                  ephemeral_peer=args.ephemeral_peer,
                  allowed_roots=args.artifact_root, ext_dirs=resolve_ext_dirs(args.ext_dir),
                  allowed_cidrs=(*DEFAULT_ALLOWED_CIDRS, *args.allow_cidr))
    with NodeServer(app, args.host, args.port) as server:
        if args.print_bound or args.port == 0:
            print(json.dumps({"host": server.server_address[0], "port": server.server_port,
                              "node_id": app.mesh_node_id, "public_key": app.public_key}), flush=True)
        if args.print_pair_code:
            print(app.issue_pairing_code().code, flush=True)
        if args.parent_stdin:
            def watch_parent():
                try:
                    if sys.stdin is not None:
                        while os.read(sys.stdin.fileno(), 4096):
                            pass
                finally:
                    remaining = args.parent_stdin_grace
                    while not server.listener_closed.wait(min(remaining, TIMEOUT_MAX)):
                        if remaining <= TIMEOUT_MAX:
                            server.shutdown()
                            break
                        remaining -= TIMEOUT_MAX
            Thread(target=watch_parent, daemon=True).start()
        server.serve_forever()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
