#!/bin/sh
set -eu

root=$(CDPATH= cd "$(dirname "$0")/../.." && pwd -P)
packages=$root/packages
python=${HYPERADE_PYTHON:-python3}
mode=demo
open=no
for arg do
    case "$arg" in
        --local) mode=local ;;
        --open) open=yes ;;
        *) printf '%s\n' 'Usage: sh start-demo.sh [--local] [--open]' >&2; exit 2 ;;
    esac
done

export XDG_STATE_HOME="$root/data/quickstart/$mode"
PYTHONPATH="$packages/hub-gateway:$packages/node-agent:$packages/protocol:$packages/loopback-auth"
PYTHONPATH="$PYTHONPATH:$packages/mesh-auth:$packages/drop-v2:$packages/artifact-sandbox"
PYTHONPATH="$PYTHONPATH:$packages/notify:$packages/git-diff:$packages/git-ops:$packages/state-store:$packages/qr-svg:$packages/ops-dx:$packages/ephemeral-worker"
PYTHONPATH="$PYTHONPATH:$packages/adapters/base:$packages/adapters/codex:$packages/adapters/claude-code"
export PYTHONPATH="$PYTHONPATH:$packages/adapters/acp:$packages/adapters/pi-rpc:$packages/adapters/dsh"

if [ "$open" = yes ]; then
    exec "$python" -B -X utf8 -S -c "import sys, webbrowser; from hyperade_loopback_auth import browser_ticket; sys.exit(not webbrowser.open('http://127.0.0.1:18089/?ticket=' + browser_ticket()))"
fi
set -- --listen 127.0.0.1:18089 --data-dir "$XDG_STATE_HOME"
if [ "$mode" = demo ]; then set -- "$@" --demo; fi
if [ -f "$packages/web-ui/dist/index.html" ]; then set -- "$@" --web-dist "$packages/web-ui/dist"; fi
printf 'Starting HyperADE (%s) on http://127.0.0.1:18089/; run this script with --open in a second terminal.\n' "$mode"
exec "$python" -B -X utf8 -S -m hyperade_hub_gateway "$@"
