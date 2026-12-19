"""Zero-dependency MCP server exposing the local HyperADE Hub."""

from .server import McpServer, parse_http_bind, serve_http, serve_stdio
from .tools import HubClient, ToolError, ToolRegistry, validate_loopback_host

__version__ = "1.0.0"

__all__ = [
    "HubClient",
    "McpServer",
    "ToolError",
    "ToolRegistry",
    "__version__",
    "parse_http_bind",
    "serve_http",
    "serve_stdio",
    "validate_loopback_host",
]
