"""Single-chat read-only 'Second Look' review dispatch with graded redaction."""

import http.client
import os
import re
from secrets import token_hex
from urllib.parse import quote, unquote, urlencode

from hyperade_adapter_base import AdapterError
from hyperade_ops_dx.task_handoff import HandoffError, _check_name, _clean, _headers, is_sensitive_path
from hyperade_protocol import (
    DEFAULT_MAX_JSON_BYTES,
    decode_json,
    encode_json,
    validate_adapter_id,
    validate_node_id,
)

SECOND_LOOK_LIMIT = 16 << 10
MAX_FOCUS_CHARS = 1000
MAX_REPLY_BYTES = 32 << 10
MAX_DIFF_BYTES = 256 << 10

SKIP_PERMISSIONS_ENV = "HYPERADE_AGY_SKIP_PERMISSIONS"
_REQUIRED = frozenset(("target_adapter_id",))
_OPTIONAL = frozenset(("target_node_id", "focus"))
_FLAGS = frozenset(("include_diff", "confirm_sensitive", "confirm_target"))
_ALLOWED = _REQUIRED | _OPTIONAL | _FLAGS
_COMPLETED_STATUSES = ("completed", "done", "succeeded", "end_turn")
_FAILED_STATUSES = ("failed", "cancelled", "canceled", "interrupted", "aborted")
_BAD_TID = re.compile(r"[%\\\x00-\x1f\x7f]")
_HUNK_RE = re.compile(r"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@")
_MODE_RE = re.compile(r"(?:(?:new file|deleted file|old|new) mode\b|index\s+\S+(?=\s))\s*(.*)")
_RENAME_RE = re.compile(r"(?:rename|copy) (?:from|to) (.*)")
_PATH_HEADER_RE = re.compile(r"(diff --git|---|\+\+\+)[ \t]+(.*)")
_SENSITIVE_DIFF_WARNING = "Possible secrets or private data in diff; review before sharing. Diff is unchanged."


def skip_permissions_enabled(environ=None) -> bool:
    """Match Hub local-node handling: only literal '1' enables AGY permission bypass."""
    source = os.environ if environ is None else environ
    return source.get(SKIP_PERMISSIONS_ENV) == "1"


def decode_thread_id(raw_tid: str) -> str:
    if not isinstance(raw_tid, str) or not raw_tid:
        raise ValueError("Invalid thread identifier")
    tid = unquote(raw_tid, errors="strict")
    if (not tid.strip() or _BAD_TID.search(tid)
            or any(part in ("", ".", "..") for part in tid.split("/"))):
        raise ValueError("Invalid thread identifier")
    return tid


def decode_second_look_request(body: bytes) -> dict:
    if not isinstance(body, (bytes, bytearray)):
        raise ValueError("Expected JSON request body")
    if len(body) > SECOND_LOOK_LIMIT:
        raise AdapterError(413, "payload_too_large", "Second-look request exceeds 16 KiB")
    args = decode_json(bytes(body), max_bytes=SECOND_LOOK_LIMIT)
    if not isinstance(args, dict):
        raise ValueError("Expected a JSON object")
    if not _REQUIRED <= args.keys() or args.keys() - _ALLOWED:
        raise ValueError("Invalid second-look parameters")
    target_adapter_id = validate_adapter_id(args["target_adapter_id"])
    raw_node = args.get("target_node_id")
    target_node_id = None if raw_node is None else validate_node_id(raw_node)
    for flag in _FLAGS:
        if flag in args and type(args[flag]) is not bool:
            raise ValueError(f"Expected boolean for {flag}")
    raw_focus = args.get("focus")
    if raw_focus is None:
        focus = ""
    elif not isinstance(raw_focus, str) or "\0" in raw_focus or len(raw_focus) > MAX_FOCUS_CHARS:
        raise ValueError("focus must be a string of at most 1000 characters")
    else:
        focus = raw_focus.strip()
    return {
        "target_node_id": target_node_id,
        "target_adapter_id": target_adapter_id,
        "focus": focus,
        "include_diff": args.get("include_diff", True),
        "confirm_sensitive": args.get("confirm_sensitive", False),
        "confirm_target": args.get("confirm_target", False),
    }


