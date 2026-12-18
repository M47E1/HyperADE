"""Observed Hub outcomes only. Reset reminders never change the counters."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Lock

_LIMIT = 16 << 10
_ISO_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?"
    r"(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _metrics(turns):
    durations = [row["duration_ms"] for row in turns]
    known = durations and all(type(ms) is int and ms >= 0 for ms in durations)
    successes = sum(row["state"] == "DONE" for row in turns)
    return {"turns": len(turns), "duration_ms": sum(durations) if known else None,
            "success_rate": successes / len(turns) if turns else None}


def _summary(turns, now):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=today.weekday())
    start, midnight, end = week.timestamp(), today.timestamp(), now.timestamp()
    groups = {}
    for row in turns:
        if row["state"] in ("DONE", "ABORTED") and start <= row["finished_at"] <= end:
            groups.setdefault((row["node_id"], row["adapter_id"]), []).append(row)

    def periods(rows):
        return {"today": _metrics([r for r in rows if r["finished_at"] >= midnight]),
                "week": _metrics(rows)}

    return {"as_of": now.isoformat(), **periods([r for rows in groups.values() for r in rows]),
            "groups": [{"node_id": node, "adapter_id": engine, **periods(rows)}
                       for (node, engine), rows in sorted(groups.items())]}


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _schedules(raw):
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    if not isinstance(data, dict) or data.keys() != {"reset_schedules"}:
        raise ValueError
    rows = data["reset_schedules"]
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError
    labels = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"label", "reset_at"}:
            raise ValueError
        label, when = row["label"], row["reset_at"]
        if (not isinstance(label, str) or not 1 <= len(label) <= 80 or not label.isprintable()
                or label.strip() != label or label in labels or not isinstance(when, str)
                or not _ISO_TIME.fullmatch(when)):
            raise ValueError
        datetime.fromisoformat(when.replace("Z", "+00:00"))
        labels.add(label)
    return data


def _path(directory):
    base = Path(directory)
    info = base.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError
    path = base / "schedules.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError
    return path, info


def register_hub(ctx):
    lock = Lock()

    def summary(_req):
        usage = getattr(ctx, "usage_turns", None)
        return _summary(usage() if usage else [], datetime.now(timezone.utc))

    def schedules(req):
        if len(req.body) > _LIMIT:
            return 413, {"error": "payload_too_large"}
        if req.method == "POST":
            try:
                data = _schedules(req.body)
            except (ValueError, RecursionError):
                return 400, {"error": "invalid_schedules"}
        if not ctx.data_dir:
            if req.method == "GET":
                return {"reset_schedules": []}
            return 503, {"error": "storage_unavailable"}
        with lock:
            try:
                path, info = _path(ctx.data_dir)
                if req.method == "GET":
                    if info is None:
                        return {"reset_schedules": []}
                    with path.open("rb") as stream:
                        if info.st_size > _LIMIT or not os.path.samestat(info, os.fstat(stream.fileno())):
                            raise OSError
                        raw = stream.read(_LIMIT + 1)
                    if len(raw) > _LIMIT:
                        raise OSError
                    return _schedules(raw)
                temp = NamedTemporaryFile(dir=path.parent, delete=False)
                try:
                    with temp:
                        temp.write(req.body)
                    os.replace(temp.name, path)
                except OSError:
                    Path(temp.name).unlink(missing_ok=True)
                    raise
                return data
            except (OSError, ValueError, RecursionError):
                return 503, {"error": "storage_unavailable"}

    ctx.route("GET", "summary", summary)
    ctx.route("GET", "schedules", schedules)
    ctx.route("POST", "schedules", schedules)
