"""Read-only Windows inbound rule hints, not a reachability test."""

import os
import re
import subprocess
import sys


_FIELDS = {"已启用": "enabled", "方向": "direction", "协议": "protocol",
           "本地端口": "localport", "操作": "action"}
_ACTIONS = {"allow": "allowed", "允许": "allowed", "block": "blocked", "阻止": "blocked"}
_MESSAGES = {
    "allowed": ("A matching inbound allow rule is enabled.", "Check its network profile and address scope if needed."),
    "blocked": ("A matching inbound block rule is enabled.", "Review its scope in Windows Defender Firewall."),
    "missing": ("No matching enabled inbound rule found.", "Check the listener ports in Windows Defender Firewall."),
    "unknown": ("Could not determine the inbound rule status.", "Review inbound rules in Windows Defender Firewall."),
}


def _matches_port(value, ports):
    for token in value.split(","):
        match = re.fullmatch(r"([0-9]{1,5})(?:-([0-9]{1,5}))?", token.strip())
        if match and any(int(match[1]) <= port <= int(match[2] or match[1]) for port in ports):
            return True
    return False


def _rule_status(text, ports):
    # Match fields within a single rule. Never infer an action from a name,
    # a remote port, or an adjacent unrelated rule.
    text = text.casefold()
    blocks = re.split(r"(?m)^[ \t]*(?:rule name|规则名称)[ \t]*[:：]", text)[1:]
    if not blocks:
        return "missing" if text.strip() == "no rules match the specified criteria." else "unknown"
    actions = set()
    for block in blocks:
        name, _, body = block.partition("\n")
        fields = {}
        for line in body.splitlines():
            key, sep, value = line.replace("：", ":", 1).partition(":")
            if sep:
                key = "".join(key.split())
                key = _FIELDS.get(key, key)
                if key in fields and key in _FIELDS.values():
                    return "unknown"
                fields[key] = value.strip()
        port = fields.get("localport", "")
        if port in ("", "any", "任何", "*"):
            if not re.search(r"\bhyperade\b", name, re.ASCII):
                continue
        elif not _matches_port(port, ports):
            continue
        enabled, direction, protocol = (fields.get(k) for k in ("enabled", "direction", "protocol"))
        if enabled in ("no", "否") or direction in ("out", "出", "出站") or protocol in ("udp", "17"):
            continue
        if (enabled not in ("yes", "是") or direction not in ("in", "入", "入站")
                or protocol not in ("tcp", "6", "any", "任何")):
            return "unknown"
        actions.add(_ACTIONS.get(fields.get("action"), "unknown"))
    if not actions:
        return "missing"
    return actions.pop() if len(actions) == 1 else "unknown"


def probe_firewall(ports=(18089, 18090)):
    if os.name != "nt" and sys.platform != "win32":
        return {"supported": False, "status": "not_applicable", "detail": "", "hint": ""}
    status = "unknown"
    try:
        # Pin the system binary rather than searching the working directory.
        result = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=all"],
            executable=os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "netsh.exe"),
            shell=False, timeout=5, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="oem", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0 and result.stdout:
            status = _rule_status(result.stdout, ports)
    except (OSError, subprocess.SubprocessError):
        pass
    detail, hint = _MESSAGES[status]
    return {"supported": True, "status": status, "detail": detail, "hint": hint}
