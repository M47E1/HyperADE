"""HyperADE readiness, launch, and Drop attachment helpers."""


def startup_path(path, *, registry=False):
    """Check every component before a Hub or Node touches a startup location."""
    from pathlib import Path

    from hyperade_artifact_sandbox.policy import sensitive_segment

    path = Path(path).absolute()
    checked = path.parent if registry and path.name == "nodes.json" else path
    for part in checked.parts[1:]:
        name = part.partition(":")[0].rstrip(" .").casefold()
        if not name or not part.isprintable() or name in (".bashrc", ".zshrc") or sensitive_segment(name):
            raise PermissionError("Protected startup location")
    return path