def classify_read_only_mode(adapter_id: str, metadata=None, *, skip_permissions: bool = False) -> str:
    """Only local metadata without a permission bypass can attest enforcement."""
    if skip_permissions and adapter_id == "agy-acp":
        return "prompt_only"
    if (not isinstance(metadata, dict) or metadata.get("skip_permissions") or metadata.get("is_remote")
            or metadata.get("is_local_embedded") is False):
        return "prompt_only"
    caps = metadata.get("capabilities")
    if isinstance(caps, dict) and (caps.get("skip_permissions") or adapter_id == "agy-acp" and caps.get("approvals") is False):
        return "prompt_only"
    support = metadata.get("policy_support")
    if "policy_support" in metadata:
        return "enforced" if isinstance(support, dict) and support.get("read_only") == "enforced" else "prompt_only"
    if metadata.get("read_only_mode") == "enforced" or (
        isinstance(caps, dict) and caps.get("read_only_enforced") is True
    ):
        return "enforced"
    return "prompt_only"


def clip_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    cut = max_bytes
    while cut > 0 and (raw[cut] & 0xC0) == 0x80:
        cut -= 1
    return raw[:cut].decode("utf-8"), True


def _reply_text(message: dict) -> str:
    text = message.get("text")
    blocks = message.get("blocks")
    if isinstance(text, str) and text.strip():
        # Codex synthesizes a block count for projections without an agent message.
        if not blocks or not re.fullmatch(r"(?:(?:tool call|file change|thinking|text) × \d+(?: · |$))+", text):
            return text
    if not isinstance(blocks, list):
        return ""
    return "".join(b["text"] for b in blocks if isinstance(b, dict)
                   and b.get("kind", b.get("type")) == "text" and isinstance(b.get("text"), str))


def _completion(row: dict) -> bool | None:
    statuses = [row[key] for key in ("status", "turn_status") if key in row]
    if (any(status not in _COMPLETED_STATUSES for status in statuses)
            or row.get("final") is False or row.get("completed") is False
            or any(row.get(key) is True for key in ("running", "streaming", *_FAILED_STATUSES))):
        return False
    if statuses or row.get("final") is True or row.get("completed") is True:
        return True
    return None


def extract_latest_reply(detail: dict) -> str:
    """Only the last assistant row in a closed turn can be its final reply."""
    messages = detail.get("messages")
    if not isinstance(messages, list):
        return ""
    latest = candidate = ""
    turn_id = None
    confirmed = False
    blocked = False
    for message in messages:
        if not isinstance(message, dict):
            blocked = True
            continue
        # Built-in projections can split one turn into many rows without turn IDs.
        current = message.get("turn_id")
        boundary = current != turn_id if current and turn_id else message.get("role") == "user"
        if boundary:
            if candidate and not blocked:
                latest = candidate
            candidate = ""
            turn_id = None
            blocked = False
        turn_id = current or turn_id
        state = _completion(message)
        # A draft row can precede a final answer. A failed turn cannot.
        if state is False and (message.get("role") != "assistant" or "turn_status" in message
                               or message.get("status") in _FAILED_STATUSES
                               or any(message.get(key) is True for key in _FAILED_STATUSES)):
            blocked = True
        if message.get("role") == "assistant":
            text = _reply_text(message) if state is not False else ""
            candidate = text if text.strip() else ""
            confirmed = state is True

    state = _completion(detail)
    if (candidate and not blocked and state is not False
            and (detail.get("running") is False or state is True or confirmed)):
        return candidate
    return latest


def _is_safe_diff_path(name: str, *, strip_prefix: bool = False) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1]
    if strip_prefix and name.startswith(("a/", "b/")):
        name = name[2:]
    if not name or "\\" in name:
        return False
    if is_sensitive_path is not None and is_sensitive_path(name):
        return False
    try:
        _check_name(name)
        return True
    except HandoffError:
        return False


