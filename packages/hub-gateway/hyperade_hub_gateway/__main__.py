"""Run the gateway from workspace sources with no install step."""

import argparse
import os
import sqlite3
import sys
from threading import Thread

from hyperade_loopback_auth.fs import InstanceBusy, default_token_path, ensure_state_dir
from hyperade_loopback_auth.shutdown import serve, shutdown_signals

from .gateway import Gateway, HubDatabaseTooNew, MissingHubIdentity
from .paths import default_data_dir, startup_paths
from .server import GatewayServer


def database_diagnostic(exc):
    # Python 3.10 lacks sqlite_errorcode. Never print arbitrary database error text.
    if ((getattr(exc, "sqlite_errorcode", None) or 0) & 255 in (11, 26)
            or str(exc).startswith(("database disk image is malformed", "file is not a database",
                                    "malformed database schema"))):
        return "Hub database is corrupt or invalid; check state.db."
    return "cannot open Hub database; check state.db."


def main(*, launcher=None):
    parser = argparse.ArgumentParser(description="HyperADE Hub Gateway")
    parser.add_argument("--listen", help="host:port (default 127.0.0.1:18089)")
    parser.add_argument("--config", help="Path to nodes.json (default DATA_DIR/nodes.json)")
    parser.add_argument("--web-dist")
    parser.add_argument("--data-dir", default=str(default_data_dir()), help="Hub state (default: user-local hub-data)")
    parser.add_argument("--ext-dir", action="append", help="Explicit extension directory or collection root")
    for option in ("demo", "isolated-token", "parent-stdin"):
        parser.add_argument("--" + option, action="store_true")
    try:
        args = parser.parse_args()
        if launcher is not None:
            from hyperade_ops_dx.crypto_env import relaunch_hub

            data, *_ = startup_paths(args.data_dir, args.config, args.ext_dir, args.web_dist,
                                     shared_token=not args.isolated_token)
            code = relaunch_hub(data, launcher, ["hub", *sys.argv[1:]])
            if code is not None:
                return code
        with shutdown_signals() as requested:
            _run(args, requested)
    except KeyboardInterrupt:
        return
    except (InstanceBusy, PermissionError) as exc:
        parser.exit(2, f"hyperade hub: {exc}\n")
    except sqlite3.DatabaseError as exc:
        parser.exit(2, f"hyperade hub: {database_diagnostic(exc)}\n")
    except HubDatabaseTooNew:
        parser.exit(2, "hyperade hub: database version is too new; check state.db.\n")
    except MissingHubIdentity:
        parser.exit(2, "hyperade hub: missing Hub identity; restore the original identity/mesh.key.\n")
    except ValueError:
        parser.exit(2, "hyperade hub: invalid configuration; check nodes.json, --config and --listen.\n")
    except OSError:
        parser.exit(2, "hyperade hub: startup I/O error; check the data directory and listen address.\n")


def _run(args, requested):
    startup_paths(args.data_dir, args.config, args.ext_dir, args.web_dist, shared_token=not args.isolated_token)
    if os.name == "posix" and not args.isolated_token:
        ensure_state_dir(default_token_path().parent)
    hub = Gateway(data_dir=args.data_dir, config=args.config, web_dist=args.web_dist, demo=args.demo,
                  ext_dirs=args.ext_dir)
    try:
        listen = args.listen or hub.registry["hub"].get("listen") or "127.0.0.1:18089"
        host, port = listen.rsplit(":", 1)
        address = (host.strip("[]"), int(port))
        with GatewayServer(address, hub, isolated_token=args.isolated_token) as server:
            if args.parent_stdin:
                def watch_parent():
                    try:
                        while sys.stdin is not None and os.read(sys.stdin.fileno(), 4096):
                            pass
                    finally:
                        server.shutdown()
                Thread(target=watch_parent, daemon=True).start()
            serve(server, requested)
    finally:
        if not hub.closed.is_set():
            hub.close()


if __name__ == "__main__":
    main()
