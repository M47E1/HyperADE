"""Access the exact standalone worker artifact in source and portable builds."""

from hashlib import sha256
from pathlib import Path

__all__ = ["worker_path", "worker_source_bytes", "worker_sha256"]


def worker_path():
    return Path(__file__).with_name("worker.py")


def worker_source_bytes():
    return worker_path().read_bytes()


def worker_sha256():
    return sha256(worker_source_bytes()).hexdigest()
