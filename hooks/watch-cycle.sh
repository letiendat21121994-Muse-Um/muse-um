#!/usr/bin/env bash

watch_init() {
    local override="$1"
    WATCH_NAME="$2"
    WATCH_INTERVAL="${!override:-$3}"
    if ! [[ "$WATCH_INTERVAL" =~ ^[0-9]+([.][0-9]+)?$ && "$WATCH_INTERVAL" =~ [1-9] ]]; then
        echo "$override must be a positive number of seconds" >&2
        return 2
    fi
    if [ -x "$REPO_DIR/.venv/bin/python" ]; then
        CLIENT_PY="$REPO_DIR/.venv/bin/python"
    else
        CLIENT_PY="python3"
    fi
}

watch_cycle_start() {
    WATCH_STARTED="$("$CLIENT_PY" - "$STATE_DIR" "$WATCH_NAME" "$WATCH_INTERVAL" "$LOOP" <<'PY'
import datetime
import json
import sys
import time
from pathlib import Path

directory, name, interval, loop = sys.argv[1:]
started = time.monotonic()
path = Path(directory) / (name + ".log")
path.parent.mkdir(parents=True, exist_ok=True)
previous = None
with path.open("a+b") as log:
    log.seek(max(0, log.tell() - 4096))
    lines = log.read().splitlines()
    if lines:
        try:
            previous = json.loads(lines[-1])["monotonic_s"]
        except (ValueError, KeyError):
            pass
    entry = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mode": "loop" if loop == "1" else "once",
        "configured_interval_s": float(interval),
        "actual_interval_s": round(started - previous, 3) if previous is not None and previous <= started else None,
        "monotonic_s": started,
    }
    log.write((json.dumps(entry) + "\n").encode())
print(started)
PY
)"
}

watch_wait() {
    "$CLIENT_PY" -c 'import sys, time; time.sleep(max(0, float(sys.argv[1]) + float(sys.argv[2]) - time.monotonic()))' \
        "$WATCH_STARTED" "$WATCH_INTERVAL"
}

watch_run() {
    if [ "$LOOP" -eq 1 ]; then
        while true; do
            watch_cycle_start || return
            "$1"
            watch_wait || return
        done
    else
        watch_cycle_start && "$1"
    fi
}
