"""Lifetime of borrowed HTTP listeners, independent of their owning app."""

import ipaddress
import socket
from threading import Event, Lock, Thread

TAILSCALE_IPV4 = ipaddress.ip_network("100.64.0.0/10")


def tailnet_ipv4(value):
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return str(address) if address in TAILSCALE_IPV4 else None


class BorrowedListener:
    def __init__(self, *args, borrowed=False, **kwargs):
        self.borrowed = borrowed
        self.listener_closed, self._clients_lock, self._clients = Event(), Lock(), set()
        # On Windows, SO_REUSEADDR can let another listener bind the same address.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request, client_address):
        return not self.borrowed or (not self.listener_closed.is_set()
                                     and tailnet_ipv4(client_address[0]) is not None)

    def process_request(self, request, client_address):
        if self.borrowed:
            with self._clients_lock:
                if self.listener_closed.is_set():
                    return self.shutdown_request(request)
                self._clients.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._forget(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._forget(request)

    def _forget(self, request):
        if self.borrowed:
            with self._clients_lock:
                self._clients.discard(request)

    def server_close(self):
        with self._clients_lock:
            self.listener_closed.set()
            for client in self._clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()


def start_listener(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    try:
        thread.start()
    except BaseException:
        server.server_close()
        raise
    return server


def stop_listener(server):
    if server is not None:
        try:
            server.shutdown()
        finally:
            server.server_close()
