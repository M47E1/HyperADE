"""Prompt checks for native approvals. Standalone adapters and nodes ship without the Hub store."""

import re

from hyperade_adapter_base import AdapterError
from hyperade_adapter_base.blocks import redact


# Supplement the shared credential redactor with the inbox's key and login-prompt rules.
_SENSITIVE_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"refresh[_-]?token|private[_-]?key|passphrase|authorization|cookie|set[_-]?cookie|"
    r"credential|client[_-]?secret|session[_-]?key|session[_-]?id|oauth|otp|mfa|pin)(?:$|[_-])"
)
_CREDENTIAL_PROMPT = re.compile(
    r"""(?ix)
    (?<![\w-])[\w-]*(?:(?:refresh|session)[_-]?key|passphrase)\b["']?\s*[:=]\s*\S
    | /oauth2?/(?:authorize|token|login|device)\b | /auth/(?:login|authorize|callback|device)\b
    | /(?:login|signin|sign-in)(?:\?|[#/\s]|$)
    | [?&](?:client_secret|access_token|id_token|refresh_token|api_key|apikey
              |oauth_token|password|passwd|code_verifier|auth_token)=
    | \b(?:paste|enter|provide|input|type|submit|supply|share|send|give\s+me)\s+
      (?:(?:your|the|an?|new|my)\s*)?(?:[\w-]+\s+){0,2}
      (?:api[\s_-]?key|access[\s_-]?token|refresh[\s_-]?token|auth[\s_-]?token|bearer[\s_-]?token
        |personal\s+access\s+token|token|secret(?:[\s_-]?key)?|password|passwd|passphrase
        |credentials?|private[\s_-]?key|cookie|otp|one[\s-]time[\s-](?:code|password|pin)
        |verification\s+code|login\s+code|2fa|mfa|session[\s_-]?key|client[\s_-]?secret)\b
    | \b(?:please\s+(?:sign\s+in|log\s+in)\s+(?:at|via|to|with|here)
        |sign\s+in\s+with\s+(?:google|github|oauth|sso|microsoft|apple)
        |open\s+(?:this\s+)?(?:url|link)\s+to\s+(?:sign\s+in|log\s+in|authenticate|authorize)
        |device\s+activation\s+code)\b
    """
)


def has_secret(value):
    if isinstance(value, str):
        return bool(_CREDENTIAL_PROMPT.search(value)) or redact(value) != value
    if isinstance(value, list):
        if value and all(isinstance(part, str) for part in value) and has_secret(" ".join(value)):
            return True
        return any(map(has_secret, value))
    if isinstance(value, dict):
        return value.get("isSecret") is True or bool(value.get("has_secret")) or any(
            (_SENSITIVE_KEY.search(key) and isinstance(item, str) and item) or has_secret(item)
            for key, item in value.items()
        )
    return False


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def has_prompt_content(payload):
    """A request ID, method name or question ID alone is not a reviewable prompt."""
    method = payload.get("method")
    command = payload.get("command")
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        command = " ".join(command)
    if method == "item/commandExecution/requestApproval":
        return _text(command)
    questions = payload.get("questions")
    if method == "item/tool/requestUserInput" or questions:
        return isinstance(questions, list) and bool(questions) and all(
            isinstance(q, dict) and _text(q.get("question"))
            and (method != "item/tool/requestUserInput" or _text(q.get("id"))) for q in questions
        )
    fields = ("summary", "message", "reason", "text", "body", "title", "grantRoot")
    if method == "item/fileChange/requestApproval":
        return any(_text(payload.get(k)) for k in ("reason", "grantRoot", "summary", "message"))
    tool_call = payload.get("tool_call")
    has_tool = isinstance(tool_call, dict) and any(
        _text(tool_call.get(k)) for k in ("title", "command", "summary", "description", "message", "reason", "path")
    )
    options = payload.get("options")
    has_option = isinstance(options, list) and any(
        isinstance(opt, dict) and any(_text(opt.get(k)) for k in ("name", "label", "title", "kind")) for opt in options
    )
    return _text(command) or any(_text(payload.get(k)) for k in fields) or has_tool or has_option


def blocked_prompt(payload):
    return bool(payload.get("filtered") or payload.get("truncated") or payload.get("has_secret")
                or not has_prompt_content(payload))


def require_reviewable(payload):
    if not isinstance(payload, dict) or blocked_prompt(payload) or has_secret(payload):
        raise AdapterError(403, "filtered_decision_blocked", "This prompt can only be declined or cancelled")
