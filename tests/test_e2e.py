#!/usr/bin/env python3
"""End-to-end test for muse-um — runs the REAL Relay, Panel and clients.

    .venv/bin/python tests/test_e2e.py [--keep-logs]

What it does (see PROTOCOL.md for the contract each step checks):
  1. Starts the Relay on a free loopback port, waits for GET /health -> 200.
  2. Starts the Panel (root_dir = a temp sandbox), waits for
     GET /api/status -> panel_online true.
  3. Creates 2 accounts via the Panel HTTP API, creates a pair code for each.
  4. pair/login for 2 demo clients (each with its own MUSE_UM_STATE_DIR),
     daemon start for both, waits for connected: true.
  5. room create + invite + join; post/reply back and forth.
  6. room list --limit N returns the OLDEST N messages (PROTOCOL.md §4).
  7. invoke with EXACT result shapes (app/panel.py):
     write_file -> {"path","size","mode"}; read_file ->
     {"path","offset","length","total_size","encoding","content"};
     file_info -> {"path","type","size","mtime"}; list_dir ->
     {"path","entries":[{"name","type","size"?,"mtime"}]}; search ->
     {"query","matches":[{"path","line","text"}],"truncated"};
     edit_file -> {"path","replaced":1}; create_dir -> {"path","created":true};
     copy/move/rename -> {"src","dest"}; delete_file -> {"path","deleted":true};
     organise_preview -> {"path","total_files","groups","truncated"};
     run_command (short commands only) -> {"id","status":"finished",
     "stdout","stderr","returncode"}.
  8. daemon status never leaks secret values (PROTOCOL.md §15 wins over
     §11): it prints `root_id: set` (or empty) and `session: active`/`none`;
     the test asserts no root_*/ses_* value appears in its output. The
     current root_id is obtained only by invoking with a stale root and
     parsing it from the BAD_MESSAGE (PROTOCOL.md §6); the CLI retries
     once automatically.
  9. With the daemon stopped, `room list` still works (local file only)
     and CLI `invoke` still works (it opens its own WS and logs in with
     the saved token).
 10. Chunked upload of a ~600 KB file + SHA-256 verification on read-back
     (read_file encoding="base64" -> result["content"]).
 11. Healthy/stale/invalid-session restart, backup collisions, durable rejoin
     after a status rewrite, and recover-daemon.sh hook re-enabling.
 12. Unreachable Relay: login retries keep the daemon alive, status exposes
     errors/attempts, restart timeout is JSON, and stop interrupts backoff.
 13. Unix IPC endpoint/framing, deterministic Windows pipe names, and
     Windows service module import without pywin32 on Linux.
  14. GET /health -> 200 (re-checked at the end).
  15. Restart Relay with both daemons alive and verify durable room state.
  16. Replay offline messages once and check both hook cadences.

Every step prints [PASS]/[FAIL]; the exit code is non-zero if any step
fails. All child processes are terminated and temp dirs removed on exit.

Confirmed from the real code (read before writing these asserts):
  * Panel: app/panel.py — entry `python app/panel.py` / `python -m app.panel`;
    tool result shapes as in step 7 above; write_file needs `content` (or
    `content_base64`) + `mode`; edit_file args `old`/`new` and requires
    exactly one occurrence; search args `query` (+ `path`,
    `case_sensitive`, `recursive`); sandbox escape -> FORBIDDEN
    "path escapes sandbox"; run_command over 5 s returns
    {"status":"running"} and there is NO poll yet — so this test only
    uses short commands (echo) and asserts stdout/returncode; the
    coordinator will add a poll convention later.
  * Client: tools/muse_client/cli.py — `invoke` prints the tool result
    dict as JSON; `daemon status` prints `connected:`/`room_joined:` plus
    the masked `root_id: set`/empty and `session: active`/`none` lines;
    `room list` reads the local queue file only; CLI `invoke` logs in
    over its own WebSocket, so it works even when the daemon is down.
  * `daemon status` is checked only for `connected: true` /
    `room_joined: true` — never for root_id/session_id values.

Still assumed (the test fails loudly instead of guessing silently):
  * Relay entry point: `python -m relay.main` (relay/main.py was not
    present yet when this test was written).
  * How the Relay forwards a Panel invoke failure (ok:false
    invoke_result): as {"type":"error","code":...} or as an
    invoke_result with ok:false. Error-case asserts below accept either
    shape; the root-mismatch case is asserted strictly per PROTOCOL.md §6
    (Relay MUST return an error with the exact message).

Secrets (login tokens) are kept in memory only and NEVER printed.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

if os.name != "nt":
    import fcntl

REPO_ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

RELAY_URL: str
WS_URL: str
MSG_RE = re.compile(r"msg_[0-9a-f]{16}")
ROOM_RE = re.compile(r"room_conn_[0-9a-f]{16}")
ROOT_RE = re.compile(r"root_[0-9a-f]{8}")
SES_RE = re.compile(r"ses_[0-9a-f]{16}")
BAD_ROOT_RE = re.compile(
    r"root_id '([^']+)' does not match the open root '([^']+)'"
)

KEEP_LOGS = "--keep-logs" in sys.argv
PANEL_KEY = secrets.token_urlsafe(32)
INVOKE_KEY = secrets.token_urlsafe(32)
admin_token = None

# ---------------------------------------------------------------- steps ---
results: list[tuple[str, bool, str]] = []


def step(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""),
          flush=True)
    return ok


def summary() -> int:
    failed = [r for r in results if not r[1]]
    print(f"\n==== E2E summary: {len(results) - len(failed)}/{len(results)} passed ====",
          flush=True)
    for name, ok, detail in results:
        if not ok:
            print(f"  FAILED: {name} — {detail}", flush=True)
    return 1 if failed else 0


def tail(text: str, n: int = 300) -> str:
    return text.strip()[-n:]


# ---------------------------------------------------------------- http ----
def http_json(method: str, path: str, body: dict | None = None,
              timeout: float = 10.0, *, authenticated=True, headers=None) -> tuple[int, dict]:
    url = RELAY_URL + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if authenticated and admin_token:
        req.add_header("Authorization", f"Bearer {admin_token}")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return e.code, {"raw": raw}
    except Exception as e:  # connection refused etc.
        return 0, {"error": str(e)}


def wait_for(fn, timeout: float, interval: float = 0.5, desc: str = ""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last


# ---------------------------------------------------------------- procs ---
procs: list[subprocess.Popen] = []


def start_proc(argv: list[str], env: dict, log_path: Path, cwd: Path = REPO_ROOT):
    log_f = open(log_path, "ab")
    p = subprocess.Popen(argv, cwd=str(cwd), env=env,
                         stdout=log_f, stderr=subprocess.STDOUT)
    procs.append(p)
    return p


def stop_all():
    for p in procs:
        if p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
    procs.clear()


# ---------------------------------------------------------------- client --
def client_env(state_dir: Path) -> dict:
    env = dict(os.environ)
    env["MUSE_UM_RELAY_URL"] = RELAY_URL
    env["MUSE_UM_STATE_DIR"] = str(state_dir)
    env["RELAY_INVOKE_KEY"] = INVOKE_KEY
    return env


def run_client(state_dir: Path, *args: str, timeout: float = 60.0,
               extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = client_env(state_dir)
    if extra_env:
        env.update(extra_env)
    return subprocess.run([PY, "-m", "tools.muse_client", *args],
                          cwd=str(REPO_ROOT), env=env, timeout=timeout,
                          capture_output=True, text=True)


def check_client_update(tmp, state_dir):
    publish = tmp / "update-origin"
    checkout = tmp / "update-checkout"
    publish.mkdir()
    git_env = dict(os.environ, GIT_AUTHOR_NAME="E2E", GIT_AUTHOR_EMAIL="e2e@example.invalid",
                   GIT_COMMITTER_NAME="E2E", GIT_COMMITTER_EMAIL="e2e@example.invalid")

    def git(directory, *args):
        return subprocess.check_output(["git", *args], cwd=directory, text=True,
                                       env=git_env, stderr=subprocess.PIPE).strip()

    git(publish, "init", "--initial-branch=main")
    shutil.copytree(REPO_ROOT / "tools", publish / "tools",
                    ignore=shutil.ignore_patterns("__pycache__"))
    git(publish, "add", "tools")
    git(publish, "commit", "-m", "Install client")
    git(tmp, "clone", str(publish), str(checkout))
    (publish / "hooks").mkdir()
    shutil.copy2(REPO_ROOT / "hooks" / "update-client.sh", publish / "hooks")
    git(publish, "add", "hooks/update-client.sh")
    git(publish, "commit", "-m", "Add client updater")
    git(checkout, "fetch", "origin")
    updater = git(checkout, "show", "origin/main:hooks/update-client.sh")
    (checkout / ".venv").symlink_to(Path(PY).parent.parent, target_is_directory=True)
    env = client_env(state_dir)
    env.pop("PYTHONPATH", None)

    def update(*args):
        return subprocess.run(["bash", "-s", "--", "--skip-fetch", "--skip-pip", *args],
                              input=updater, cwd=checkout, env=env, capture_output=True,
                              text=True, timeout=80)

    files = ("account.token", "room-queue.jsonl", "room-cursors.json",
             "room-watch-state.json", "connection.json")
    before = {name: (state_dir / name).read_bytes() for name in files
              if (state_dir / name).exists()}
    session_path = state_dir / "session.json"
    session = json.loads(session_path.read_text())
    session["update_e2e_marker"] = True
    session_path.write_text(json.dumps(session))
    backups = set(state_dir.glob("session.json.bak-*"))
    old_commit = git(checkout, "rev-parse", "HEAD")
    check = update("--check")
    step("old checkout bootstrap warns it is behind without moving HEAD",
         check.returncode == 0 and "behind origin/main by 1 commit(s)" in check.stderr
         and git(checkout, "rev-parse", "HEAD") == old_commit)
    (state_dir / "hooks.disabled").touch()
    try:
        blocked = update()
        step("updater refuses to take over an existing hook pause",
             blocked.returncode != 0 and "cannot pause hooks" in blocked.stderr
             and (state_dir / "hooks.disabled").exists()
             and git(checkout, "rev-parse", "HEAD") == old_commit)
    finally:
        (state_dir / "hooks.disabled").unlink()

    result = update()
    current = json.loads(session_path.read_text())
    step("update fast-forwards and verifies connected, room_joined and seq without pairing",
         result.returncode == 0
         and git(checkout, "rev-parse", "HEAD") == git(publish, "rev-parse", "HEAD")
         and re.search(r"connected: true, room_joined: true, seq: (\d+), cursor: \1", result.stdout)
         and current.get("update_e2e_marker") is True
         and all(current[k] == session[k] for k in ("account_id", "room_id", "relay_url"))
         and set(state_dir.glob("session.json.bak-*")) == backups
         and all((state_dir / name).read_bytes() == data for name, data in before.items())
         and not (state_dir / "hooks.disabled").exists(),
         f"update rc={result.returncode}" +
         (f" — {tail(result.stdout + result.stderr)}" if result.returncode else ""))


def invoke_cli_json(state_dir: Path, tool: str, args: dict,
                    timeout: float = 60.0,
                    extra_args: tuple[str, ...] = ()) -> tuple[int, dict | None, str]:
    """Run CLI invoke; return (rc, parsed_result_dict_or_None, raw_text).

    The CLI prints the tool result dict as JSON (cli.py cmd_invoke), so
    the result shape can be asserted exactly (see app/panel.py)."""
    r = run_client(state_dir, "invoke", "--tool", tool, "--args",
                   json.dumps(args), *extra_args, timeout=timeout)
    parsed = None
    try:
        parsed = json.loads(r.stdout)
    except ValueError:
        parsed = None
    return r.returncode, parsed, r.stdout + r.stderr


def error_reply_info(reply: dict) -> tuple[str, str] | None:
    """Normalize an invoke failure reply to (code, message), or None.

    The Relay may forward a Panel failure either as {"type":"error",
    "code","message"} or as an invoke_result with ok:false (the Panel
    puts code+error in that payload). Accept both shapes."""
    if reply.get("type") == "error":
        return reply.get("code"), reply.get("message", "")
    if reply.get("type") == "invoke_result" and reply.get("ok") is False:
        return reply.get("code") or "BAD_MESSAGE", \
            reply.get("error") or str(reply.get("result"))
    return None


def daemon_connected(state_dir: Path) -> bool:
    """True if `daemon status` (or daemon-status.json) says connected: true."""
    try:
        out = run_client(state_dir, "daemon", "status", timeout=15.0)
        text = out.stdout + out.stderr
        if re.search(r"connected:\s*true", text):
            return True
    except Exception:
        pass
    try:
        st = json.loads((state_dir / "daemon-status.json").read_text())
        return bool(st.get("connected"))
    except Exception:
        return False


def daemon_room_joined(state_dir: Path) -> bool:
    try:
        out = run_client(state_dir, "daemon", "status", timeout=15.0)
        return bool(re.search(r"room_joined:\s*true", out.stdout + out.stderr))
    except Exception:
        return False


def wait_daemon_connected(state_dir: Path, timeout: float = 60.0) -> bool:
    return bool(wait_for(lambda: daemon_connected(state_dir), timeout,
                         interval=2.0))


def wait_queue_contains(state_dir: Path, msg_id: str, timeout: float = 20.0) -> bool:
    q = state_dir / "room-queue.jsonl"
    def _check():
        try:
            return msg_id in q.read_text(errors="replace")
        except Exception:
            return False
    return bool(wait_for(_check, timeout, interval=0.5))


def check_hook_cadence(tmp: Path) -> None:
    state = tmp / "watch-cadence"
    state.mkdir()
    (state / "hooks.disabled").touch()
    watchers = (("muse-room-watch", "MUSE_UM_ROOM_WATCH_INTERVAL_S", 5, 0.3),
                ("muse-daemon-watch", "MUSE_UM_DAEMON_WATCH_INTERVAL_S", 60, 0.5))

    def cycles(name):
        path = state / (name + ".log")
        try:
            return [json.loads(line) for line in path.read_text().splitlines()]
        except (FileNotFoundError, ValueError):
            return []

    running = []
    try:
        for name, key, default, interval in watchers:
            argv = ["bash", str(REPO_ROOT / "hooks" / (name + ".sh"))]
            env = client_env(state)
            env.pop(key, None)
            once = subprocess.run(argv, env=env, timeout=5, capture_output=True)
            entries = cycles(name)
            step(f"{name}: defaults to {default}s in one-shot mode",
                 once.returncode == 0 and len(entries) == 1
                 and entries[0]["mode"] == "once"
                 and entries[0]["configured_interval_s"] == default)
            p = subprocess.Popen([*argv, "--loop"], env={**env, key: str(interval)},
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            running.append((p, name, interval))

        def loop_cycles(name):
            entries = [entry for entry in cycles(name) if entry["mode"] == "loop"]
            return entries[1:3] if len(entries) >= 3 else None

        for _, name, interval in running:
            entries = wait_for(lambda: loop_cycles(name), 5, interval=0.05)
            step(f"{name}: logs measured start-to-start loop cadence with override",
                 bool(entries) and all(entry["timestamp"]
                     and entry["configured_interval_s"] == interval
                     and interval - 0.03 <= entry["actual_interval_s"] <= interval + 0.25
                     for entry in entries))
    finally:
        for p, _, _ in running:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=5)

    (state / "hooks.disabled").unlink()
    ids = [f"test-message-{i}" for i in range(201)]
    (state / "room-queue.jsonl").write_text("".join(
        json.dumps({"id": msg_id, "author_account_id": "test-author"}) + "\n"
        for msg_id in ids
    ))
    argv = ["bash", str(REPO_ROOT / "hooks" / "muse-room-watch.sh")]
    first = subprocess.run(argv, env=client_env(state), timeout=5, capture_output=True, text=True)
    second = subprocess.run(argv, env=client_env(state), timeout=5, capture_output=True, text=True)
    step("room watcher does not wake again for delivered messages outside its 200-ID window",
         first.returncode == second.returncode == 0
         and first.stdout.split() == ["WAKE", *ids] and not second.stdout)


# ------------------------------------------------------------- raw WS -----
async def _ws_rpc(ws, msg: dict, timeout: float = 30.0) -> dict:
    await ws.send(json.dumps(msg))
    deadline = time.time() + timeout
    while time.time() < deadline:
        raw = await asyncio.wait_for(ws.recv(), timeout=deadline - time.time())
        data = json.loads(raw)
        if data.get("id") == msg.get("id"):
            return data
        # server pushes (room_message) are ignored here
    raise TimeoutError(f"no reply to {msg.get('type')} within {timeout}s")


async def _ws_wait_invoke_reply(ws, timeout: float = 30.0) -> dict:
    """Wait for the next invoke_result/error after an invoke.

    The reply is matched by TYPE, not by request id: the Panel's
    invoke_result carries the Panel's invoke_id, and the Relay may not
    echo the client's request id (see client.py _on_message). The test
    only ever has one invoke in flight, so the next invoke_result/error
    is the answer to it. Room pushes are ignored."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        raw = await asyncio.wait_for(ws.recv(), timeout=deadline - time.time())
        data = json.loads(raw)
        if data.get("type") in ("invoke_result", "error"):
            return data
    raise TimeoutError("no invoke_result within 30s")


