#!/usr/bin/env bash
set -euo pipefail

if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    cd "$(dirname "${BASH_SOURCE[0]}")/.."
else
    cd "$(git rev-parse --show-toplevel)"
fi

fail() { echo "update-client: $*" >&2; exit 1; }
CHECK=0
FETCH=1
PIP=1
REF=origin/main
while [ "$#" -gt 0 ]; do
    case "$1" in
        --check) CHECK=1 ;;
        --skip-fetch) FETCH=0 ;;
        --skip-pip) PIP=0 ;;
        --ref) [ "$#" -ge 2 ] || fail "--ref requires a value"; REF="$2"; shift ;;
        *) fail "unknown option: $1" ;;
    esac
    shift
done

if [ "$FETCH" -eq 1 ]; then
    git fetch origin
fi
CURRENT="$(git rev-parse HEAD)"
TARGET="$(git rev-parse --verify --end-of-options "${REF}^{commit}")" || fail "unknown ref: $REF"
BEHIND="$(git rev-list --count "$CURRENT..$TARGET")"
printf 'client_commit: %s\ntarget (%s): %s\ncommits_behind: %s\n' "$CURRENT" "$REF" "$TARGET" "$BEHIND"
if [ "$BEHIND" -gt 0 ]; then
    echo "update-client: client is behind $REF by $BEHIND commit(s)" >&2
fi
if [ "$CHECK" -eq 1 ]; then
    exit 0
fi

[ -z "$(git status --porcelain --untracked-files=no)" ] || fail "save tracked changes before updating"
git symbolic-ref -q HEAD >/dev/null || fail "check out a client branch before updating"
git merge-base --is-ancestor "$CURRENT" "$TARGET" || fail "branch cannot fast-forward to $REF"

CLIENT_PY=python3
if [ -x .venv/bin/python ]; then
    CLIENT_PY="$PWD/.venv/bin/python"
elif [ "$PIP" -eq 1 ]; then
    fail "create the client .venv first (or pass --skip-pip)"
fi
STATE_DIR="${MUSE_UM_STATE_DIR:-$HOME/.cache/muse-um}"
DISABLED_FILE="$STATE_DIR/hooks.disabled"
[ -s "$STATE_DIR/account.token" ] || fail "no saved account token in $STATE_DIR"
if ! (set -C; : > "$DISABLED_FILE") 2>/dev/null; then
    fail "cannot pause hooks ($DISABLED_FILE); check for recovery or another update"
fi
trap 'rm -f "$DISABLED_FILE"' EXIT
trap 'exit 1' HUP INT TERM

client() { "$CLIENT_PY" -m tools.muse_client "$@"; }
if ! STOP_OUT="$(client daemon stop 2>&1)"; then
    [[ "$STOP_OUT" == *"daemon is not running"* ]] || fail "$STOP_OUT"
fi
if ! git merge --ff-only "$TARGET"; then
    client daemon start || true
    fail "fast-forward failed; attempted to resume the existing daemon"
fi
if [ "$PIP" -eq 1 ] && ! "$CLIENT_PY" -m pip install -r requirements.txt; then
    client daemon start || true
    fail "dependency installation failed; attempted to resume the daemon"
fi
client daemon restart --preserve-session
SYNC_OUT="$(client room sync --json)"
client daemon status --json | "$CLIENT_PY" -c '
import json, sys
status, sync = json.load(sys.stdin), json.loads(sys.argv[1])
if not (all(status.get(k) is True for k in ("alive", "connected", "room_joined", "catchup_complete"))
        and sync.get("ok") is True and sync.get("source") == "daemon"
        and type(sync.get("last_seq")) is int and type(sync.get("cursor")) is int
        and sync["cursor"] >= sync["last_seq"]):
    sys.exit("update-client: could not verify connected daemon and room cursor")
print("connected: true, room_joined: true, seq: {last_seq}, cursor: {cursor}".format(**sync))
' "$SYNC_OUT"
