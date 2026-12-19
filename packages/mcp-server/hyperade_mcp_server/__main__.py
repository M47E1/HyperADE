"""CLI entrypoint for `hyperade mcp`."""

import argparse
import os
import sys
from threading import Thread

from hyperade_loopback_auth import DEFAULT_HOST, DEFAULT_PORT

from .room_tools import load_room_token
from .server import McpServer, parse_http_bind, serve_http, serve_stdio
from .tools import HubClient, ToolRegistry, validate_loopback_host


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hyperade mcp",
        description="Run the zero-dependency HyperADE MCP server (stdio by default).",
        exit_on_error=False,
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="Loopback host (127.0.0.1, ::1, or localhost)")
    parser.add_argument("--http", metavar="HOST:PORT", help="Serve JSON-RPC over loopback HTTP instead of stdio")
    parser.add_argument("--hub-host", default=DEFAULT_HOST, help=f"Local Hub loopback host (default: {DEFAULT_HOST})")
    parser.add_argument("--hub-port", type=int, default=DEFAULT_PORT, help=f"Local Hub port (default: {DEFAULT_PORT})")
    parser.add_argument("--token-file", help="Path to the Hub loopback token file (default: standard token path)")
    parser.add_argument("--room-token-file", help="Private seat token file (otherwise HYPERADE_ROOM_TOKEN)")
    parser.add_argument("--room-only", action="store_true",
                        help="Expose only Room tools over stdio; requires --room-token-file")
    parser.add_argument("--seat-epoch", type=int, help="Positive seat epoch for --room-only")
    parser.add_argument("--room-epoch", type=int, help="Positive room epoch for --room-only")
    parser.add_argument("--allow-spawn", action="store_true", help="Enable hyperade_spawn_worker (disabled by default)")
    return parser


def main(argv=None) -> int:
    # Consume even on --help, parse errors or rejected startup options.
    env_token = os.environ.pop("HYPERADE_ROOM_TOKEN", None)
    try:
        args, extra = build_parser().parse_known_args(argv)
        if extra:
            raise ValueError("Unexpected arguments; see --help")
        if args.room_only and not args.room_token_file:
            raise ValueError("--room-only requires --room-token-file")
        if args.room_only and (args.http is not None or args.allow_spawn):
            raise ValueError("--room-only forbids --http and --allow-spawn")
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
    except argparse.ArgumentError as exc:
        # argparse's default diagnostic can echo the raw argument.
        print(f"hyperade mcp: invalid or missing value for {exc.argument_name}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"hyperade mcp: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