async def ws_login_and_invoke(token: str, root_id: str, tool: str,
                              args: dict) -> tuple[dict, dict]:
    """Log in over a raw WebSocket with `token`, invoke once, return
    (login_result, invoke_reply). The WS session is throwaway: the socket is
    simply closed afterwards (no `close` on the live daemon sessions)."""
    import websockets
    async with websockets.connect(WS_URL, max_size=1_048_576,
                                  additional_headers={"X-Muse-Invoke": INVOKE_KEY}) as ws:
        login = await _ws_rpc(ws, {"type": "login", "id": "t-login",
                                   "token": token, "via_account_login": True})
        await ws.send(json.dumps({"type": "invoke", "id": "t-invoke",
                                  "root_id": root_id, "tool": tool,
                                  "args": args}))
        reply = await _ws_wait_invoke_reply(ws)
        return login, reply


async def ws_room_history(token: str, room_id: str) -> list[dict]:
    import websockets
    async with websockets.connect(WS_URL) as ws:
        login = await _ws_rpc(ws, {"type": "login", "id": "history-login",
                                   "token": token, "via_account_login": True})
        if login.get("type") != "login_result":
            return []
        response = await _ws_rpc(ws, {"type": "room_list", "id": "history-list",
                                      "room_id": room_id})
        return response.get("messages", [])


async def ws_pair_code_rejected(code: str) -> bool:
    import websockets
    async with websockets.connect(WS_URL) as ws:
        reply = await _ws_rpc(ws, {"type": "pair", "id": "restart-pair", "code": code})
        return reply.get("type") == "error" and reply.get("code") == "BAD_MESSAGE"


async def ws_credential(method, **fields):
    import websockets
    async with websockets.connect(WS_URL) as ws:
        return await _ws_rpc(ws, {"type": method, "id": "credential", **fields})


async def ws_close_account(token, state_path):
    import websockets
    async with websockets.connect(WS_URL) as ws:
        login = await _ws_rpc(ws, {"type": "login", "id": "close-login", "token": token})
        if login.get("type") != "login_result":
            return False, False
        backup = state_path.with_suffix(".test-backup")
        state_path.rename(backup)
        state_path.mkdir()
        try:
            failed = await _ws_rpc(ws, {"type": "close", "id": "close-fails"})
        finally:
            state_path.rmdir()
            backup.rename(state_path)
        reply = await _ws_rpc(ws, {"type": "close", "id": "close-account"})
        return failed.get("code") == "STATE_UNAVAILABLE", reply.get("type") == "close_result"


