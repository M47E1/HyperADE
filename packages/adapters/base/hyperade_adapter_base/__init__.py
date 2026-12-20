"""Public adapter primitives and the reusable unittest contract."""

from .events import EventHub, IdempotencyLedger, strict_json_loads, utc_now
from .protocol import (
    CAPABILITY_KEYS, EVENT_TYPES, AdapterError, AgentAdapter, AgentEvent, ContentBlock, Message,
    EXECUTION_POLICIES, POLICY_ENFORCEMENTS, WORKTREE_ENV_KEYS, ExecutionPolicy, PolicyEnforcement,
    RoomMcpLaunch, TurnBlock, TurnMeta, TurnRequest, normalize_turn_request,
)

__all__ = (
    "CAPABILITY_KEYS", "EVENT_TYPES", "AdapterContractMixin", "AdapterError", "AgentAdapter", "AgentEvent",
    "EXECUTION_POLICIES", "POLICY_ENFORCEMENTS", "WORKTREE_ENV_KEYS", "ExecutionPolicy", "PolicyEnforcement",
    "ContentBlock", "Message", "TurnBlock", "TurnMeta", "EventHub", "IdempotencyLedger", "TurnRequest",
    "RoomMcpLaunch", "normalize_turn_request", "strict_json_loads", "utc_now",
)


def __getattr__(name):
    if name == "AdapterContractMixin":
        from .contract import AdapterContractMixin
        return AdapterContractMixin
    raise AttributeError(name)
