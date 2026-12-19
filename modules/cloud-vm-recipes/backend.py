"""Render POSIX shell recipes for an already verified local worker. Never run them."""

import ipaddress
import json
import re

_PROVIDERS = {
    "runpod": ("RunPod", "Start a GPU Pod with a terminal and open its private shell."),
    "vastai": ("Vast.ai", "Choose an SSH-capable GPU offer and connect to the rented instance."),
    "lambda": ("Lambda", "Launch a GPU instance with your SSH key and connect to that instance."),
}
_STEPS = (
    "Use Python 3.10+ and a private terminal. Keep the inference server on 127.0.0.1:8000.",
    "Create a short-lived compute invitation on your Hub. Transfer worker.py and verify its SHA-256 against worker_sha256.",
    "In the verified directory, substitute HUB_NODE_ID and HUB_PUBLIC_KEY from the invitation. Check the HTTPS endpoint.",
    "Run once. Enter the one-time invite only at the hidden prompt. Check Fleet, then stop the worker and release the VM when done.",
)
# Keep the real invitation out of the rendered command, shell history and OS
# argument list. The worker's CLI still receives all four required arguments.
_LAUNCH = (
    'import getpass,runpy,sys,warnings; warnings.simplefilter("error",getpass.GetPassWarning); '
    'sys.argv=sys.argv[1:]; '
    'sys.argv[-1]=getpass.getpass(sys.argv[-1]+": "); '
    'runpy.run_path("worker.py",run_name="__main__")'
)


_HEX_TOKEN = re.compile(r"[0-9a-fA-F]{64}")


def _card(provider):
    name, first = _PROVIDERS[provider]
    return {"provider": provider, "name": name, "steps": [first, *_STEPS]}


def _quoted(value):
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _hub_url(value):
    match = re.fullmatch(r"https://(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?((?:/[a-zA-Z0-9._~-]+)*/?)", value)
    if not match or len(value) > 2048:
        raise ValueError
    host, port, path = match.groups()
    if (port and not 1 <= int(port) <= 65535) or any(seg in (".", "..") for seg in path.split("/")):
        raise ValueError
    if host.startswith("["):
        ipaddress.IPv6Address(host[1:-1])
    elif len(host) > 253 or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                    for label in host.split(".")):
        raise ValueError
    return value.rstrip("/")


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _render(req):
    if len(req.body) > 4096:
        return 413, {"error": "payload_too_large"}
    try:
        data = json.loads(req.body.decode("utf-8"), object_pairs_hook=_object)
        if (not isinstance(data, dict) or data.keys() - {"provider", "hub_url", "invite_token", "gpu", "region"}
                or not all(isinstance(v, str) and v.isprintable() and v == v.strip() for v in data.values())
                or any(_HEX_TOKEN.search(v) for v in data.values())):
            raise ValueError
        hub = _hub_url(data.get("hub_url", ""))
        token = data.get("invite_token", "<INVITE_TOKEN>")
        gpu, region = data.get("gpu", ""), data.get("region", "")
        if (not re.fullmatch(r"<[A-Z][A-Z0-9_]{0,31}>", token) or len(gpu) > 64 or len(region) > 64
                or "provider" in data and data["provider"] not in _PROVIDERS):
            raise ValueError
    except (ValueError, RecursionError):
        return 400, {"error": "invalid_recipe_parameters"}

    cards = []
    for provider in ([data["provider"]] if "provider" in data else _PROVIDERS):
        card = _card(provider)
        label = " / ".join(v for v in (card["name"], gpu, region) if v)
        card["command"] = (
            f"python3 -I -B -S -c {_quoted(_LAUNCH)} worker.py --endpoint-url {_quoted(hub)} "
            f"--hub-node-id '<HUB_NODE_ID>' --hub-public-key '<HUB_PUBLIC_KEY>' "
            f"--provider {_quoted(label)} --invite-token {_quoted(token)}"
        )
        cards.append(card)
    return {"recipes": cards}


def register_hub(ctx):
    ctx.route("GET", "recipes", lambda _req: {"recipes": [_card(p) for p in _PROVIDERS]})
    ctx.route("POST", "render", _render)
