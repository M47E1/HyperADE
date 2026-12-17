"""Read-only workspace Git inspection."""

from .policy import is_sensitive_path
from .reader import GitReadError, workspace_diff, workspace_summary

__all__ = ["GitReadError", "is_sensitive_path", "workspace_diff", "workspace_summary"]
