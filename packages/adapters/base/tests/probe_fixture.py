"""Real subprocess fixtures that accept only preflight/version messages."""

import os
from pathlib import Path
import shlex
import sys


def cli(root, name, mode):
    script = root / (name + ".py")
    log = root / (name + ".log")
    script.write_text(f"MODE = {mode!r}\nLOG = {str(log)!r}\n" + """
import json, sys, time
args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as out:
    def note(value):
        print(json.dumps(value), file=out, flush=True)
    note(args)
    if MODE == "slow":
        time.sleep(30)
    if MODE == "broken":
        print("fixture-sensitive-output", file=sys.stderr)
        sys.exit(2)
    if args == ["--version"]:
        print("fixture 1.0")
        sys.exit(0)
    if MODE == "version-only":
        sys.exit(2)
    if args == ["auth", "status"]:
        if MODE == "legacy":
            print("unknown command")
            sys.exit(1)
        print(json.dumps({"loggedIn": MODE != "login"}))
        sys.exit(MODE == "login")
    codex = args[:1] == ["app-server"]
    for line in sys.stdin:
        call = json.loads(line)
        if args == ["--mode", "rpc"]:
            assert call["type"] == "get_state"
            note(call["type"])
            print(json.dumps({"id": call["id"], "type": "response", "command": "get_state",
                              "success": True, "data": {"isStreaming": False}}), flush=True)
            continue
        method = call["method"]
        note(method)
        if method == "initialized" and codex:
            continue
        response = {"jsonrpc": "2.0", "id": call["id"]}
        if method == "initialize":
            if MODE == "login" and not codex:
                response["error"] = {"code": -32000, "message": "authentication required"}
            else:
                response["result"] = {"protocolVersion": 1}
        elif codex and method == "account/read" and MODE == "legacy":
            response["error"] = {"code": -32601, "message": "unsupported"}
        elif codex and method == "account/read":
            response["result"] = {"account": None if MODE == "login" else {"type": "fixture"}, "requiresOpenaiAuth": True}
        elif codex and method == "model/list":
            response["result"] = {"data": []}
        else:
            raise AssertionError("Unexpected RPC: " + method)
        print(json.dumps(response), flush=True)
""", encoding="utf-8")
    exe = str(Path(sys.executable).resolve())
    if os.name == "nt":
        wrapper = root / (name + ".cmd")
        wrapper.write_text(f'@"{exe}" -B -S "{script}" %*\n', encoding="utf-8")
    else:
        wrapper = root / name
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(exe)} -B -S {shlex.quote(str(script))} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o700)
    return wrapper, log