def _diff_git_pair(value: str) -> tuple[str, ...] | None:
    mid = len(value) // 2
    if value.startswith("a/") and value[mid:mid + 3] == " b/" and value[2:mid] == value[mid + 3:]:
        return (value[:mid],)
    pair = re.split(r' (?="?b/)', value, maxsplit=1)
    if len(pair) != 2:
        pair = value.split(" ", 1)
    return tuple(pair) if len(pair) == 2 else None


def _split_diff_sections(patch: str) -> tuple[list[str], bool]:
    if not patch:
        return [], False
    starts = []
    pos = old = new = 0
    for raw_line in patch.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        if (old or new) and line[:1] in (" ", "+", "-"):
            old -= line[:1] != "+"
            new -= line[:1] != "-"
            if min(old, new) < 0:
                return [], True
        elif (old or new) and line.startswith("\\ "):
            pass
        elif hunk := _HUNK_RE.match(line):
            old, new = (int(n or 1) for n in hunk.groups())
        elif line.startswith("diff --git "):
            old = new = 0
            starts.append(pos)
        pos += len(raw_line)
    if not starts:
        return [patch], False
    if starts[0] > 0:
        starts.insert(0, 0)
    return [patch[s:e] for s, e in zip(starts, (*starts[1:], len(patch)))], False


def _section_status(section: str) -> str:
    """Return 'keep', 'binary', or 'unsafe' for one unified-diff section."""
    if not section.strip():
        return "keep"
    if "\0" in section:
        return "binary"
    saw_path = False
    try:
        for line in _headers(section):
            if line == "GIT binary patch" or (
                line.startswith(("Binary files ", "Files ")) and line.endswith(" differ")
            ):
                return "binary"
            if (mode := _MODE_RE.match(line)) and mode[1] not in ("100644", "100755"):
                return "unsafe"
            if rename := _RENAME_RE.match(line):
                if not _is_safe_diff_path(rename[1]):
                    return "unsafe"
                saw_path = True
                continue
            match = _PATH_HEADER_RE.fullmatch(line)
            if not match:
                continue
            header, value = match.groups()
            if header == "diff --git":
                pair = _diff_git_pair(value)
                if pair is None or not all(_is_safe_diff_path(name, strip_prefix=True) for name in pair):
                    return "unsafe"
                saw_path = True
            else:
                name = value.partition("\t")[0]
                if name != "/dev/null":
                    if not _is_safe_diff_path(name, strip_prefix=True):
                        return "unsafe"
                    saw_path = True
    except HandoffError:
        return "unsafe"
    return "keep" if saw_path else "unsafe"


def _filter_raw_diff(raw_diff: str) -> tuple[str, int]:
    sections, malformed = _split_diff_sections(raw_diff)
    if malformed:
        return "", 1
    kept, omitted = [], 0
    for section in sections:
        status = _section_status(section)
        if status == "keep":
            kept.append(section)
        elif status == "unsafe":
            omitted += 1
    return "".join(kept), omitted


def prepare_second_look_diff(
    raw_diff: str = "",
    *,
    files=None,
    already_truncated: bool = False,
    root=None,
    max_bytes: int = MAX_DIFF_BYTES,
) -> tuple[str, bool, list[str], bool]:
    """Strip sensitive paths, keep surviving diff bytes unmodified, warn on suspected secrets."""
    omitted = 0
    parts = []
    if isinstance(files, list) and files:
        for entry in files:
            if not isinstance(entry, dict):
                omitted += 1
                continue
            path, orig = entry.get("path"), entry.get("orig_path")
            if (entry.get("redacted") is True
                    or not _is_safe_diff_path(path)
                    or (orig is not None and not _is_safe_diff_path(orig))):
                omitted += 1
                continue
            chunk = entry.get("diff")
            if isinstance(chunk, str) and chunk:
                filtered, dropped = _filter_raw_diff(chunk)
                omitted += dropped
                if filtered:
                    parts.append(filtered)
        combined = "".join(parts)
    elif isinstance(raw_diff, str) and raw_diff:
        combined, omitted = _filter_raw_diff(raw_diff)
    else:
        combined = ""

    warnings = []
    if omitted:
        warnings.append(f"Omitted {omitted} sensitive or unsafe file(s) from diff.")
    scrub = (lambda value: _clean(value, root)) if root is not None else _clean
    sensitive = bool(combined) and scrub(combined) != combined
    if sensitive:
        warnings.append(_SENSITIVE_DIFF_WARNING)
    clipped, was_clipped = clip_utf8(combined, max_bytes)
    return clipped, bool(already_truncated or was_clipped), warnings, sensitive


