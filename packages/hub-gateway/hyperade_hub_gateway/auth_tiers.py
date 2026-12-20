"""Hub authorization facts come from the listener and target, never the JSON body."""

from enum import IntEnum
from typing import NamedTuple

from hyperade_adapter_base import EXECUTION_POLICIES, AdapterError


class AuthTier(IntEnum):
    T0_PUBLIC_PROBE = 0
    T1_READ_VIEWER = 1
    T2_SESSION_OPERATOR = 2
    T3_LOOPBACK_OWNER = 3
    T4_LOCAL_UPDATER = 4


class RouteSpec(NamedTuple):
    method: str
    path: str
    tier: AuthTier


FULL_ACCESS_TURN = RouteSpec("POST", "/turns", AuthTier.T3_LOOPBACK_OWNER)
VERIFY_PROFILES_GET = RouteSpec("GET", "/api/verify-profiles", AuthTier.T3_LOOPBACK_OWNER)
VERIFY_PROFILES_PUT = RouteSpec("PUT", "/api/verify-profiles", AuthTier.T3_LOOPBACK_OWNER)
VERIFY_RUN = RouteSpec("POST", "/verify", AuthTier.T3_LOOPBACK_OWNER)


def require_loopback_owner(is_direct_loopback_owner: bool):
    if is_direct_loopback_owner is not True:
        raise AdapterError(403, "owner_loopback_required", "Direct local desktop owner required")


def turn_adapter_meta(node, adapter):
    # Room ledger writes hold the Hub lock. Use the in-memory snapshot, not a probe.
    catalog = getattr(getattr(node, "app", None), "_health", None)
    if not isinstance(catalog, dict):
        catalog = getattr(node, "adapters", None)
    meta = catalog.get(adapter) if isinstance(catalog, dict) and isinstance(adapter, str) else None
    return meta if isinstance(meta, dict) else {}


def policy_enforcement(policy, adapter_meta):
    support = adapter_meta.get("policy_support") if isinstance(adapter_meta, dict) else None
    level = support.get(policy) if isinstance(support, dict) and policy in EXECUTION_POLICIES else None
    if policy != "default" and level == "unsupported":
        return "unsupported"
    return "enforced" if level == "enforced" else "prompt_only"


def check_turn_execution_policy(policy, *, direct_loopback_owner, is_local_embedded,
                                is_managed_worktree, adapter_meta, verify_on_node=False):
    if policy not in EXECUTION_POLICIES:
        raise AdapterError(400, "unsupported_policy", "Unknown execution policy")
    if policy == "full_access":
        require_loopback_owner(direct_loopback_owner is True and is_local_embedded is True)
    if policy == "workspace_auto" and not verify_on_node and is_managed_worktree is not True:
        raise AdapterError(400, "worktree_required_for_auto", "A managed worktree is required")
    level = policy_enforcement(policy, adapter_meta)
    if level == "unsupported":
        raise AdapterError(400, "unsupported_policy", "Adapter does not support this execution policy")
    return policy, level
