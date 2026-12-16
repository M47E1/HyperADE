"""Run the gateway from workspace sources with no install step."""

import argparse
import sys
from threading import Thread

from .gateway import Gateway
from .paths import default_data_dir
from .server import GatewayServer


def main():
    parser = argparse.ArgumentParser(description="HyperADE Hub Gateway")
    parser.add_argument("--listen", help="host:port (default 127.0.0.1:18089)")
    parser.add_argument("--config", help="Path to nodes.json (default DATA_DIR/nodes.json)")
    parser.add_argument("--web-dist")
    parser.add_argument("--data-dir", default=str(default_data_dir()), help="Hub state (default: user-local hub-data)")
    parser.add_argument("--ext-dir", action="append", help="Explicit extension directory or collection root")
    for option in ("demo", "isolated-token", "parent-stdin"):
        parser.add_argument("--" + option, action="store_true")
    args = parser.parse_args()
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
                        while sys.stdin.buffer.read(4096):
                            pass
                    finally:
                        server.shutdown()
                Thread(target=watch_parent, daemon=True).start()
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if not hub.closed.is_set():
            hub.close()


if __name__ == "__main__":
    main()