def _fence(text: str) -> str:
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", text)), default=2)
    return "`" * max(3, longest + 1)


def build_second_look_prompt(
    *,
    source_node_id: str,
    source_adapter_id: str,
    read_only_mode: str,
    reply_text: str = "",
    diff_text: str = "",
    focus: str = "",
    include_diff: bool = True,
    reply_truncated: bool = False,
    diff_truncated: bool = False,
    branch: str = "",
) -> str:
    mode_line = (
        "Hard read-only mode is enforced by your adapter."
        if read_only_mode == "enforced"
        else "Read-only mode is prompt-only; strictly refrain from modifying files or running mutating commands."
    )
    meta = f"{source_node_id}/{source_adapter_id}"
    if branch:
        meta += f" (branch: {branch})"
    sections = [
        "Perform an independent, strictly read-only Second Look review of the work below.",
        "Do NOT edit files, apply patches, switch branches, create commits, or mutate the repository.",
        mode_line,
        "Report concrete findings (bugs, security/privacy risks, edge cases, regressions, or missing checks).",
        f"Source: {meta}",
    ]
    if focus:
        fence = _fence(focus)
        sections.append(f"## Review focus\n{fence}\n{focus}\n{fence}")
    if reply_text:
        heading = "## Latest completed reply (truncated)" if reply_truncated else "## Latest completed reply"
        fence = _fence(reply_text)
        sections.append(f"{heading}\n{fence}\n{reply_text}\n{fence}")
    else:
        sections.append("## Latest completed reply\n(No completed assistant reply available.)")
    if include_diff:
        if diff_text:
            heading = "## Uncommitted diff (truncated)" if diff_truncated else "## Uncommitted diff"
            fence = _fence(diff_text)
            sections.append(f"{heading}\n{fence}diff\n{diff_text}\n{fence}")
        else:
            sections.append("## Uncommitted diff\n(No uncommitted tracked diff available.)")
    return "\n\n".join(sections)


def _norm_path(value: str) -> str:
    if re.match(r"^[A-Za-z]:[\\/]", value):
        return value.replace("\\", "/").rstrip("/").casefold()
    return os.path.normcase(os.path.realpath(value)) if os.path.isabs(value) else value


def _workspace_list(node, adapter_id: str, json_limit: int) -> list[dict]:
    try:
        status, _, raw = node.request("GET", f"/node/v1/agents/{adapter_id}/workspaces", {}, None)
        if status != 200:
            return []
        data = decode_json(raw, max_bytes=json_limit)
        if isinstance(data, dict):
            data = data.get("workspaces")
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
    except (OSError, ValueError, TypeError, KeyError, AttributeError, http.client.HTTPException, AdapterError):
        return []


def _adapter_metadata(node, adapter_id: str):
    adapters = getattr(node, "adapters", None)
    if isinstance(adapters, dict):
        if adapter_id not in adapters:
            return None, False
        return adapters[adapter_id], True
    if adapters is not None and adapter_id in adapters:
        return {}, True
    return None, False


def _target_snapshot(instance, metadata):
    if not isinstance(instance, str) or not instance.strip() or not isinstance(metadata, dict):
        return None
    return (instance, metadata.get("skip_permissions"), metadata.get("read_only_mode"),
            metadata.get("capabilities"), metadata.get("policy_support"))


def _live_target(node, adapter_id):
    # refresh_adapters validates the paired identity and applies the adapter allowlist.
    try:
        instance, adapters = node.refresh_adapters()
        return _target_snapshot(instance, adapters.get(adapter_id))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, http.client.HTTPException, AdapterError):
        return None