# ---------------------------------------------------------------- main ----
def select_relay_port() -> int:
    override = os.environ.get("MUSE_UM_TEST_RELAY_URL")
    if override:
        url = urllib.parse.urlsplit(override)
        if not url.port or override != f"http://127.0.0.1:{url.port}":
            raise ValueError("MUSE_UM_TEST_RELAY_URL must be http://127.0.0.1:<port>")
        return url.port
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> int:
    global admin_token, RELAY_URL, WS_URL
    port = select_relay_port()
    RELAY_URL = f"http://127.0.0.1:{port}"
    WS_URL = f"ws://127.0.0.1:{port}"
    os.environ["no_proxy"] = "127.0.0.1"
    tmp = Path(tempfile.mkdtemp(prefix="muse-um-e2e-"))
    root_dir = tmp / "demo-root"
    root_dir.mkdir()
    log_dir = tmp / "logs"
    log_dir.mkdir()
    state_a = tmp / "state-a"
    state_b = tmp / "state-b"
    state_a.mkdir()
    state_b.mkdir()
    print(f"temp dir: {tmp} (removed on exit unless --keep-logs)", flush=True)
    print(f"relay: {RELAY_URL}  root_dir: {root_dir}", flush=True)

    relay = panel = None
    try:
        connection_tests = subprocess.run(
            [PY, "-m", "unittest", "discover", "-v", "-s", "tests", "-p", "test_connection.py"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=90,
        )
        step("managed connection incident simulations", connection_tests.returncode == 0,
             connection_tests.stderr.strip() if connection_tests.returncode else "")

        # --- 1. Relay ------------------------------------------------------
        relay_argv = None
        if (REPO_ROOT / "relay" / "main.py").exists():
            relay_argv = [PY, "-m", "relay.main"]
        if relay_argv is None:
            step("relay start", False,
                 "relay/main.py not found — Relay not built yet")
            return summary()
        relay_state_path = tmp / "relay-state.json"
        relay_env = dict(os.environ, RELAY_HOST="127.0.0.1", RELAY_PORT=str(port),
                         RELAY_TLS_CERT="", RELAY_TLS_KEY="", PYTHONPATH=str(REPO_ROOT),
                         RELAY_STATE_FILE=str(relay_state_path), RELAY_HISTORY_LIMIT="6",
                         RELAY_MAX_TOKENS_PER_ACCOUNT="2", RELAY_AUDIT_LIMIT="3",
                         RELAY_PANEL_KEY=PANEL_KEY, RELAY_INVOKE_KEY=INVOKE_KEY,
                         RELAY_WEB_ORIGIN=RELAY_URL, RELAY_WEB_ALLOW_HTTP="1")
        bootstrap = subprocess.run([PY, "-m", "relay.bootstrap", "owner", "--name", "E2E owner"],
                                   env=relay_env, capture_output=True, text=True, check=True)
        admin_token = bootstrap.stdout.split("Token (shown once): ", 1)[1].strip()
        relay = start_proc(relay_argv, relay_env, log_dir / "relay.log")
        ok = bool(wait_for(
            lambda: relay.poll() is None and http_json("GET", "/health", authenticated=False)[0] == 200,
            30, 0.5))
        if not step("relay start + GET /health -> 200", ok,
                    "relay did not answer /health within 30s; see logs/relay.log"
                    if not ok else ""):
            return summary()

        # --- 2. Panel ------------------------------------------------------
        panel_argv = None
        panel_override = os.environ.get("MUSE_UM_TEST_PANEL_CMD")
        if panel_override:
            panel_argv = panel_override.split()
        else:
            for cand in ([PY, "app/panel.py"], [PY, "-m", "app.panel"],
                         [PY, "app/main.py"], [PY, "-m", "app.main"]):
                target = cand[1] if cand[1] != "-m" else None
                mod = cand[2] if cand[1] == "-m" else None
                exists = False
                if target and (REPO_ROOT / target).exists():
                    exists = True
                if mod and (REPO_ROOT / Path(*mod.split("."))).with_suffix(".py").exists():
                    exists = True
                if exists:
                    panel_argv = cand
                    break
        if panel_argv is None:
            step("panel start", False,
                 "no Panel entry point found (looked for app/main.py, "
                 "app/panel.py, app.main, app.panel; override with "
                 "MUSE_UM_TEST_PANEL_CMD) — Panel not built yet")
            return summary()
        env = dict(os.environ, MUSE_UM_ROOT_DIR=str(root_dir),
                   MUSE_UM_RELAY_URL=RELAY_URL, PYTHONPATH=str(REPO_ROOT), RELAY_PANEL_KEY=PANEL_KEY)
        panel = start_proc(panel_argv, env, log_dir / "panel.log")
        ok = bool(wait_for(
            lambda: http_json("GET", "/api/status")[1].get("panel_online") is True,
            30, 0.5))
        if not step("panel start + /api/status panel_online=true", ok,
                    "panel did not come online within 30s; see logs/panel.log"
                    if not ok else ""):
            return summary()

        # --- 3. Two accounts + pair codes via HTTP API --------------------
        accounts = {}
        for name in ("Demo A", "Demo B"):
            code_http, acc = http_json("POST", "/api/accounts", {"name": name, "role": "admin"})
            good = code_http == 200 and acc.get("account_id", "").startswith("acc_") \
                and acc.get("token")
            step(f"create account {name} via POST /api/accounts", good,
                 f"HTTP {code_http}" if not good else acc["account_id"])
            if not good:
                return summary()
            accounts[name] = acc
        acc_a, acc_b = accounts["Demo A"], accounts["Demo B"]

        codes = {}
        for name, acc in (("A", acc_a), ("B", acc_b)):
            code_http, pair = http_json("POST", "/api/pair",
                                        {"account_id": acc["account_id"]})
            good = code_http == 200 and re.fullmatch(r"[A-HJ-NP-Z2-9]{8}",
                                                      pair.get("code", "")) \
                and pair.get("expires_in") == 300
            step(f"pair code for account {name}", good,
                 f"HTTP {code_http}, missing or invalid pair response" if not good
                 else "code issued (8 chars, 300s)")
            if not good:
                return summary()
            codes[name] = pair["code"]

        # --- 4. pair + daemon start for both clients -----------------------
        for name, state in (("A", state_a), ("B", state_b)):
            try:
                r = run_client(state, "pair", "--code", codes[name])
            except subprocess.TimeoutExpired:
                step(f"client {name}: pair --code", False, "pair command timed out")
                return summary()
            if not step(f"client {name}: pair --code", r.returncode == 0,
                        f"pair command exited {r.returncode}" if r.returncode != 0 else ""):
                return summary()
            r = run_client(state, "daemon", "start")
            if not step(f"client {name}: daemon start", r.returncode == 0,
                        tail(r.stdout + r.stderr) if r.returncode != 0 else ""):
                return summary()
            ok = wait_daemon_connected(state, timeout=60)
            if not step(f"client {name}: daemon connected:true", ok,
                        "" if ok else "daemon did not connect within 60s"):
                return summary()

        # --- 4b. daemon status must not leak secret values (§15) ----------
        # It prints `root_id: set` (or empty) and `session: active`/`none`,
        # NEVER the root_id/session_id values. Only connected:/room_joined:
        # are asserted as values.
        r = run_client(state_a, "daemon", "status", timeout=15.0)
        status_text = r.stdout + r.stderr
        root_line = re.search(r"^root_id: *(set)?\s*$", status_text, re.M)
        leak = bool(ROOT_RE.search(status_text) or SES_RE.search(status_text))
        no_leak_ok = (not leak and "session: active" in status_text
                      and root_line is not None)
        step("daemon status leaks no root_id/session_id values",
             no_leak_ok, "" if no_leak_ok else tail(status_text))

        # --- 5. room create + invite + join --------------------------------
        r = run_client(state_a, "room", "create", "--name", "e2e-room")
        m = ROOM_RE.search(r.stdout + r.stderr)
        room_id = m.group(0) if m else ""
        if not step("room create (client A)", bool(room_id),
                    (r.stdout + r.stderr).strip()[-300:] if not room_id else room_id):
            return summary()
        # NOTE: create does NOT join at the daemon/CLI level (daemon.py:
        # the create handler returns the room_id without setting the
        # daemon's current room; the Relay does add the creator as a
        # member, but `room post` checks the daemon's room). The creator
        # must explicitly join before posting — same as every other member.
        r = run_client(state_a, "room", "join", "--room-id", room_id)
        if not step("room join (client A, the creator)", r.returncode == 0,
                    (r.stdout + r.stderr).strip()[-300:] if r.returncode != 0 else ""):
            return summary()
        r = run_client(state_a, "room", "invite", "--room-id", room_id,
                       "--account-id", acc_b["account_id"])
        if not step("room invite B", r.returncode == 0,
                    (r.stdout + r.stderr).strip()[-300:] if r.returncode != 0 else ""):
            return summary()
        r = run_client(state_b, "room", "join", "--room-id", room_id)
        if not step("room join (client B)", r.returncode == 0,
                    (r.stdout + r.stderr).strip()[-300:] if r.returncode != 0 else ""):
            return summary()
        ok = wait_for(lambda: daemon_room_joined(state_b), 30, 1.0)
        step("client B: room_joined:true", bool(ok),
             "" if ok else "B did not report room_joined within 30s")

        # --- 6. post / reply back and forth --------------------------------
        r = run_client(state_a, "room", "post", "--text", "hello from A")
        m = MSG_RE.search(r.stdout + r.stderr)
        post_a = m.group(0) if m else ""
        if not step("room post (A)", bool(post_a),
                    (r.stdout + r.stderr).strip()[-300:] if not post_a else post_a):
            return summary()
        ok = wait_queue_contains(state_b, post_a)
        step("B receives A's post in room-queue.jsonl", ok,
             "" if ok else f"{post_a} not in B queue within 20s")
        if not ok:
            return summary()
        r = run_client(state_b, "room", "list", "--limit", "10")
        step("B room list sees A's post", post_a in (r.stdout + r.stderr),
             "" if post_a in (r.stdout + r.stderr) else (r.stdout + r.stderr).strip()[-300:])
        r = run_client(state_b, "room", "reply", "--id", post_a,
                       "--text", "hi from B")
        m = MSG_RE.search(r.stdout + r.stderr)
        reply_b = m.group(0) if m else ""
        if not step("room reply (B -> A)", bool(reply_b),
                    (r.stdout + r.stderr).strip()[-300:] if not reply_b else reply_b):
            return summary()
        ok = wait_queue_contains(state_a, reply_b)
        step("A receives B's reply in room-queue.jsonl", ok,
             "" if ok else f"{reply_b} not in A queue within 20s")
        if not ok:
            return summary()
        r = run_client(state_a, "room", "reply", "--id", reply_b,
                       "--text", "ack from A")
        m = MSG_RE.search(r.stdout + r.stderr)
        reply_a2 = m.group(0) if m else ""
        step("room reply (A -> B)", bool(reply_a2),
             (r.stdout + r.stderr).strip()[-300:] if not reply_a2 else reply_a2)
        if not reply_a2:
            return summary()

        # --- 7. room list --limit N returns the OLDEST N -------------------
        extra = []
        for text in ("oldest-check-1", "oldest-check-2", "oldest-check-3"):
            r = run_client(state_a, "room", "post", "--text", text)
            m = MSG_RE.search(r.stdout + r.stderr)
            if m:
                extra.append(m.group(0))
        ok = len(extra) == 3 and wait_queue_contains(state_b, extra[-1])
        step("post 3 more messages (A)", ok, "" if ok else "posts failed")
        if not ok:
            return summary()
        # Live room history (including B's own reply_b) is, in time order:
        #   post_a, reply_b, reply_a2, extra[0], extra[1], extra[2]
        r = run_client(state_b, "room", "list", "--limit", "2")
        found = MSG_RE.findall(r.stdout + r.stderr)
        step("room list --limit 2 returns OLDEST 2 (live, includes own messages)",
             found[:2] == [post_a, reply_b],
             f"got {found[:2]}, expected [{post_a}, {reply_b}]")
        # B's local queue (foreign messages only) is, in time order:
        #   post_a, reply_a2, extra[0], extra[1], extra[2]
        r_local = run_client(state_b, "room", "list", "--local", "--limit", "2")
        found_local = MSG_RE.findall(r_local.stdout + r_local.stderr)
        step("room list --local --limit 2 returns OLDEST 2 from local queue",
             found_local[:2] == [post_a, reply_a2],
             f"got {found_local[:2]}, expected [{post_a}, {reply_a2}]")

        # --- 8. invoke: exact result shapes (app/panel.py) ---------------
        # BOOTSTRAP: no root-id has ever been stored in this fresh state
        # dir, so a plain invoke fails before sending ("no root_id
        # available", client.py). The documented bootstrap is one invoke
        # with an explicit bogus --root-id: the Relay answers BAD_MESSAGE
        # naming the current root, the client parses it, saves it, and
        # retries once — which succeeds. From then on the stored root is
        # used. (Sandbox is still empty, so list_dir "." is [].)
        r = run_client(state_a, "invoke", "--tool", "list_dir", "--args",
                       json.dumps({"path": "."}),
                       "--root-id", "root_00000000")
        try:
            boot_res = json.loads(r.stdout)
        except ValueError:
            boot_res = None
        if not step("bootstrap root-id: invoke with bogus --root-id retries once",
                    r.returncode == 0 and boot_res == {"path": ".",
                                                       "entries": []},
                    tail(r.stdout + r.stderr)
                    if r.returncode != 0 else f"res={boot_res}"):
            return summary()
        # CLI invoke prints the tool result dict as JSON (cli.py), so each
        # shape below is asserted exactly. "hello e2e\n" is 10 bytes.
        rc, res, raw = invoke_cli_json(
            state_a, "write_file",
            {"path": "hello.txt", "mode": "create", "content": "hello e2e\n"})
        if not step("invoke write_file hello.txt",
                    rc == 0 and res == {"path": "hello.txt", "size": 10,
                                        "mode": "create"},
                    f"rc={rc} res={res}" if rc != 0 or res != {"path": "hello.txt", "size": 10, "mode": "create"} else ""):
            return summary()
        rc, res, raw = invoke_cli_json(state_a, "read_file",
                                       {"path": "hello.txt"})
        if not step("invoke read_file -> exact shape + content",
                    rc == 0 and isinstance(res, dict)
                    and res.get("content") == "hello e2e\n"
                    and res.get("total_size") == 10
                    and res.get("length") == 10
                    and res.get("offset") == 0
                    and res.get("encoding") == "text",
                    f"rc={rc} res={res}"):
            return summary()
        rc, res, raw = invoke_cli_json(state_a, "file_info",
                                       {"path": "hello.txt"})
        if not step("invoke file_info -> exact shape",
                    rc == 0 and isinstance(res, dict)
                    and res.get("path") == "hello.txt"
                    and res.get("type") == "file"
                    and res.get("size") == 10 and "mtime" in res,
                    f"rc={rc} res={res}"):
            return summary()
        rc, res, raw = invoke_cli_json(state_a, "list_dir", {"path": "."})
        step("invoke list_dir -> entries contain hello.txt",
             rc == 0 and isinstance(res, dict) and res.get("path") == "."
             and any(e.get("name") == "hello.txt" and e.get("type") == "file"
                     and e.get("size") == 10
                     for e in res.get("entries", [])),
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(
            state_a, "edit_file",
            {"path": "hello.txt", "old": "hello", "new": "HELLO"})
        if not step("invoke edit_file -> replaced: 1",
                    rc == 0 and res == {"path": "hello.txt", "replaced": 1},
                    f"rc={rc} res={res}"):
            return summary()
        rc, res, raw = invoke_cli_json(state_a, "read_file",
                                       {"path": "hello.txt"})
        step("read_file after edit shows HELLO e2e",
             rc == 0 and isinstance(res, dict)
             and res.get("content") == "HELLO e2e\n",
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(state_a, "search",
                                       {"query": "HELLO", "path": "."})
        step("invoke search finds HELLO in hello.txt:1",
             rc == 0 and isinstance(res, dict)
             and res.get("query") == "HELLO"
             and res.get("matches") == [{"path": "hello.txt", "line": 1,
                                         "text": "HELLO e2e"}]
             and res.get("truncated") is False,
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(state_a, "create_dir",
                                       {"path": "sub"})
        step("invoke create_dir sub",
             rc == 0 and res == {"path": "sub", "created": True},
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(
            state_a, "copy_file",
            {"src": "hello.txt", "dest": "sub/copy.txt"})
        step("invoke copy_file hello.txt -> sub/copy.txt",
             rc == 0 and res == {"src": "hello.txt", "dest": "sub/copy.txt"},
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(
            state_a, "move_file",
            {"src": "sub/copy.txt", "dest": "sub/moved.txt"})
        step("invoke move_file sub/copy.txt -> sub/moved.txt",
             rc == 0 and res == {"src": "sub/copy.txt",
                                 "dest": "sub/moved.txt"},
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(
            state_a, "rename",
            {"src": "sub/moved.txt", "new_name": "renamed.txt"})
        step("invoke rename sub/moved.txt -> sub/renamed.txt",
             rc == 0 and res == {"src": "sub/moved.txt",
                                 "dest": "sub/renamed.txt"},
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(state_a, "organise_preview",
                                       {"path": "."})
        step("invoke organise_preview groups .txt files",
             rc == 0 and isinstance(res, dict)
             and "hello.txt" in res.get("groups", {}).get(".txt", [])
             and "sub/renamed.txt" in res.get("groups", {}).get(".txt", [])
             and res.get("total_files", 0) >= 2,
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(
            state_a, "delete_file", {"path": "sub/renamed.txt"})
        step("invoke delete_file sub/renamed.txt",
             rc == 0 and res == {"path": "sub/renamed.txt", "deleted": True},
             f"rc={rc} res={res}")
        # run_command: short command finishes inline; a long command
        # returns {"status":"running"} and is polled with
        # run_command {"id": ...} (no "command") — PROTOCOL.md §6.
        rc, res, raw = invoke_cli_json(state_a, "run_command",
                                       {"command": "echo e2e-ok"})
        step("invoke run_command (short) -> finished, stdout + returncode 0",
             rc == 0 and isinstance(res, dict)
             and res.get("status") == "finished"
             and res.get("returncode") == 0
             and "e2e-ok" in res.get("stdout", ""),
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(state_a, "run_command",
                                       {"command": "sleep 8 && echo poll-ok"})
        long_id = res.get("id") if isinstance(res, dict) else None
        step("invoke run_command (long) -> running with id",
             rc == 0 and isinstance(res, dict)
             and res.get("status") == "running" and bool(long_id),
             f"rc={rc} res={res}")
        rc, res, raw = invoke_cli_json(state_a, "run_command",
                                       {"id": long_id})
        step("run_command poll while running -> status running",
             rc == 0 and isinstance(res, dict)
             and res.get("status") == "running",
             f"rc={rc} res={res}")
        time.sleep(9)
        rc, res, raw = invoke_cli_json(state_a, "run_command",
                                       {"id": long_id})
        step("run_command poll after finish -> finished, stdout poll-ok",
             rc == 0 and isinstance(res, dict)
             and res.get("status") == "finished"
             and res.get("returncode") == 0
             and "poll-ok" in res.get("stdout", ""),
             f"rc={rc} res={res}")

        # --- 8b. CLI invoke with a stale root retries once (client.py) ----
        r = run_client(state_a, "invoke", "--tool", "file_info", "--args",
                       json.dumps({"path": "hello.txt"}),
                       "--root-id", "root_00000000")
        try:
            retry_res = json.loads(r.stdout)
        except ValueError:
            retry_res = None
        step("CLI invoke with stale --root-id retries once and succeeds",
             r.returncode == 0 and isinstance(retry_res, dict)
             and retry_res.get("size") == 10,
             tail(r.stdout + r.stderr)
             if r.returncode != 0 else f"res={retry_res}")

        # --- 9. invoke with a wrong root-id -> exact BAD_MESSAGE -----------
        login_res, reply = asyncio.run(
            ws_login_and_invoke(acc_a["token"], "root_00000000",
                                "file_info", {"path": "hello.txt"}))
        m = BAD_ROOT_RE.search(reply.get("message", "")) \
            if reply.get("type") == "error" else None
        step("invoke with wrong root-id -> BAD_MESSAGE with exact message",
             reply.get("type") == "error"
             and reply.get("code") == "BAD_MESSAGE" and bool(m)
             and m.group(1) == "root_00000000"
             and ROOT_RE.fullmatch(m.group(2)) is not None,
             f"got {reply}")
        if m:
            # The current root parsed from the error message works.
            _login2, reply2 = asyncio.run(
                ws_login_and_invoke(acc_a["token"], m.group(2),
                                    "file_info", {"path": "hello.txt"}))
            step("invoke with root-id parsed from BAD_MESSAGE succeeds",
                 reply2.get("type") == "invoke_result"
                 and reply2.get("ok") is True,
                 f"got {reply2}")
            current_root = m.group(2)
        else:
            current_root = ""
        # Sandbox escape -> FORBIDDEN "path escapes sandbox" (panel.py).
        _l, rep = asyncio.run(ws_login_and_invoke(
            acc_a["token"], current_root,
            "read_file", {"path": "../escape.txt"}))
        err = error_reply_info(rep)
        step("invoke read_file ../escape.txt -> FORBIDDEN 'path escapes sandbox'",
             err is not None and err[0] == "FORBIDDEN"
             and err[1] == "path escapes sandbox",
             f"got {rep}")
        # write_file without mode -> BAD_MESSAGE (PROTOCOL.md §6).
        _l, rep = asyncio.run(ws_login_and_invoke(
            acc_a["token"], current_root,
            "write_file", {"path": "x.txt", "content": "x"}))
        err = error_reply_info(rep)
        step("invoke write_file without mode -> BAD_MESSAGE",
             err is not None and err[0] == "BAD_MESSAGE"
             and "mode" in err[1],
             f"got {rep}")

        # --- 9b. room list + CLI invoke work with the daemon down --------
        # room list reads the local queue file only; CLI invoke opens its
        # own WS and logs in with the saved token (cli.py).
        r = run_client(state_b, "daemon", "stop")
        step("daemon stop (client B)", r.returncode == 0,
             tail(r.stdout + r.stderr) if r.returncode != 0 else "")
        r = run_client(state_b, "room", "list", "--limit", "10")
        step("room list works with daemon down (local file only)",
             r.returncode == 0 and post_a in r.stdout,
             tail(r.stdout + r.stderr)
             if not (r.returncode == 0 and post_a in r.stdout) else "")
        # B has never invoked before, so no root-id is stored in B's state
        # dir yet: the bootstrap (explicit bogus --root-id, Relay answers
        # BAD_MESSAGE with the current root, client retries once) is
        # needed here too — it also proves the retry path works with the
        # daemon down.
        rc, res, raw = invoke_cli_json(
            state_b, "file_info", {"path": "hello.txt"},
            extra_args=("--root-id", "root_00000000"))
        step("CLI invoke works with daemon down (own WS + saved token)",
             rc == 0 and isinstance(res, dict) and res.get("size") == 10,
             f"rc={rc} res={res} {tail(raw)}")
        r = run_client(state_b, "daemon", "start")
        step("daemon start again (client B)", r.returncode == 0,
             tail(r.stdout + r.stderr) if r.returncode != 0 else "")
        ok = wait_daemon_connected(state_b, timeout=60)
        step("client B: daemon connected:true again", ok,
             "" if ok else "B did not reconnect within 60s")

        # --- 10. chunked upload ~600 KB + SHA-256 ---------------------------
        rng = random.Random(42)
        payload = bytes(rng.randrange(256) for _ in range(600 * 1024))
        digest = hashlib.sha256(payload).hexdigest()
        local_big = tmp / "big.bin"
        local_big.write_bytes(payload)
        upload_timing = subprocess.run([PY, "-c", '''
import asyncio
import json
from tools.muse_client.client import RelayClient, RelayError

async def check():
    client = RelayClient("http://127.0.0.1:8000")
    class Socket:
        stalled = False
        async def send(self, raw):
            frame = json.loads(raw)
            if not self.stalled:
                await asyncio.sleep(0.06)
                kind = "invoke_result" if frame["type"] == "chunked_upload_end" else "chunked_upload_ack"
                client._dispatch({"type": kind, "id": frame["id"]})

    client.ws = Socket()
    frames = [{"type": "chunked_upload_start"}, {"type": "chunked_upload_chunk"},
              {"type": "chunked_upload_chunk"}, {"type": "chunked_upload_end"}]
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await client.upload(frames, timeout=0.17)
    assert result["type"] == "invoke_result" and loop.time() - start > 0.17
    client.ws.stalled = True
    try:
        await client.upload(frames, timeout=0.05)
    except RelayError as exc:
        assert exc.code == "APP_OFFLINE" and "chunked_upload_start" in exc.message
    else:
        raise AssertionError("stalled upload didn't time out")

asyncio.run(check())
'''], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=5)
        step("chunked upload timeout resets on progress and still detects stalled replies",
             upload_timing.returncode == 0, tail(upload_timing.stderr))

        async def legacy_upload():
            import websockets

            async with websockets.connect(WS_URL, additional_headers={"X-Muse-Invoke": INVOKE_KEY}) as ws:
                await _ws_rpc(ws, {"type": "login", "id": "legacy-login", "token": acc_a["token"]})
                upload_id = "upl_" + secrets.token_hex(8)
                content = b"legacy upload"
                frames = [
                    {"type": "chunked_upload_start", "id": "legacy-start", "tool": "write_file",
                     "args": {"path": "legacy.bin", "mode": "create"}, "total_chunks": 1,
                     "total_size": len(content), "sha256": hashlib.sha256(content).hexdigest()},
                    {"type": "chunked_upload_chunk", "id": "legacy-chunk", "index": 0,
                     "data_base64": base64.b64encode(content).decode()},
                    {"type": "chunked_upload_end", "id": "legacy-end"},
                ]
                for frame in frames:
                    await ws.send(json.dumps({**frame, "upload_id": upload_id}))
                first = json.loads(await asyncio.wait_for(ws.recv(), 5))
                return (first.get("type") == "invoke_result" and first.get("ok") is True
                        and first.get("id") == "legacy-start"
                        and (root_dir / "legacy.bin").read_bytes() == content)

        step("legacy chunked upload gets its final result first, correlated to start",
             asyncio.run(legacy_upload()))
        r = run_client(state_a, "invoke", "--tool", "write_file", "--args",
                       json.dumps({"path": "big.bin", "mode": "create"}),
                       "--chunked-file", str(local_big), timeout=120.0)
        try:
            up_res = json.loads(r.stdout)
        except ValueError:
            up_res = None
        if not step("chunked upload big.bin (~600 KB, 3 x 256 KiB chunks)",
                    r.returncode == 0 and isinstance(up_res, dict)
                    and up_res.get("path") == "big.bin"
                    and up_res.get("size") == 614400
                    and up_res.get("mode") == "create",
                    f"rc={r.returncode} res={up_res} {tail(r.stdout + r.stderr)}"):
            return summary()
        rc, res, raw = invoke_cli_json(state_a, "file_info",
                                       {"path": "big.bin"})
        step("file_info big.bin size is 614400",
             rc == 0 and isinstance(res, dict) and res.get("size") == 614400,
             f"rc={rc} res={res}")

        async def _read_back() -> bytes:
            import websockets
            chunks = []
            async with websockets.connect(WS_URL, max_size=1_048_576,
                                          additional_headers={"X-Muse-Invoke": INVOKE_KEY}) as ws:
                await _ws_rpc(ws, {"type": "login", "id": "rb-login",
                                   "token": acc_a["token"],
                                   "via_account_login": True})
                offset = 0
                while offset < len(payload):
                    length = min(256 * 1024, len(payload) - offset)
                    await ws.send(json.dumps(
                        {"type": "invoke", "id": f"rb-{offset}",
                         "root_id": m.group(2) if m else "",
                         "tool": "read_file",
                         "args": {"path": "big.bin", "offset": offset,
                                  "length": length, "encoding": "base64"}}))
                    rep = await _ws_wait_invoke_reply(ws)
                    if rep.get("type") != "invoke_result" or not rep.get("ok"):
                        raise RuntimeError(f"read_file failed at {offset}: {rep}")
                    res = rep.get("result")
                    # Panel read_file base64 shape: {"content": "<base64>", ...}
                    b64 = res.get("content") if isinstance(res, dict) else None
                    if b64 is None and isinstance(res, str):
                        b64 = res
                    if b64 is None:
                        raise RuntimeError(f"no base64 payload in {rep}")
                    data = base64.b64decode(b64)
                    chunks.append(data)
                    offset += len(data)
                    if not data:
                        break
            return b"".join(chunks)

        try:
            back = asyncio.run(_read_back())
            step("chunked read-back SHA-256 matches upload",
                 hashlib.sha256(back).hexdigest() == digest
                 and len(back) == len(payload),
                 f"got {len(back)} bytes, sha256={hashlib.sha256(back).hexdigest()[:16]}...")
        except Exception as e:
            step("chunked read-back SHA-256 matches upload", False, str(e))

        # --- 11. recovery (PROTOCOL.md §13) --------------------------------
        session_path = state_b / "session.json"
        old_pid = (state_b / "daemon.pid").read_text()
        for invalid_timeout in ("0", "-1"):
            r = run_client(state_b, "daemon", "restart", "--timeout", invalid_timeout)
            failure = json.loads(r.stdout)
            status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
            step(f"restart timeout {invalid_timeout} rejected without stopping healthy daemon",
                 r.returncode == 1 and not failure.get("ok") and bool(failure.get("error"))
                 and (state_b / "daemon.pid").read_text() == old_pid
                 and status.get("connected") and status.get("room_joined"), tail(r.stdout))
        no_relay_env = client_env(state_b)
        no_relay_env.pop("MUSE_UM_RELAY_URL", None)
        r = subprocess.run(
            [PY, "-m", "tools.muse_client", "daemon", "restart"],
            cwd=str(REPO_ROOT), env=no_relay_env,
            capture_output=True, text=True, timeout=15)
        failure = json.loads(r.stdout)
        status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
        step("restart without relay URL returns error and leaves running daemon connected",
             r.returncode == 1 and not failure.get("ok") and bool(failure.get("error"))
             and (state_b / "daemon.pid").read_text() == old_pid
             and status.get("connected") and status.get("room_joined"), tail(r.stdout))
        before = session_path.read_bytes()
        previous_session = json.loads(before)
        previous_backups = set(state_b.glob("session.json.bak-*"))
        old_pid = (state_b / "daemon.pid").read_text()
        r = run_client(state_b, "daemon", "restart", "--timeout", "25")
        restart = json.loads(r.stdout)
        current_session = json.loads(session_path.read_bytes())
        step("healthy restart preserves room state without backup and returns ok JSON",
             r.returncode == 0 and restart.get("ok")
             and restart.get("session_backup") is None
             and set(state_b.glob("session.json.bak-*")) == previous_backups
             and all(current_session.get(key) == previous_session.get(key)
                     for key in ("room_id", "last_room_id")), tail(r.stdout + r.stderr))
        before = session_path.read_bytes()
        status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
        step("restart replaces old pid and leaves daemon running",
             (state_b / "daemon.pid").read_text() != old_pid
             and status.get("daemon") == "running" and status.get("connected")
             and status.get("room_joined"))

        run_client(state_b, "daemon", "stop")
        (state_b / "daemon-status.json").write_text('{"room_id": null}')
        r = run_client(state_b, "daemon", "restart", "--timeout", "25")
        restart = json.loads(r.stdout)
        status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
        backup = state_b / (restart.get("session_backup") or "missing-backup")
        step("stale restart backs up session, rejoins same room in <30s despite status rewrite",
             r.returncode == 0 and restart.get("ok") and restart.get("connected")
             and restart.get("room_joined") and restart.get("elapsed_s", 99) < 30
             and backup.is_file() and backup.read_bytes() == before
             and status.get("room_id") == room_id, tail(r.stdout + r.stderr))

        for invalid in ('not JSON', '[]'):
            run_client(state_b, "daemon", "stop")
            session_path.write_text(invalid)
            r = run_client(state_b, "daemon", "restart", "--timeout", "25")
            restart = json.loads(r.stdout)
            new_backup = state_b / (restart.get("session_backup") or "missing-backup")
            status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
            step(f"invalid session {invalid!r}: backup preserved and same room recovered",
                 r.returncode == 0 and restart.get("ok") and new_backup != backup
                 and new_backup.read_text() == invalid and backup.read_bytes() == before
                 and status.get("room_id") == room_id, tail(r.stdout + r.stderr))

        r = run_client(state_b, "room", "create", "--name", "older-backup-room")
        match = ROOM_RE.search(r.stdout)
        older_room = match.group(0) if match else None
        run_client(state_b, "room", "join", room_id)
        for newest in ("status", "backup"):
            run_client(state_b, "daemon", "stop")
            backup_room_path = state_b / "session.json.bak-other-room"
            status_path = state_b / "daemon-status.json"
            backup_room_path.write_text(json.dumps({"room_id": older_room}))
            status_path.write_text(json.dumps({"room_id": room_id}))
            for old_backup in state_b.glob("session.json.bak-*"):
                os.utime(old_backup, ns=(1_000_000_000, 1_000_000_000))
            status_stamp = 3_000_000_000 if newest == "status" else 2_000_000_000
            backup_stamp = 3_000_000_000 if newest == "backup" else 2_000_000_000
            os.utime(status_path, ns=(status_stamp, status_stamp))
            os.utime(backup_room_path, ns=(backup_stamp, backup_stamp))
            session_path.write_text("not JSON")
            r = run_client(state_b, "daemon", "restart", "--timeout", "25")
            restart = json.loads(r.stdout)
            status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
            expected_room = room_id if newest == "status" else older_room
            step(f"corrupt session restart chooses {newest} room when its mtime is newer",
                 bool(older_room) and older_room != room_id and r.returncode == 0
                 and restart.get("ok") and status.get("room_id") == expected_room
                 and status.get("room_joined"), tail(r.stdout))
        run_client(state_b, "room", "join", room_id)

        # Không cần pair; hook luôn được bật lại sau khôi phục.
        rec = subprocess.run(
            ["bash", str(REPO_ROOT / "hooks" / "recover-daemon.sh")],
            cwd=str(REPO_ROOT), env=client_env(state_b),
            capture_output=True, text=True, timeout=120.0)
        step("recover-daemon.sh for client B exits 0",
             rec.returncode == 0 and not (state_b / "hooks.disabled").exists(),
             tail(rec.stdout + rec.stderr) if rec.returncode != 0 else "")
        ok = wait_daemon_connected(state_b, timeout=30)
        joined = False
        try:
            st = run_client(state_b, "daemon", "status", timeout=15.0)
            joined = bool(re.search(r"room_joined:\s*true",
                                    st.stdout + st.stderr))
        except Exception:
            pass
        step("after recovery: client B connected:true + room_joined:true",
             ok and joined, "connected=%s joined=%s" % (ok, joined))

        # --- 12. Failed login remains supervised until explicitly stopped --
        scratch = tmp / "state-retry"
        scratch.mkdir()
        unreachable = {"MUSE_UM_RELAY_URL": "http://127.0.0.1:1"}
        try:
            r = run_client(scratch, "daemon", "start", extra_env=unreachable)
            log_path = scratch / "daemon.log"
            retried = wait_for(lambda: log_path.exists() and
                               log_path.read_text().count("retrying in") >= 2, 15)
            status = json.loads(run_client(scratch, "daemon", "status", "--json").stdout)
            step("login retry: unreachable relay stays alive with at least two retrying in lines",
                 r.returncode == 0 and bool(retried) and status.get("daemon") == "running"
                 and status.get("login_attempts", 0) >= 2 and bool(status.get("last_error")))
            r = run_client(scratch, "daemon", "restart", "--timeout", "8", extra_env=unreachable)
            failure = json.loads(r.stdout)
            step("restart timeout returns one error JSON with missing flags and last login error",
                 r.returncode == 1 and not failure.get("ok")
                 and not failure.get("connected") and not failure.get("room_joined")
                 and failure.get("session_backup") is None
                 and all(s in failure.get("error", "") for s in
                         ("connected", "room_joined", "last login error")), tail(r.stdout))
            started_stop = time.monotonic()
            r = run_client(scratch, "daemon", "stop")
            status = json.loads(run_client(scratch, "daemon", "status", "--json").stdout)
            step("login retry: stop interrupts backoff cleanly",
                 r.returncode == 0 and time.monotonic() - started_stop < 3
                 and status.get("daemon") == "stopped")
        finally:
            run_client(scratch, "daemon", "stop")

        # --- 13. IPC and Windows service groundwork ------------------------
        ipc_state = tmp / "state-ipc"
        ipc_state.mkdir()
        check = subprocess.run(
            [PY, "-c", '''
import asyncio
from contextlib import redirect_stdout
import json
import os
import sys
from pathlib import Path
from tools.muse_client import ipc, winservice
from tools.muse_client.client import RelayError
from tools.muse_client.daemon import Daemon, _last_room
from tools.muse_client.state import read_queue

state = Path(sys.argv[1])
other = state.parent / "other-state-ipc"
(state / "session.json.bak-test").write_text('{"room_id": "backup-room"}')
(state / "daemon-status.json").write_text('{"room_id": "legacy-room"}')
os.utime(state / "session.json.bak-test", ns=(1_000_000_000, 1_000_000_000))
os.utime(state / "daemon-status.json", ns=(2_000_000_000, 2_000_000_000))
(state / "session.json").write_text('{"room_id": null}')
existing_room = _last_room(state, {"room_id": None})
session_room = _last_room(state, {"room_id": "session-room"})
status_rooms = []
for invalid in ("not JSON", "[]"):
    (state / "session.json").write_text(invalid)
    status_rooms.append(_last_room(state, {}))
(state / "daemon-status.json").write_text('{"room_id": null}')
(state / "session.json").write_text('{"room_id": null}')
valid_empty_room = _last_room(state, {"room_id": None})
invalid_rooms = []
for invalid in ("not JSON", "[]"):
    (state / "session.json").write_text(invalid)
    invalid_rooms.append(_last_room(state, {}))
(state / "session.json").unlink()
absent_room = _last_room(state, {})
(state / "session.json.bak-invalid").write_text('not JSON')
(state / "session.json.bak-empty").write_text('{"room_id": null}')
os.utime(state / "session.json.bak-test", ns=(3_000_000_000, 3_000_000_000))
backup_room = _last_room(state, {})
checks = {
    "room_backup_scope": (existing_room == "legacy-room" and absent_room == "backup-room"
                          and invalid_rooms == ["backup-room", "backup-room"]
                          and session_room == "session-room" and valid_empty_room is None
                          and status_rooms == ["legacy-room", "legacy-room"]
                          and backup_room == "backup-room"),
    "unix_endpoint": ipc.endpoint(state) == str(state / "daemon.sock"),
    "pipe_names": (ipc.pipe_name(state).startswith("\\\\\\\\.\\\\pipe\\\\muse-um-")
                   and ipc.pipe_name(state) == ipc.pipe_name(state / ".")
                   and ipc.pipe_name(state) != ipc.pipe_name(other)
                   and len(ipc.pipe_name(state).rsplit("-", 1)[1]) == 16),
    "service_import": callable(winservice.main) and "win32serviceutil" not in sys.modules,
}

async def framing():
    (state / "daemon.sock").touch()
    daemon = Daemon("http://127.0.0.1:1", state)
    server = await ipc.start_server(daemon._handle_socket, state)
    replies = []
    try:
        for request in (json.dumps({"command": "ping", "padding": "x" * 80000}), "{bad", ""):
            reader, writer = await ipc.open_connection(state, 2)
            try:
                writer.write((request + "\\n").encode())
                await writer.drain()
                replies.append(json.loads(await asyncio.wait_for(reader.readline(), 2)))
            finally:
                writer.close()
                await writer.wait_closed()
    finally:
        await ipc.close_server(server, state)
    return (replies[0].get("pong") and not replies[1].get("ok")
            and not replies[2].get("ok") and not (state / "daemon.sock").exists())

async def startup_status():
    legacy_state = state / "legacy"
    legacy_state.mkdir()
    (legacy_state / "daemon-status.json").write_text('{"room_id": "legacy-room"}')
    daemon = Daemon("http://127.0.0.1:1", legacy_state)
    observed = {}

    async def capture_startup():
        observed.update(json.loads((legacy_state / "daemon-status.json").read_text()))

    daemon._serve_forever = capture_startup
    await daemon.run()
    return observed.get("room_id") == "legacy-room" and not observed.get("room_joined")

checks["legacy_status"] = asyncio.run(startup_status())
checks["framing"] = asyncio.run(framing())

async def rollback_buffer():
    rollback_state = state / "rollback-buffer"
    rollback_state.mkdir()
    (rollback_state / "room-cursors.json").write_text(json.dumps({"receiver": {"room": 16}}))
    daemon = Daemon("http://127.0.0.1:1", rollback_state)
    daemon.account_id = "receiver"

    def message(seq, msg_id):
        return {"seq": seq, "id": msg_id, "author_account_id": "sender"}

    daemon._on_room_message({"room_id": "room", "message": message(8, "rolled-back")})
    daemon.login_attempts += 1
    daemon._on_room_message({"room_id": "room", "message": message(7, "new-live")})

    class RestoredRelay:
        async def room_list(self, room_id, *, limit, since_seq):
            if since_seq > 12:
                raise RelayError("BAD_MESSAGE", "invalid cursor or limit")
            return {"first_seq": 9, "last_seq": 12, "next_seq": 12,
                    "messages": [message(seq, str(seq)) for seq in range(9, 13)]}

    daemon.client = RestoredRelay()
    await daemon._sync_room("room")
    return [m["id"] for m in read_queue(rollback_state)] == ["new-live", "9", "10", "11", "12"]

with redirect_stdout(sys.stderr):
    checks["rollback_buffer"] = asyncio.run(rollback_buffer())
print(json.dumps(checks))
''', str(ipc_state)],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=15)
        checks = json.loads(check.stdout) if check.returncode == 0 else {}
        detail = tail(check.stdout + check.stderr)
        step("room backups used for absent/invalid sessions, not valid empty room state",
             checks.get("room_backup_scope", False), detail)
        step("initial status write preserves legacy room without claiming joined",
             checks.get("legacy_status", False), detail)
        step("IPC endpoint: Unix daemon.sock path", checks.get("unix_endpoint", False), detail)
        step("Windows pipe names: deterministic, prefixed, unique per state dir",
             checks.get("pipe_names", False), detail)
        step("winservice imports on Linux without pywin32", checks.get("service_import", False), detail)
        step("IPC newline framing: no half-close, large request, invalid/empty JSON, cleanup",
             checks.get("framing", False), detail)
        step("Relay rollback discards stale buffered pushes but keeps new connection pushes",
             checks.get("rollback_buffer", False), detail)
        check = subprocess.run(
            [PY, "-m", "unittest", "discover", "-s", "tests", "-p", "test_winpipe.py"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=15)
        step("Windows IPC security: restrictive DACL and peer verification before writes",
             check.returncode == 0, tail(check.stdout + check.stderr))

        # --- 14. /health again at the end -----------------------------------
        code_http, health = http_json("GET", "/health")
        step("GET /health -> 200 at end",
             code_http == 200 and health.get("status") == "ok",
             f"HTTP {code_http}: {health}")

        # --- 15. Restart Relay without restarting either client ----------
        r = run_client(state_b, "room", "join", "--room-id", room_id)
        if not step("client B joins the original room before the Relay restart",
                    r.returncode == 0, tail(r.stderr)):
            return summary()
        history = asyncio.run(ws_room_history(acc_a["token"], room_id))
        r = run_client(state_b, "room", "post", "--text", "retain across Relay restart")
        match = MSG_RE.search(r.stdout)
        retained = asyncio.run(ws_room_history(acc_a["token"], room_id))
        if not step("Relay history cap retains the newest six messages",
                    match is not None and len(history) == len(retained) == 6
                    and retained[:-1] == history[1:] and retained[-1]["id"] == match.group(0),
                    f"before={len(history)}, after={len(retained)}; post exit={r.returncode}"):
            return summary()

        code_http, pending_pair = http_json("POST", "/api/pair",
                                            {"account_id": acc_a["account_id"]})
        state_text = relay_state_path.read_text(encoding="utf-8")
        snapshot = json.loads(state_text)
        step("Relay persists increasing sequences independently of history retention",
             snapshot["version"] == 2 and [m["seq"] for m in retained] == list(range(2, 8))
             and snapshot["rooms"][room_id]["last_seq"] == 7
             and any(event["action"] == "create_pair_code" for event in snapshot["audit"]))
        if not step("Relay state uses token hashes and excludes unused pair codes",
                    code_http == 200 and pending_pair.get("expires_in") == 300
                    and pending_pair.get("code") not in state_text
                    and all(acc["token"] not in state_text and
                            hashlib.sha256(acc["token"].encode()).hexdigest() in state_text
                            for acc in (acc_a, acc_b))):
            return summary()
        _, accounts_before = http_json("GET", "/api/accounts")
        room_headers = {"Authorization": "Bearer " + acc_a["token"]}
        _, rooms_before = http_json("GET", "/api/rooms", authenticated=False, headers=room_headers)
        pid_before = (state_b / "daemon.pid").read_text()
        session_before = json.loads(session_path.read_text())["session_id"]
        token_before = (state_b / "account.token").read_bytes()

        relay.terminate()
        relay.wait(timeout=5)
        def daemon_retrying() -> bool:
            status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
            return status.get("ok") and not status.get("connected") and bool(status.get("last_error"))

        step("same daemon enters retry while Relay is down", bool(wait_for(daemon_retrying, 15)))
        watch = subprocess.run(["bash", str(REPO_ROOT / "hooks" / "muse-daemon-watch.sh")],
                               env=client_env(state_b), capture_output=True, text=True, timeout=10)
        step("watchdog does not restart a responsive daemon during Relay outage",
             watch.returncode == 0 and "leaving reconnect to daemon" in watch.stdout
             and (state_b / "daemon.pid").read_text() == pid_before)
        relay = start_proc(relay_argv, relay_env, log_dir / "relay.log")
        ok = wait_for(lambda: http_json("GET", "/api/status", timeout=2)[1]
                      .get("panel_online") is True, 30)
        if not step("Relay restart + automatic Panel reconnect", bool(ok)):
            return summary()
        step("Relay restores account details, room names and membership",
             http_json("GET", "/api/accounts") == (200, accounts_before)
             and http_json("GET", "/api/rooms", authenticated=False, headers=room_headers) == (200, rooms_before))
        step("an unused pair code is invalid after Relay restart",
             asyncio.run(ws_pair_code_rejected(pending_pair["code"])))
        step("saved original token sees identical retained Relay history after restart",
             asyncio.run(ws_room_history(acc_a["token"], room_id)) == retained)

        def daemon_rejoined() -> bool:
            try:
                current = json.loads(session_path.read_text())
            except (OSError, ValueError):
                return False
            return (current.get("session_id") not in (None, session_before)
                    and current.get("room_id") == room_id and daemon_room_joined(state_b))

        step("same running daemon uses its saved paired token and rejoins the same room",
             bool(wait_for(daemon_rejoined, 30))
             and (state_b / "daemon.pid").read_text() == pid_before
             and (state_b / "account.token").read_bytes() == token_before)
        r = run_client(state_b, "room", "reply", "--id", retained[-1]["id"],
                       "--text", "reply after Relay restart")
        step("rejoined daemon can reply to a retained pre-restart message",
             r.returncode == 0 and bool(MSG_RE.search(r.stdout)))

        _, rotate = http_json("POST", "/api/accounts", {"name": "Rotate"})
        def pair_token():
            _, pair = http_json("POST", "/api/pair", {"account_id": rotate["account_id"]})
            return asyncio.run(ws_credential("pair", code=pair["code"]))["token"]

        oldest = rotate["token"]
        first = pair_token()
        _, rotation_pair = http_json("POST", "/api/pair", {"account_id": rotate["account_id"]})

        async def rotate_while_connected():
            import websockets
            async with websockets.connect(WS_URL) as ws:
                login = await _ws_rpc(ws, {"type": "login", "id": "evict-login", "token": oldest})
                paired = await ws_credential("pair", code=rotation_pair["code"])
                await asyncio.wait_for(ws.wait_closed(), 5)
                return paired.get("token"), login.get("type") == "login_result" and ws.close_code == 4001

        second, disconnected = asyncio.run(rotate_while_connected())
        step("evicting a token closes its active socket with code 4001", disconnected)
        step("pair rotation evicts the oldest token and keeps the two newest",
             asyncio.run(ws_credential("login", token=oldest)).get("code") == "AUTH_REQUIRED"
             and all(asyncio.run(ws_credential("login", token=token)).get("type") == "login_result"
                     for token in (first, second)))
        failed, closed = asyncio.run(ws_close_account(second, relay_state_path))
        step("failed close returns STATE_UNAVAILABLE; same socket retries successfully",
             failed and closed)
        revived = pair_token()
        step("host-issued pair code recovers a closed account without restoring old tokens",
             closed and all(asyncio.run(ws_credential("login", token=token)).get("code") == "AUTH_REQUIRED"
                            for token in (first, second))
             and asyncio.run(ws_credential("login", token=revived)).get("account_id") == rotate["account_id"])
        saved_audit = json.loads(relay_state_path.read_text())["audit"]
        step("audit retains only latest configured events", len(saved_audit) == 3)

        admin_endpoints = ["/api/accounts", "/api/pair", "/api/rooms",
                           f"/api/rooms/{room_id}/invite", "/api/revoke"]
        step("all administrative mutations require credentials",
             all(http_json("POST", path, {}, authenticated=False)[0] == 401
                 for path in admin_endpoints))
        member_headers = {"Authorization": "Bearer " + revived}
        step("member cannot perform administrative mutations",
             all(http_json("POST", path, {}, authenticated=False, headers=member_headers)[0] == 403
                 for path in admin_endpoints))
        _, troubleshooting = http_json("POST", "/api/accounts", {"name": "Troubleshooting"})
        pair_request = {"account_id": troubleshooting["account_id"]}
        short_status, short_code = http_json("POST", "/api/pair", pair_request)
        long_status, long_code = http_json("POST", "/api/pair",
                                          {**pair_request, "ttl_seconds": 1800, "replace_existing": True})
        invalid_status, _ = http_json("POST", "/api/pair", {**pair_request, "ttl_seconds": 1801})
        step("admin can reissue a bounded troubleshooting code without retaining the old code",
             short_status == long_status == 200 and short_code["expires_in"] == 300
             and long_code["expires_in"] == 1800 and invalid_status == 400
             and asyncio.run(ws_pair_code_rejected(short_code["code"]))
             and asyncio.run(ws_credential("pair", code=long_code["code"])).get("account_id")
             == troubleshooting["account_id"]
             and asyncio.run(ws_pair_code_rejected(long_code["code"])))
        _, owner_rooms = http_json("GET", "/api/rooms")
        all_status, all_rooms = http_json("GET", "/api/rooms?scope=all")
        step("only administrators can list all rooms and invite themselves into a pre-existing room",
             http_json("GET", "/api/rooms?scope=all", authenticated=False)[0] == 401
             and http_json("GET", "/api/rooms?scope=all", authenticated=False, headers=member_headers)[0] == 403
             and all_status == 200 and room_id in {entry["room_id"] for entry in all_rooms}
             and room_id not in {entry["room_id"] for entry in owner_rooms}
             and http_json("POST", f"/api/rooms/{room_id}/invite",
                           {"account_id": accounts_before[0]["account_id"]})[0] == 200
             and room_id in {entry["room_id"] for entry in http_json("GET", "/api/rooms")[1]})
        _, denied = asyncio.run(ws_login_and_invoke(revived, "", "read_file", {}))
        step("member cannot invoke even with private capability", denied.get("code") == "FORBIDDEN")

        denied_state = tmp / "denied-room"
        denied_state.mkdir()
        _, denied_pair = http_json("POST", "/api/pair", {"account_id": rotate["account_id"]})
        paired = run_client(denied_state, "pair", "--code", denied_pair["code"])
        denied_session = denied_state / "session.json"
        denied_session.write_text(json.dumps({"room_id": room_id, "last_room_id": room_id}))
        try:
            started = run_client(denied_state, "daemon", "start")
            connected = wait_for(lambda: daemon_connected(denied_state), 10)
            saved = json.loads(denied_session.read_text())
            step("daemon connects and drops saved room when Relay denies membership",
                 paired.returncode == started.returncode == 0 and bool(connected)
                 and saved.get("room_id") is None and saved.get("last_room_id") is None)
            denied_upload = run_client(
                denied_state, "invoke", "--tool", "write_file",
                "--args", '{"path":"denied.bin","mode":"create"}',
                "--chunked-file", str(denied_session), timeout=8)
            step("chunked upload reports Relay denial immediately",
                 denied_upload.returncode != 0 and "FORBIDDEN" in denied_upload.stderr)
        finally:
            run_client(denied_state, "daemon", "stop")

        origin = {"Origin": RELAY_URL}
        login_req = urllib.request.Request(
            RELAY_URL + "/api/session", json.dumps({"token": acc_a["token"]}).encode(),
            {"Content-Type": "application/json", **origin})
        with urllib.request.urlopen(login_req, timeout=10) as response:
            cookie = response.headers["Set-Cookie"]
        browser = {**origin, "Cookie": cookie.split(";", 1)[0]}
        step("browser token login yields HttpOnly SameSite cookie and rejects foreign mutations",
             "HttpOnly" in cookie and "SameSite=Strict" in cookie
             and http_json("POST", f"/api/rooms/{room_id}/ack", {"seq": 1},
                           authenticated=False, headers={**browser, "Origin": "https://other.invalid"})[0] == 403)

        async def web_socket_permissions():
            import websockets
            ws_headers = {"Cookie": browser["Cookie"], "X-Muse-Invoke": INVOKE_KEY}
            async with websockets.connect(WS_URL + "/ws", origin=RELAY_URL,
                                          additional_headers=ws_headers) as ws:
                rejected = await _ws_rpc(ws, {"type": "invoke", "id": "web-invoke"})
            try:
                async with websockets.connect(WS_URL + "/ws", origin="https://other.invalid",
                                              additional_headers=ws_headers):
                    foreign = False
            except websockets.exceptions.InvalidStatus as exc:
                foreign = exc.response.status_code == 403
            return rejected.get("code") == "FORBIDDEN", foreign

        denied, foreign = asyncio.run(web_socket_permissions())
        step("web admin cannot invoke even with private capability", denied)
        step("WebSocket rejects an authenticated cookie from an unapproved Origin", foreign)

        async def preauth_limits():
            import websockets
            from contextlib import AsyncExitStack

            async with AsyncExitStack() as stack:
                pending = [await stack.enter_async_context(websockets.connect(WS_URL))
                           for _ in range(4)]
                try:
                    async with websockets.connect(WS_URL):
                        limited = False
                except websockets.exceptions.InvalidStatus as exc:
                    limited = exc.response.status_code == 503
                async with websockets.connect(WS_URL + "/ws", origin=RELAY_URL,
                                              additional_headers={"Cookie": browser["Cookie"]}) as ws:
                    pong = await _ws_rpc(ws, {"type": "ping", "id": "reserved-slot"})
                async def keep_sending(ws):
                    try:
                        while True:
                            await ws.send('{"type":"ping"}')
                            await ws.recv()
                            await asyncio.sleep(0.25)
                    except websockets.exceptions.ConnectionClosed:
                        return ws.close_code == 1008 and ws.close_reason == "authentication timeout"

                expired = await asyncio.wait_for(keep_sending(pending[0]), 13)
                return limited and pong.get("type") == "pong", expired

        limited, expired = asyncio.run(preauth_limits())
        step("pre-auth IP limit leaves capacity for a cookie-authenticated socket", limited)
        step("pre-auth deadline expires despite continuous application pings", expired)

        messages_path = f"/api/rooms/{room_id}/messages"
        run_client(state_a, "daemon", "stop")
        before = asyncio.run(ws_room_history(acc_a["token"], room_id))[-1]["seq"]
        def history_page(query):
            return http_json("GET", messages_path + query, authenticated=False, headers=browser)

        latest_status, latest = history_page("?limit=2")
        payload = {"text": "web post after restart", "idempotency_key": "web-e2e-retry",
                   "reply_to": retained[-1]["id"]}
        created = http_json("POST", messages_path, payload, authenticated=False, headers=browser)
        retry = http_json("POST", messages_path, payload, authenticated=False, headers=browser)
        status, page = http_json("GET", messages_path + f"?since_seq={before}",
                                authenticated=False, headers=browser)
        step("web retry is idempotent and cursor returns only the new post with next seq after restart",
             created[0] == retry[0] == status == 200 and created[1]["id"] == retry[1]["id"]
             and page["next_seq"] == before + 1 and len(page["messages"]) == 1
             and page["messages"][0]["reply_to"] == retained[-1]["id"])
        older_status, older = history_page(f"?before_seq={latest['messages'][0]['seq']}&limit=2")
        oldest_status, oldest_page = history_page(f"?before_seq={older['messages'][0]['seq']}&limit=2")
        step("web history opens newest, pages backward to the retained boundary, and polls independently",
             latest_status == older_status == oldest_status == status == 200
             and [message["seq"] for message in latest["messages"]] == [before - 1, before]
             and [message["seq"] for message in older["messages"]] == [before - 3, before - 2]
             and oldest_page["messages"][0]["seq"] == oldest_page["first_seq"]
             and [message["seq"] for message in page["messages"]] == [latest["next_seq"] + 1]
             and history_page("?before_seq=6&since_seq=0")[0] == 400)
        step("web history includes the reply parent context when the parent is outside the poll page",
             page.get("reply_context", {}).get(retained[-1]["id"], {}).get("author_name")
             == retained[-1]["author_name"])
        search_path = f"/api/rooms/{room_id}/search"
        members_path = f"/api/rooms/{room_id}/members"
        def search(query, **fields):
            return http_json("POST", search_path, {"query": query, **fields},
                             authenticated=False, headers=browser)

        found, matches = search("  RETAIN ACROSS relay restart ")
        _, latest_single = history_page("?limit=1")
        bounded, older_matches = search("retain across", before_seq=retained[-1]["seq"])
        invalid_query, _ = search(" ")
        step("web search finds retained text outside the latest page without moving the acknowledgment",
             found == 200 and [m["id"] for m in matches["messages"]] == [retained[-1]["id"]]
             and matches["next_before_seq"] is None
             and [m["seq"] for m in latest_single["messages"]] == [before + 1]
             and latest_single["ack_seq"] == latest["ack_seq"]
             and bounded == 200 and older_matches["messages"] == []
             and invalid_query == 400,
             f"statuses={(found, bounded, invalid_query)}, "
             f"acks={(latest['ack_seq'], latest_single['ack_seq'])}")
        step("search and presence require room membership",
             http_json("POST", search_path, {"query": "relay"},
                       authenticated=False, headers=member_headers)[0] == 404
             and http_json("GET", members_path, authenticated=False, headers=member_headers)[0] == 404
             and http_json("GET", members_path, authenticated=False)[0] == 401)

        def presence(account_id):
            status, members = http_json("GET", members_path, authenticated=False, headers=browser)
            return next((member for member in members if member["account_id"] == account_id),
                        {}) if status == 200 else {}

        async def browser_presence():
            import websockets
            async with websockets.connect(WS_URL + "/ws", origin=RELAY_URL,
                                          additional_headers={"Cookie": browser["Cookie"]}) as ws:
                await _ws_rpc(ws, {"type": "ping", "id": "presence"})
                return presence(acc_a["account_id"])

        browser_member = asyncio.run(browser_presence())
        step("browser socket appears online while daemon presence is tracked separately",
             browser_member.get("online") is True and browser_member.get("daemon_online") is False
             and presence(acc_b["account_id"]).get("daemon_online") is True)
        stopped = run_client(state_b, "daemon", "stop")
        step("daemon presence clears on disconnect",
             stopped.returncode == 0 and bool(wait_for(
                 lambda: presence(acc_b["account_id"]).get("daemon_online") is False, 5)))
        started = run_client(state_b, "daemon", "start")
        step("daemon presence returns on reconnect",
             started.returncode == 0 and bool(wait_for(
                 lambda: presence(acc_b["account_id"]).get("daemon_online") is True, 15)))
        ack = http_json("POST", f"/api/rooms/{room_id}/ack", {"seq": before + 1},
                        authenticated=False, headers=browser)
        step("room acknowledgment is persisted", ack == (200, {"ack_seq": before + 1})
             and json.loads(relay_state_path.read_text())["rooms"][room_id]["acks"][acc_a["account_id"]] == before + 1)
        step("logging out invalidates the browser cookie",
             http_json("POST", "/api/logout", {}, authenticated=False, headers=browser)[0] == 200
             and http_json("GET", "/api/session", authenticated=False, headers=browser)[0] == 401)

        # --- 16. Catch up while starting a daemon that missed several posts ---
        queue_path = state_b / "room-queue.jsonl"
        def queue_ids():
            return [json.loads(line)["id"] for line in queue_path.read_text().splitlines()]

        if not step("daemon has received the last live post before going offline",
                    wait_queue_contains(state_b, created[1]["id"])):
            return summary()
        stopped = run_client(state_b, "daemon", "stop")
        prior = queue_ids()
        missed = [http_json("POST", messages_path,
                            {"text": text, "idempotency_key": f"offline-{i}"},
                            authenticated=False, headers=room_headers)
                  for i, text in enumerate(("offline assignment \ud800", "offline assignment 2"))]
        missed_ids = [reply.get("id") for _, reply in missed]
        step("two assignments reach the Relay while absent from the stopped daemon's queue",
             stopped.returncode == 0 and all(status == 200 for status, _ in missed)
             and queue_ids() == prior and not any(msg_id in prior for msg_id in missed_ids))

        daemon_headers = {"Authorization": "Bearer " + acc_b["token"]}
        step("browser-side acknowledgment does not stand in for local delivery",
             http_json("POST", f"/api/rooms/{room_id}/ack", {"seq": missed[-1][1]["seq"]},
                       authenticated=False, headers=daemon_headers)[0] == 200)
        started = run_client(state_b, "daemon", "start")
        step("rejoined daemon delivers both offline assignments exactly once in seq order",
             started.returncode == 0 and bool(wait_for(lambda: daemon_room_joined(state_b), 20))
             and queue_ids() == prior + missed_ids)
        step("malformed Unicode does not prevent reading the replayed queue from the CLI",
             run_client(state_b, "room", "list", "--limit", "100").returncode == 0)
        restarted = run_client(state_b, "daemon", "restart", "--timeout", "20")
        step("daemon restart does not enqueue previously delivered assignments again",
             restarted.returncode == 0 and queue_ids() == prior + missed_ids)

        pre_burst_state = relay_state_path.read_bytes()
        async def post_burst():
            import websockets

            async with websockets.connect(WS_URL) as ws:
                await _ws_rpc(ws, {"type": "login", "id": "burst-login", "token": acc_a["token"]})
                await _ws_rpc(ws, {"type": "room_join", "id": "burst-join", "room_id": room_id})
                for i in range(16):
                    await ws.send(json.dumps({"type": "room_post", "id": f"burst-{i}",
                                              "room_id": room_id, "text": f"live assignment {i}"}))
                return [await asyncio.wait_for(ws.recv(), 5) for _ in range(32)]

        frames = [json.loads(frame) for frame in asyncio.run(post_burst())]
        burst = [frame["message_id"] for frame in frames if frame["type"] == "room_post_result"]
        step("daemon queues an entire live burst larger than the Relay history cap",
             len(burst) == 16 and wait_queue_contains(state_b, burst[-1])
             and queue_ids() == prior + missed_ids + burst)

        # Inject one transport failure into the real daemon, between the
        # restored Relay's cursor rejection and its first replay response.
        run_client(state_b, "daemon", "stop").check_returncode()
        fault_path = tmp / "rollback-fault.json"
        fault_daemon = start_proc([PY, "-c", '''
import asyncio
import json
import sys
from pathlib import Path
from tools.muse_client import daemon
from tools.muse_client.client import RelayClient, RelayError, require_relay_url
from tools.muse_client.token_crypto import load_token

sender_state, fault_path = map(Path, sys.argv[1:])
runner = daemon.Daemon(require_relay_url())

class DisconnectDuringReplay(RelayClient):
    rejected = False

    async def room_list(self, room_id, limit=50, *, since_seq=None):
        if self.rejected and since_seq == 0 and not fault_path.exists():
            async with RelayClient(self.relay_url) as sender:
                await sender.login(load_token(sender_state), via_account_login=True)
                await sender.room_join(room_id)
                first = await sender.room_post(room_id, "assignment on the restored connection")
                for _ in range(100):
                    if first["seq"] in runner._live_messages.get(room_id, {}):
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise RuntimeError("restored daemon did not receive the live push")
                await self.ws.close()
                later = [await sender.room_post(room_id, f"assignment during retry {i}")
                         for i in range(6)]
            fault_path.write_text(json.dumps({
                "ids": [msg["message_id"] for msg in [first, *later]],
                "first_seq": first["seq"],
                "attempt": runner.login_attempts,
            }))
        try:
            return await super().room_list(room_id, limit, since_seq=since_seq)
        except RelayError as exc:
            if exc.code == "BAD_MESSAGE" and exc.message == "invalid cursor or limit":
                self.rejected = True
            raise

daemon.RelayClient = DisconnectDuringReplay
asyncio.run(runner.run())
''', str(state_a), str(fault_path)], client_env(state_b), log_dir / "rollback-daemon.log")
        if not step("fault-injected daemon joins Relay before backup restore",
                    bool(wait_for(lambda: daemon_room_joined(state_b), 15))):
            return summary()

        # Restore a valid snapshot with the same room but lower seq.
        relay.terminate()
        relay.wait(timeout=5)
        relay_state_path.write_bytes(pre_burst_state)
        relay = start_proc(relay_argv, relay_env, log_dir / "relay.log")
        ready = wait_for(lambda: http_json("GET", "/api/status", timeout=2)[1]
                         .get("panel_online") is True, 30)
        def resumed_after_fault():
            if not fault_path.exists():
                return False
            fault = json.loads(fault_path.read_text())
            state = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
            return fault if (state.get("connected") and state.get("room_joined")
                             and state["login_attempts"] > fault["attempt"]) else False

        fault = ready and wait_for(resumed_after_fault, 30)
        if not step("restored Relay connection drops mid-catch-up and same daemon reconnects",
                    bool(fault) and int((state_b / "daemon.pid").read_text()) == fault_daemon.pid):
            return summary()
        history_after_retry = asyncio.run(ws_room_history(acc_a["token"], room_id))
        caught_up = prior + missed_ids + burst + fault["ids"]
        step("interrupted rollback replay keeps trimmed live push and queues all assignments once",
             [m["id"] for m in history_after_retry] == fault["ids"][1:]
             and history_after_retry[0]["seq"] == fault["first_seq"] + 1
             and queue_ids() == caught_up)
        status, new_message = http_json(
            "POST", messages_path, {"text": "assignment after restore",
                                    "idempotency_key": "after-restore"},
            authenticated=False, headers=room_headers,
        )
        step("daemon recovers after Relay restores an older seq and delivers the new message once",
             status == 200 and wait_queue_contains(state_b, new_message["id"])
             and queue_ids() == caught_up + [new_message["id"]])

        # --- 17. Incident simulation: room list live sync, stale-queue hook wake,
        #         and dead-daemon auto-restart via muse-daemon-watch.sh -----------
        own_post_r = run_client(state_b, "room", "post", "--text", "own message from B")
        own_match = MSG_RE.search(own_post_r.stdout + own_post_r.stderr)
        own_live_id = own_match.group(0) if own_match else None
        status_f1, f1_msg = http_json(
            "POST", messages_path,
            {"text": "live sync check 1", "idempotency_key": "live-sync-1"},
            authenticated=False, headers=room_headers,
        )
        live_list_r = run_client(state_b, "room", "list", "--limit", "100")
        live_items = [json.loads(line) for line in live_list_r.stdout.splitlines() if line.strip()]
        live_ids = [item.get("id") for item in live_items]
        own_seq = next((item.get("seq") for item in live_items if item.get("id") == own_live_id), None)
        step("room list returns live room history including own messages",
             own_post_r.returncode == 0 and status_f1 == 200 and live_list_r.returncode == 0
             and own_live_id in live_ids and f1_msg.get("id") in live_ids
             and isinstance(own_seq, int))

        # Stop daemon B -> local queue freezes; post while daemon B is stopped.
        stop_b_inc = run_client(state_b, "daemon", "stop")
        status_f2, f2_msg = http_json(
            "POST", messages_path,
            {"text": "posted while B daemon stopped", "idempotency_key": "live-sync-2"},
            authenticated=False, headers=room_headers,
        )
        f2_id = f2_msg.get("id")
        direct_list_r = run_client(state_b, "room", "list", "--limit", "100")
        direct_ids = [json.loads(line).get("id") for line in direct_list_r.stdout.splitlines() if line.strip()]
        since_r = run_client(state_b, "room", "list", "--since-seq", str(own_seq or 0), "--limit", "100")
        since_ids = [json.loads(line).get("id") for line in since_r.stdout.splitlines() if line.strip()]
        step("room list stays live (not stale) when daemon is stopped and supports --since-seq",
             stop_b_inc.returncode == 0 and status_f2 == 200
             and direct_list_r.returncode == 0 and own_live_id in direct_ids and f2_id in direct_ids
             and since_r.returncode == 0 and f2_id in since_ids and own_live_id not in since_ids)

        offline_env = {**client_env(state_b), "MUSE_UM_RELAY_URL": "http://127.0.0.1:1"}
        offline_list_r = subprocess.run(
            [PY, "-m", "tools.muse_client", "room", "list", "--limit", "10"],
            cwd=str(REPO_ROOT), env=offline_env, capture_output=True, text=True, timeout=15,
        )
        offline_items = [json.loads(line) for line in offline_list_r.stdout.splitlines() if line.strip()]
        step("room list falls back to local queue with stderr warning when Relay is unreachable",
             offline_list_r.returncode == 0 and len(offline_items) > 0
             and "warning:" in offline_list_r.stderr)

        managed_offline_env = client_env(state_b)
        managed_offline_env.pop("MUSE_UM_RELAY_URL")
        managed_offline_env.pop("MUSE_UM_PROXY", None)
        offline_route = state_b / "connection.json"
        offline_route.write_text(json.dumps({"mode": "direct", "relay_url": "http://127.0.0.1:1"}))
        try:
            managed_list = subprocess.run(
                [PY, "-m", "tools.muse_client", "room", "list", "--limit", "10"],
                cwd=REPO_ROOT, env=managed_offline_env, capture_output=True, text=True, timeout=15,
            )
        finally:
            offline_route.unlink()
        step("room list shows cached messages when the saved direct route is unreachable",
             managed_list.returncode == 0 and managed_list.stdout == offline_list_r.stdout
             and "warning:" in managed_list.stderr and "DIRECT_UNREACHABLE" in managed_list.stderr,
             f"rc={managed_list.returncode} {managed_list.stderr.strip()}")

        # Incident 12: stale local queue must not prevent muse-room-watch.sh from waking.
        room_watch_argv = ["bash", str(REPO_ROOT / "hooks" / "muse-room-watch.sh")]
        seed_r = subprocess.run(
            [*room_watch_argv, "--seed"],
            env=client_env(state_b), capture_output=True, text=True, timeout=15,
        )
        quiet_r = subprocess.run(
            room_watch_argv,
            env=client_env(state_b), capture_output=True, text=True, timeout=15,
        )
        stale_msgs = [
            http_json(
                "POST", messages_path,
                {"text": f"stale queue wake {i}", "idempotency_key": f"stale-wake-{i}"},
                authenticated=False, headers=room_headers,
            )
            for i in range(2)
        ]
        stale_ids = [reply.get("id") for _, reply in stale_msgs]
        queue_before_dry = queue_ids()
        dry_r = subprocess.run(
            [*room_watch_argv, "--dry-run"],
            env=client_env(state_b), capture_output=True, text=True, timeout=15,
        )
        step("muse-room-watch --dry-run detects live new messages without mutating stale queue",
             seed_r.returncode == 0 and quiet_r.returncode == 0 and not quiet_r.stdout.strip()
             and all(st == 200 for st, _ in stale_msgs)
             and not any(mid in queue_before_dry for mid in stale_ids)
             and dry_r.returncode == 0 and "would_wake: true" in dry_r.stdout
             and all(mid in dry_r.stdout for mid in stale_ids)
             and queue_ids() == queue_before_dry)

        wake_r = subprocess.run(
            room_watch_argv,
            env=client_env(state_b), capture_output=True, text=True, timeout=15,
        )
        wake_again_r = subprocess.run(
            room_watch_argv,
            env=client_env(state_b), capture_output=True, text=True, timeout=15,
        )
        step("muse-room-watch syncs live state from stale local queue and wakes once",
             wake_r.returncode == 0 and wake_r.stdout.split() == ["WAKE", *stale_ids]
             and all(mid in queue_ids() for mid in stale_ids)
             and wake_again_r.returncode == 0 and not wake_again_r.stdout.strip())

        saved_watch_env = client_env(state_b)
        saved_watch_env.pop("MUSE_UM_RELAY_URL")
        saved_watch_env.pop("MUSE_UM_PROXY", None)
        watch_route = state_b / "connection.json"
        watch_route.write_text(json.dumps({"mode": "direct", "relay_url": RELAY_URL}))
        saved_status, saved_msg = http_json(
            "POST", messages_path, {"text": "saved route wake", "idempotency_key": "saved-route-wake"},
            authenticated=False, headers=room_headers,
        )
        saved_id = saved_msg.get("id", "")
        saved_queue_before = queue_ids()
        try:
            saved_dry = subprocess.run(
                [*room_watch_argv, "--dry-run"], env=saved_watch_env,
                capture_output=True, text=True, timeout=15,
            )
            saved_queue_after_dry = queue_ids()
            saved_wake = subprocess.run(
                room_watch_argv, env=saved_watch_env, capture_output=True, text=True, timeout=15,
            )
        finally:
            watch_route.unlink()
        step("muse-room-watch previews and wakes on a saved route without a URL override",
             saved_status == 200 and saved_id not in saved_queue_before
             and saved_dry.returncode == 0 and "would_wake: true" in saved_dry.stdout
             and saved_id in saved_dry.stdout and saved_queue_before == saved_queue_after_dry
             and saved_wake.returncode == 0 and saved_wake.stdout.split() == ["WAKE", saved_id]
             and queue_ids().count(saved_id) == 1,
             f"dry-run={saved_dry.stdout.strip()!r}, wake={saved_wake.stdout.strip()!r}")
        if saved_id not in queue_ids():
            # Keep the following watchdog scenario independent of this regression.
            subprocess.run(room_watch_argv, env=client_env(state_b), capture_output=True, timeout=15)

        # Requirement 3: SIGKILL dead daemon -> muse-daemon-watch.sh auto-restarts
        # daemon, restores room_joined, cleans up hooks.disabled, and catches up.
        restart_b_r = run_client(state_b, "daemon", "start")
        b_ready = bool(restart_b_r.returncode == 0 and wait_for(lambda: daemon_room_joined(state_b), 20))
        dead_pid = int((state_b / "daemon.pid").read_text().strip()) if b_ready else None
        killed_at = time.monotonic()
        if dead_pid is not None:
            os.kill(dead_pid, signal.SIGKILL)
            wait_for(lambda: not (
                json.loads(run_client(state_b, "daemon", "status", "--json").stdout).get("ok")
            ), 10, interval=0.2)
        stale_disk = json.loads((state_b / "daemon-status.json").read_text())
        dead_status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
        step("SIGKILL leaves a connected snapshot but live status reports a dead PID",
             stale_disk.get("connected") is True and stale_disk.get("pid") == dead_pid
             and dead_status.get("liveness_reason") == "pid_dead"
             and dead_status.get("alive") is False and dead_status.get("connected") is False)
        status_kill, after_kill_msg = http_json(
            "POST", messages_path,
            {"text": "posted while daemon B dead", "idempotency_key": "after-sigkill"},
            authenticated=False, headers=room_headers,
        )
        after_kill_id = after_kill_msg.get("id")
        daemon_watch_r = subprocess.run(
            ["bash", str(REPO_ROOT / "hooks" / "muse-daemon-watch.sh")],
            env=client_env(state_b), capture_output=True, text=True, timeout=45,
        )
        new_pid_text = (state_b / "daemon.pid").read_text().strip() if (state_b / "daemon.pid").exists() else ""
        new_pid = int(new_pid_text) if new_pid_text.isdigit() else None
        after_watch_status = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
        recovered_in = time.monotonic() - killed_at
        wake_after_recover_r = subprocess.run(
            room_watch_argv,
            env=client_env(state_b), capture_output=True, text=True, timeout=15,
        )
        step("muse-daemon-watch auto-restarts SIGKILLed daemon and catches up missed message for wake",
             b_ready and dead_pid is not None and status_kill == 200
             and daemon_watch_r.returncode == 0
             and new_pid is not None and new_pid != dead_pid
             and after_watch_status.get("connected") is True
             and after_watch_status.get("room_joined") is True
             and after_watch_status.get("catchup_complete") is True and recovered_in <= 60
             and not (state_b / "hooks.disabled").exists()
             and wait_queue_contains(state_b, after_kill_id, timeout=10)
             and wake_after_recover_r.returncode == 0
             and wake_after_recover_r.stdout.split() == ["WAKE", after_kill_id])

        run_client(state_b, "daemon", "stop").check_returncode()
        clean = json.loads((state_b / "daemon-status.json").read_text())
        step("clean stop persists an explicit dead state without a PID",
             clean.get("daemon") == "stopped" and clean.get("alive") is False
             and clean.get("pid") is None)
        (state_b / "daemon-status.json").write_text(json.dumps({
            **clean, "connected": True, "room_joined": True, "pid": os.getpid(),
            "heartbeat_at": time.time() - 3600,
        }))
        expired = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
        with (state_b / "room-sync.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            expired_watch = start_proc(
                ["bash", str(REPO_ROOT / "hooks" / "muse-daemon-watch.sh")],
                client_env(state_b), log_dir / "expired-watch.log")
            paused = wait_for(lambda: (state_b / "hooks.disabled").exists()
                              and daemon_room_joined(state_b), 10, interval=0.1)
            during = json.loads(run_client(state_b, "daemon", "status", "--json").stdout)
            early_wake = subprocess.run(room_watch_argv, env=client_env(state_b),
                                        capture_output=True, text=True, timeout=5)
        step("expired heartbeat triggers recovery and room-watch stays quiet until catch-up",
             expired.get("liveness_reason") == "heartbeat_stale"
             and expired.get("alive") is False and expired.get("connected") is False
             and paused and during.get("catchup_complete") is False
             and early_wake.returncode == 0 and not early_wake.stdout
             and expired_watch.wait(timeout=25) == 0
             and not (state_b / "hooks.disabled").exists())

        race_stop = run_client(state_b, "daemon", "stop")
        status_race, race_msg = http_json(
            "POST", messages_path,
            {"text": "assigned during daemon recovery", "idempotency_key": "direct-daemon-race"},
            authenticated=False, headers=room_headers,
        )
        race_id = race_msg.get("id")
        replay_fetched = tmp / "direct-replay-fetched"
        replay_release = tmp / "direct-replay-release"
        paused_direct = start_proc([PY, "-c", r'''
import asyncio
import json
import sys
from pathlib import Path

from tools.muse_client.client import RelayClient, require_relay_url
from tools.muse_client.daemon import sync_room_direct
from tools.muse_client.state import get_state_dir
from tools.muse_client.token_crypto import load_token

fetched, release = map(Path, sys.argv[1:])
state = get_state_dir()
room = json.loads((state / "session.json").read_text())["room_id"]

class PausedClient(RelayClient):
    async def room_list(self, *args, **kwargs):
        page = await super().room_list(*args, **kwargs)
        fetched.touch()
        while not release.exists():
            await asyncio.sleep(0.02)
        return page

async def main():
    async with PausedClient(require_relay_url()) as client:
        account = await client.login(load_token(), via_account_login=True)
        await client.room_join(room)
        await sync_room_direct(client, account["account_id"], room, state)

asyncio.run(asyncio.wait_for(main(), 25))
''', str(replay_fetched), str(replay_release)], client_env(state_b), log_dir / "paused-direct.log")
        paused = wait_for(replay_fetched.exists, 5, interval=0.05)
        try:
            race_start = run_client(state_b, "daemon", "start", timeout=10) if paused else None
            joined_while_paused = bool(
                race_start and race_start.returncode == 0
                and wait_for(lambda: daemon_room_joined(state_b), 5, interval=0.1)
            )
        finally:
            replay_release.touch()
        direct_rc = paused_direct.wait(timeout=10)
        recovered = wait_daemon_connected(state_b, timeout=10)
        copies = queue_ids().count(race_id)
        step("daemon recovery and paused direct replay queue the assignment exactly once",
             race_stop.returncode == 0 and status_race == 200 and paused and joined_while_paused
             and direct_rc == 0 and recovered and copies == 1,
             f"paused={paused}, startup joined={joined_while_paused}, direct rc={direct_rc}, copies={copies}")

        check_hook_cadence(tmp)

        fresh_state = tmp / "fresh-login"
        fresh_state.mkdir()
        shutil.copyfile(state_b / "daemon-status.json", fresh_state / "daemon-status.json")
        fresh_login_env = {"MUSE_UM_ACCOUNT_TOKEN": acc_b["token"]}
        fresh_login = run_client(fresh_state, "login", extra_env=fresh_login_env)
        fresh_post = run_client(fresh_state, "room", "post", "--text", "must not reach previous room")
        step("direct room post after fresh login requires join despite stale daemon status",
             fresh_login.returncode == 0 and fresh_post.returncode != 0
             and "no room joined" in fresh_post.stderr,
             f"login rc={fresh_login.returncode}, post rc={fresh_post.returncode} {fresh_post.stderr.strip()}")
        second_login = run_client(fresh_state, "login", extra_env=fresh_login_env)
        recovered_history = run_client(fresh_state, "room", "list", "--limit", "100")
        recovered_sync = run_client(fresh_state, "room", "sync")
        fresh_session = json.loads((fresh_state / "session.json").read_text())
        step("direct list and sync recover the last room without selecting it after login",
             second_login.returncode == 0 and recovered_history.returncode == 0
             and f2_id in recovered_history.stdout and recovered_sync.returncode == 0
             and fresh_session.get("room_id") is None and fresh_session.get("last_room_id") is None,
             f"list rc={recovered_history.returncode}, sync rc={recovered_sync.returncode}, "
             f"room selected={bool(fresh_session.get('room_id'))}")

        run_client(state_b, "room", "sync", "--json").check_returncode()
        check_client_update(tmp, state_b)

        outage_pid = int((state_b / "daemon.pid").read_text())
        relay.terminate()
        relay.wait(timeout=5)
        retrying = wait_for(daemon_retrying, 15)
        os.kill(outage_pid, signal.SIGSTOP)
        try:
            relay = start_proc(relay_argv, relay_env, log_dir / "relay.log")
            online = wait_for(lambda: http_json("GET", "/api/status", timeout=2)[1]
                              .get("panel_online") is True, 30)
            outage_posts = [http_json("POST", messages_path,
                            {"text": f"while reconnecting {i}", "idempotency_key": f"outage-{i}"},
                            authenticated=False, headers=room_headers) for i in range(2)]
            outage_ids = [msg["id"] for code, msg in outage_posts if code == 200]
        finally:
            os.kill(outage_pid, signal.SIGCONT)
        caught_up = wait_for(lambda: daemon_room_joined(state_b), 30)
        step("same daemon catches up offline posts in order exactly once after Relay returns",
             retrying and online and caught_up and len(outage_ids) == 2
             and int((state_b / "daemon.pid").read_text()) == outage_pid
             and [msg_id for msg_id in queue_ids() if msg_id in outage_ids] == outage_ids)
        return summary()
    finally:
        # Daemons first (clean shutdown via the CLI), then Relay/Panel.
        for state in (state_a, state_b):
            try:
                run_client(state, "daemon", "stop", timeout=15.0)
            except Exception:
                pass
        stop_all()
        if KEEP_LOGS:
            print(f"logs kept in {tmp}", flush=True)
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        stop_all()
        print("\ninterrupted", flush=True)
        sys.exit(130)
