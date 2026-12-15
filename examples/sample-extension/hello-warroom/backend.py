"""Two Hub routes, one Node route, and a non-blocking telemetry registration."""

import json
from time import monotonic


def register_hub(ctx):
    ctx.route("GET", "ping", lambda request: {"ok": True, "extension": ctx.ext_id})

    def echo(request):
        try:
            value = json.loads(request.body)
            if isinstance(value, (dict, list)):
                json.dumps(value, allow_nan=False).encode("utf-8")
                return value
        except (ValueError, RecursionError):
            pass
        return 400, {"error": "invalid_json"}

    ctx.route("POST", "echo", echo)


def register_node(ctx):
    started = monotonic()

    def sample():
        return {"status": "sample", "uptime_seconds": round(monotonic() - started, 3)}

    ctx.register_telemetry(sample)
    ctx.route("GET", "info", lambda request: {"node_id": ctx.node_id, "extension": ctx.ext_id, **sample()})
