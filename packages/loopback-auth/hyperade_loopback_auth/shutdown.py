"""Cooperative shutdown for foreground HTTP services."""

import os
import signal
from contextlib import contextmanager
from threading import Event, Thread, current_thread, main_thread


@contextmanager
def shutdown_signals():
    requested = False
    previous = {}

    def request_stop(*_):
        nonlocal requested
        requested = True

    try:
        if os.name == "posix" and current_thread() is main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, request_stop)
        yield lambda: requested
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def serve(server, requested):
    """BaseServer.shutdown waits for serve_forever, so use a different thread."""
    if os.name != "posix" or current_thread() is not main_thread():
        return server.serve_forever()

    finished = Event()

    def watch():
        while not finished.wait(0.1):
            if requested():
                server.shutdown()
                return

    watcher = Thread(target=watch, daemon=True)
    watcher.start()
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        finished.set()
        watcher.join()
