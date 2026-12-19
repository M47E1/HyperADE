"""HyperADE readiness, launch, and Drop attachment helpers."""


def startup_path(path, *, registry=False, extension_root=False):
    """Check every component before a Hub or Node touches a startup location."""
    import os
    from pathlib import Path

    from hyperade_artifact_sandbox.policy import sensitive_segment

    def check(part):
        name = part.partition(":")[0].rstrip(" .").casefold()
        if not name or not part.isprintable() or name in (".bashrc", ".zshrc") or sensitive_segment(name):
            raise PermissionError("Protected startup location")

    path = Path(path).absolute()
    checked = path.parent if registry and path.name == "nodes.json" else path
    for part in checked.parts[1:]:
        check(part)
    if os.name == "nt":
        from hyperade_loopback_auth._windows import check_existing_path
        check_existing_path(checked, check, extension_root=extension_root)
    return path
