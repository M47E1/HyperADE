"""Standalone LAN file-drop engine."""

from .fs import is_plain_local
from .protocol import CHUNK_SIZE, HEADER_OFFSET, HEADER_SESSION, MAX_CHUNK, MAX_FILE, ChunkInput, DropError
from .store import DropSessionStore, recent_files

__all__ = [
    "CHUNK_SIZE", "HEADER_OFFSET", "HEADER_SESSION", "MAX_CHUNK", "MAX_FILE",
    "ChunkInput", "DropError", "DropSessionStore", "is_plain_local", "recent_files",
]