def _target_workspace(source_node_id, target_node_id, source_adapter_id, target_adapter_id,
                      target_node, source_ws_id, source_root, running, json_limit) -> str | None:
    if running or target_node_id != source_node_id or not source_ws_id:
        return None
    rows = _workspace_list(target_node, target_adapter_id, json_limit)
    if target_adapter_id == source_adapter_id:
        for row in rows:
            if row.get("id") == source_ws_id or (
                target_adapter_id == "codex" and isinstance(row.get("path"), str)
                and _norm_path(row["path"]) == _norm_path(source_ws_id)
            ):
                return source_ws_id
    if source_root:
        want = _norm_path(source_root)
        for row in rows:
            if isinstance(row.get("path"), str) and isinstance(row.get("id"), str) and row["id"]:
                if _norm_path(row["path"]) == want:
                    return row["id"]
    return None


def _fit_turn_payload(prompt_kwargs: dict, diff_text: str, diff_truncated: bool,
                      request_id: str, workspace_id: str | None, *, request_read_only: bool) -> tuple[bytes, bool]:
    payload = {"request_id": request_id, "prompt": build_second_look_prompt(
        **prompt_kwargs, diff_text=diff_text, diff_truncated=diff_truncated)}
    if request_read_only:
        payload["execution_policy"] = "read_only"
    if workspace_id is not None:
        payload["workspace_id"] = workspace_id
    encoded = encode_json(payload)
    if len(encoded) <= DEFAULT_MAX_JSON_BYTES or not diff_text:
        return encoded, False
    # Control characters can expand up to 6x in JSON; clip diff by UTF-8 bytes until it fits.
    low, high = 0, len(diff_text.encode("utf-8"))
    while low < high:
        mid = (low + high + 1) // 2
        candidate, _ = clip_utf8(diff_text, mid)
        payload["prompt"] = build_second_look_prompt(
            **prompt_kwargs, diff_text=candidate, diff_truncated=True)
        if len(encode_json(payload)) <= DEFAULT_MAX_JSON_BYTES:
            low = mid
        else:
            high = mid - 1
    candidate, _ = clip_utf8(diff_text, low)
    payload["prompt"] = build_second_look_prompt(
        **prompt_kwargs, diff_text=candidate, diff_truncated=True)
    return encode_json(payload), True


