"""CLI entrypoint for `hyperade mcp`."""

import argparse
import os
import sys
from threading import Thread

from hyperade_loopback_auth import DEFAULT_HOST, DEFAULT_PORT

from .room_tools import load_room_token
from .server import McpServer, parse_http_bind, serve_http, serve_stdio
from .tools import HubClient, ToolRegistry, validate_loopback_host

_LEGACY_ROOM_FLAGS = ("--r", "--ro", "--roo", "--room", "--room-")


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Ambiguous options can include the raw value and bypass exit_on_error=False.
        raise _UsageError from None


class _RoomValue(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        # --room-only may come last. Only the manual CLI can keep the last of repeated files.
        if option_string in _LEGACY_ROOM_FLAGS or getattr(namespace, self.dest) is not None:
            namespace.room_only_conflict = True
        setattr(namespace, self.dest, values)


def _positive_epoch(value: str) -> int:
    epoch = int(value)
    if epoch < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return epoch


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="hyperade mcp",
        description="Run the zero-dependency HyperADE MCP server (stdio by default).",
    )
    parser.set_defaults(room_only_conflict=False)
    parser.add_argument("--host", default=DEFAULT_HOST, help="Loopback host (127.0.0.1, ::1, or localhost)")
    parser.add_argument("--http", metavar="HOST:PORT", help="Serve JSON-RPC over loopback HTTP instead of stdio")
    parser.add_argument("--hub-host", default=DEFAULT_HOST, help=f"Local Hub loopback host (default: {DEFAULT_HOST})")
    parser.add_argument("--hub-port", type=int, default=DEFAULT_PORT, help=f"Local Hub port (default: {DEFAULT_PORT})")
    parser.add_argument("--token-file", help="Path to the Hub loopback token file (default: standard token path)")
    parser.add_argument("--room-token-file", action=_RoomValue,
                        help="Private seat token file (otherwise HYPERADE_ROOM_TOKEN)")
    # Exact aliases let argparse handle option values, '=' and '--' without rescanning argv.
    parser.add_argument(*_LEGACY_ROOM_FLAGS, dest="room_token_file", action=_RoomValue, help=argparse.SUPPRESS)
    parser.add_argument("--room-only", action="store_true",
                        help="Expose only Room tools over stdio; requires --room-token-file")
    parser.add_argument("--seat-epoch", action=_RoomValue, type=_positive_epoch,
                        help="Positive seat epoch for --room-only")
    parser.add_argument("--room-epoch", action=_RoomValue, type=_positive_epoch,
                        help="Positive room epoch for --room-only")
    parser.add_argument("--allow-spawn", action="store_true", help="Enable hyperade_spawn_worker (disabled by default)")
    return parser


def main(argv=None) -> int:
    # Consume even on --help, parse errors or rejected startup options.
    env_token = os.environ.pop("HYPERADE_ROOM_TOKEN", None)
    try:
        args = build_parser().parse_args(argv)
        if args.room_only:
            if args.room_only_conflict:
                raise _UsageError
            if not (args.room_token_file or "").strip():
                raise ValueError("--room-only requires --room-token-file")
            if args.http is not None or args.allow_spawn:
                raise ValueError("--room-only forbids --http and --allow-spawn")
        elif args.seat_epoch is not None or args.room_epoch is not None:
            raise ValueError("--seat-epoch and --room-epoch require --room-only")
        validate_loopback_host(args.host)
        hub_host = validate_loopback_host(args.hub_host)
        if not 1 <= args.hub_port <= 65535:
            raise ValueError("--hub-port must be in 1..65535")
        bind = parse_http_bind(args.http) if args.http is not None else None
        room_token = load_room_token(args.room_token_file, fallback=env_token)
        if bind is not None and room_token:
            raise ValueError("Room tokens are stdio-only and cannot be used with --http")
        hub = HubClient(host=hub_host, port=args.hub_port, token_file=args.token_file)
        registry = ToolRegistry(hub, allow_spawn=args.allow_spawn, room_token=room_token,
                                room_only=args.room_only, seat_epoch=args.seat_epoch, room_epoch=args.room_epoch)
        mcp = McpServer(registry)
        if bind is None:
            serve_stdio(mcp)
            return 0
        httpd = serve_http(mcp, *bind)
        worker = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            display = f"[{bind[0]}]:{httpd.server_port}" if ":" in bind[0] else f"{bind[0]}:{httpd.server_port}"
            print(f"HyperADE MCP HTTP listening: http://{display}/mcp", file=sys.stderr, flush=True)
            while worker.is_alive():
                worker.join(timeout=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            httpd.shutdown_event.set()
            httpd.shutdown()
            worker.join(timeout=5.0)
            httpd.server_close()
    except KeyboardInterrupt:
        pass
    except _UsageError:
        print("hyperade mcp: invalid arguments; see --help", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"hyperade mcp: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
