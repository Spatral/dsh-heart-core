#!/bin/sh
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$HERE/.." && pwd)
if [ -f "$ROOT/switches.env" ]; then set -a; . "$ROOT/switches.env"; set +a; fi
mkdir -p "$ROOT/state"
exec env V2_SOCK="${V2_SOCK:-$ROOT/state/v2.sock}" python3 "$HERE/server.py"