def run_second_look(hub, node_id: str, adapter_id: str, raw_tid: str, body: bytes, *, expected_epoch=None):
    """Execute the Hub-side Second Look flow without modifying the source worktree."""
    from hyperade_hub_gateway.ephemeral import EphemeralNode
    from hyperade_hub_gateway.local import EmbeddedNode, UnavailableNode
    from hyperade_hub_gateway.remote import JSON, JSON_LIMIT, PREFIX, RemoteNode, reply

    source_node_id = validate_node_id(node_id)
    source_adapter_id = validate_adapter_id(adapter_id)
    tid = decode_thread_id(raw_tid)
    args = decode_second_look_request(body)
    target_node_id = args["target_node_id"] or source_node_id
    target_adapter_id = args["target_adapter_id"]

    with hub.write_scope(expected_epoch=expected_epoch, allow_demo=False,
                         demo_error=("forbidden", 403, "Second look is disabled in demo mode")):
        with hub.lock:
            source_node = hub._node(source_node_id, False)
            target_node = hub._node(target_node_id, False)
            remote = not isinstance(target_node, EmbeddedNode)
            if remote:
                target_identity = hub._node_identity(target_node_id, target_node)
                cached_instance = getattr(target_node, "snapshot_instance_id", None)
        for node in (source_node, target_node):
            if isinstance(node, UnavailableNode):
                raise AdapterError(503, "node_agent_unavailable", "Local node agent is unavailable")
            if node is None or isinstance(node, EphemeralNode):
                raise AdapterError(404, "not_found", "Unknown node")
        _, source_ok = _adapter_metadata(source_node, source_adapter_id)
        target_meta, target_ok = _adapter_metadata(target_node, target_adapter_id)
        if not source_ok or not target_ok:
            raise AdapterError(404, "not_found", "Unknown adapter")
        support = target_meta.get("policy_support")
        if isinstance(support, dict) and support.get("read_only") == "unsupported":
            raise AdapterError(400, "unsupported_policy", "Adapter does not support read-only review")

        cross_node = target_node_id != source_node_id
        # Remote status does not attest that AGY permission bypass is disabled.
        skip_active = skip_permissions_enabled() or (target_adapter_id == "agy-acp" and (
            remote or getattr(target_node.app, "_skip_agy_permissions", False) is True
            or target_meta.get("skip_permissions") is True
            or (isinstance(target_meta.get("capabilities"), dict) and target_meta["capabilities"].get("approvals") is False)
        ))
        if (cross_node or skip_active) and not args["confirm_target"]:
            reason = (
                "cross_node_and_skip_permissions" if cross_node and skip_active
                else "cross_node" if cross_node else "skip_permissions"
            )
            return reply({"error": "target_confirmation_required", "reason": reason}, 409)

        def target_changed():
            return reply({"error": "target_confirmation_required", "reason": "target_changed"}, 409)

        expected_session = None
        if remote:
            cached = _target_snapshot(cached_instance, target_meta)
            snapshot = _live_target(target_node, target_adapter_id)
            expected_session = getattr(target_node, "sid", None)
            if not target_identity or not expected_session or not snapshot or snapshot != cached:
                return target_changed()
            read_only_mode = "prompt_only"
        else:
            read_only_mode = classify_read_only_mode(target_adapter_id, target_meta, skip_permissions=skip_active)

        thread_target = f"{PREFIX}/agents/{source_adapter_id}/threads/{quote(tid, safe='')}"
        try:
            read_result, detail = hub.read_agent(source_node_id, source_node, thread_target)
        except (OSError, http.client.HTTPException):
            raise AdapterError(502, "node_transport_failed", "Failed to read source thread") from None
        except (ValueError, TypeError, KeyError, AttributeError):
            if isinstance(source_node, RemoteNode):
                raise AdapterError(502, "invalid_node_response", "Invalid source thread response") from None
            raise
        if read_result[0] != 200:
            return read_result
        if not isinstance(detail, dict):
            raise AdapterError(502, "invalid_node_response", "Invalid source thread response")
        if remote and not cross_node and detail.get("node_instance_id") != snapshot[0]:
            return target_changed()

        source_ws_id = detail.get("workspace_id") if isinstance(detail.get("workspace_id"), str) and detail.get("workspace_id") else None
        source_root = None
        if source_ws_id:
            for row in _workspace_list(source_node, source_adapter_id, JSON_LIMIT):
                if row.get("id") == source_ws_id or (
                    source_adapter_id == "codex" and isinstance(row.get("path"), str)
                    and _norm_path(row["path"]) == _norm_path(source_ws_id)
                ):
                    if isinstance(row.get("path"), str) and row["path"]:
                        source_root = row["path"]
                    break
            if source_root is None and isinstance(source_node, EmbeddedNode):
                resolved = source_node.workspace_path(source_ws_id)
                if resolved is not None:
                    source_root = str(resolved)

        warnings = []
        raw_reply = extract_latest_reply(detail)
        clean_reply = _clean(raw_reply, source_root) if raw_reply else ""
        if clean_reply != raw_reply:
            warnings.append("Redacted latest assistant reply.")
        reply_text, reply_truncated = clip_utf8(clean_reply, MAX_REPLY_BYTES)

        raw_focus = args["focus"]
        clean_focus = _clean(raw_focus, source_root).strip() if raw_focus else ""
        if clean_focus != raw_focus:
            warnings.append("Redacted review focus.")

        diff_text = ""
        diff_truncated = False
        branch = ""
        if args["include_diff"] and source_ws_id:
            query = urlencode({"workspace_id": source_ws_id, "scope": "all", "include_untracked": "0"})
            hub._ensure_node(source_node_id, source_node)
            try:
                diff_status, diff_headers, diff_raw = source_node.request(
                    "GET", f"{PREFIX}/agents/{source_adapter_id}/git/diff?{query}", {}, None,
                )
            except (OSError, http.client.HTTPException):
                raise AdapterError(502, "node_transport_failed", "Failed to read source diff") from None
            except (ValueError, TypeError, KeyError, AttributeError):
                if isinstance(source_node, RemoteNode):
                    raise AdapterError(502, "invalid_node_response", "Invalid source diff response") from None
                raise
            if diff_status != 200:
                return diff_status, diff_headers, diff_raw
            try:
                diff_data = decode_json(diff_raw, max_bytes=JSON_LIMIT)
            except ValueError:
                raise AdapterError(502, "invalid_node_response", "Invalid source diff response") from None
            if not isinstance(diff_data, dict):
                raise AdapterError(502, "invalid_node_response", "Invalid source diff response")
            if isinstance(diff_data.get("branch"), str):
                branch = _clean(diff_data["branch"].strip(), source_root)
            diff_text, diff_truncated, diff_warnings, sensitive = prepare_second_look_diff(
                diff_data.get("diff") or "",
                files=diff_data.get("files"),
                already_truncated=diff_data.get("truncated") is True,
                root=source_root,
                max_bytes=MAX_DIFF_BYTES,
            )
            warnings.extend(diff_warnings)
            if sensitive and not args["confirm_sensitive"]:
                return reply({"error": "sensitive_confirmation_required", "warnings": warnings}, 409)

        target_ws_id = _target_workspace(
            source_node_id, target_node_id, source_adapter_id, target_adapter_id,
            target_node, source_ws_id, source_root, detail.get("running") is True, JSON_LIMIT,
        )
        prompt_kwargs = {
            "source_node_id": source_node_id,
            "source_adapter_id": source_adapter_id,
            "read_only_mode": read_only_mode,
            "reply_text": reply_text,
            "focus": clean_focus,
            "include_diff": args["include_diff"],
            "reply_truncated": reply_truncated,
            "branch": branch,
        }
        # The legacy read_only_enforced capability alone does not imply support for a new wire field.
        request_read_only = (support.get("read_only") in ("enforced", "prompt_only") if isinstance(support, dict)
                             else target_meta.get("read_only_mode") == read_only_mode == "enforced")
        turn_body, fit_truncated = _fit_turn_payload(
            prompt_kwargs, diff_text, diff_truncated, "sl-" + token_hex(16), target_ws_id,
            request_read_only=request_read_only,
        )
        turn_headers = {"Content-Type": JSON, "Content-Length": str(len(turn_body))}
        if remote:
            if _live_target(target_node, target_adapter_id) != snapshot:
                return target_changed()
            with hub.lock:
                if hub._node_identity(target_node_id) != target_identity:
                    return target_changed()
        try:
            turn_status, turn_resp_headers, turn_raw = hub.task_request(
                target_node_id, target_node, f"{PREFIX}/agents/{target_adapter_id}/turns",
                turn_headers, turn_body, expected_epoch=expected_epoch, expected_session=expected_session,
            )
        except AdapterError as exc:
            if remote and exc.code == "node_changed":
                return target_changed()
            raise
        except (OSError, http.client.HTTPException):
            raise AdapterError(502, "node_transport_failed", "Failed to start review thread") from None
        except (ValueError, TypeError, KeyError, AttributeError):
            if isinstance(target_node, RemoteNode):
                raise AdapterError(502, "invalid_node_response", "Invalid review turn response") from None
            raise
        if not 200 <= turn_status < 300:
            return turn_status, turn_resp_headers, turn_raw
        try:
            receipt = decode_json(turn_raw, max_bytes=JSON_LIMIT)
        except ValueError:
            raise AdapterError(502, "invalid_node_response", "Invalid review turn receipt") from None
        if not isinstance(receipt, dict) or receipt.get("accepted") is False:
            raise AdapterError(409, "turn_rejected", "Target adapter rejected the review turn")
        if remote and receipt.get("node_instance_id") != snapshot[0]:
            return target_changed()
        review_thread_id = receipt.get("thread_id")
        if not isinstance(review_thread_id, str) or not review_thread_id.strip():
            raise AdapterError(502, "invalid_node_response", "Target adapter did not return a thread ID")

    return reply({
        "review_node_id": target_node_id,
        "review_adapter_id": target_adapter_id,
        "review_thread_id": review_thread_id,
        "read_only_mode": read_only_mode,
        "truncated": bool(reply_truncated or diff_truncated or fit_truncated),
        "warnings": warnings,
    }, 201)
