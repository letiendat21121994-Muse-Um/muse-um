#!/usr/bin/env bash
# muse-daemon-watch.sh — Kiểm tra daemon muse-um mỗi 60 giây.
#
# Cách dùng (một lần kiểm tra; vòng lặp do cron/systemd gọi lại, hoặc --loop):
#   hooks/muse-daemon-watch.sh [--loop]
#
#   - Chạy `daemon status --json`.
#   - Để daemon còn sống tự nối lại; khôi phục nếu PID chết, heartbeat quá
#     hạn hoặc daemon không phản hồi.
#     (quy trình khôi phục, PROTOCOL.md §13 / hướng dẫn gốc mục 10).
#   - Nếu file hooks.disabled tồn tại (đang khôi phục) -> im lặng, exit 0.
#
# Lệnh client: .venv/bin/python -m tools.muse_client (chạy từ repo root).

set -u

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}"
DISABLED_FILE="$STATE_DIR/hooks.disabled"
RECOVER_SCRIPT="$REPO_DIR/hooks/recover-daemon.sh"

LOOP=0
for arg in "$@"; do
    case "$arg" in
        --loop) LOOP=1 ;;
        *) echo "muse-daemon-watch: unknown option: $arg" >&2; exit 2 ;;
    esac
done

source "$REPO_DIR/hooks/watch-cycle.sh"
watch_init MUSE_UM_DAEMON_WATCH_INTERVAL_S muse-daemon-watch 60 || exit $?

check_once() {
    if [ -f "$DISABLED_FILE" ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') daemon-watch: hooks disabled, skipping"
        return 0
    fi

    STATUS_OUT="$(cd "$REPO_DIR" && "$CLIENT_PY" -m tools.muse_client daemon status --json 2>/dev/null)"
    STATUS_RC=$?

    if [ "$STATUS_RC" -eq 0 ]; then
        HEALTH="$(printf '%s\n' "$STATUS_OUT" | "$CLIENT_PY" -c '
import json, sys
s = json.load(sys.stdin)
if s.get("alive") is not True or s.get("stale") is not False:
    sys.exit(1)
if s.get("connected") and s.get("room_joined") and s.get("catchup_complete"):
    print("connected: true")
else:
    print("daemon running; leaving reconnect to daemon")
' 2>/dev/null)"
        if [ -n "$HEALTH" ]; then
            echo "$(date '+%Y-%m-%d %H:%M:%S') daemon-watch: $HEALTH"
            return 0
        fi
    fi

    echo "$(date '+%Y-%m-%d %H:%M:%S') daemon-watch: daemon not responding, running recovery"
    if [ ! -x "$RECOVER_SCRIPT" ]; then
        echo "daemon-watch: recover script not found/executable: $RECOVER_SCRIPT" >&2
        return 1
    fi
    "$RECOVER_SCRIPT"
    return $?
}

watch_run check_once
