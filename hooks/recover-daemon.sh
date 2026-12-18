#!/usr/bin/env bash
# recover-daemon.sh — Tắt hook, khôi phục daemon và luôn bật lại hook.
# Không cần mã pair: daemon tự đăng nhập bằng tài khoản đã lưu.

set -u

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}"
DISABLED_FILE="$STATE_DIR/hooks.disabled"

if [ -x "$REPO_DIR/.venv/bin/python" ]; then
    CLIENT_PY="$REPO_DIR/.venv/bin/python"
else
    CLIENT_PY="python3"
fi

# Tắt cả 2 hook; luôn bật lại kể cả khi khôi phục thất bại.
mkdir -p "$STATE_DIR" || exit 1
if ! (set -C; : > "$DISABLED_FILE") 2>/dev/null; then
    if [ -f "$DISABLED_FILE" ]; then
        echo "recover-daemon: hooks already disabled ($DISABLED_FILE); skipping recovery" >&2
        exit 1
    fi
    echo "recover-daemon: could not pause hooks" >&2
    exit 1
fi
trap 'rm -f "$DISABLED_FILE"' EXIT
trap 'exit 1' HUP INT TERM

(cd "$REPO_DIR" && "$CLIENT_PY" -m tools.muse_client daemon restart)
RC=$?
if [ "$RC" -eq 0 ]; then
    SYNC_OUT="$(cd "$REPO_DIR" && "$CLIENT_PY" -m tools.muse_client room sync --json)" &&
        "$CLIENT_PY" -c 'import json, sys; s = json.load(sys.stdin); sys.exit(not (s.get("ok") and s.get("source") == "daemon"))' <<< "$SYNC_OUT"
    RC=$?
fi
if [ "$RC" -ne 0 ]; then
    echo "Hint: APP_OFFLINE means the Panel on the host is offline; restart the Panel, then retry. No pair code needed." >&2
fi
exit "$RC"
