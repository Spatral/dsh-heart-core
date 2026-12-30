#!/bin/sh
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$HERE/.." && pwd)
if [ -f "$ROOT/switches.env" ]; then set -a; . "$ROOT/switches.env"; set +a; fi
mkdir -p "$HERE/state"
LOCK="$HERE/state/memory2.lock"
if command -v flock >/dev/null 2>&1; then
    exec flock -n -F "$LOCK" env MEMORYD_WRITE="${MEMORYD_WRITE:-1}" \
        MEM_DB="${MEM_DB:-$HERE/state/memories.db}" \
        MEMORYD_STATE="${MEMORYD_STATE:-$HERE/state}" \
        python3 "$HERE/server.py"
fi
exec env MEMORYD_WRITE="${MEMORYD_WRITE:-1}" \
    MEM_DB="${MEM_DB:-$HERE/state/memories.db}" \
    MEMORYD_STATE="${MEMORYD_STATE:-$HERE/state}" \
    python3 "$HERE/server.py"
