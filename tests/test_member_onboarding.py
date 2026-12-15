#!/usr/bin/env python3
"""E2E tests for third-member (Muse Ads) onboarding, pair/join flow, and member role.

    .venv/bin/python tests/test_member_onboarding.py [--keep-logs]

Uses ONLY mock accounts (Mock Owner, Mock Muse Main, Mock Muse Jeremy,
Mock Muse Ads) against a real local Relay + Panel on a free loopback port.
No real accounts are created and no secrets/tokens/pair codes are printed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable
KEEP_LOGS = "--keep-logs" in sys.argv

MSG_RE = re.compile(r"msg_[0-9a-f]{16}")
ROOM_RE = re.compile(r"room_conn_[0-9a-f]{16}")
ROOT_RE = re.compile(r"root_[0-9a-f]{8}")
SES_RE = re.compile(r"ses_[0-9a-f]{16}")

PANEL_KEY = secrets.token_urlsafe(32)
INVOKE_KEY = secrets.token_urlsafe(32)

results: list[tuple[str, bool, str]] = []
procs: list[subprocess.Popen] = []


def step(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""),
          flush=True)
    return ok


def summary() -> int:
    failed = [r for r in results if not r[1]]
    print(f"\n==== Member onboarding summary: {len(results) - len(failed)}/{len(results)} passed ====",
          flush=True)
    for name, ok, detail in results:
        if not ok:
            print(f"  FAILED: {name} — {detail}", flush=True)
    return 1 if failed else 0


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(fn, timeout: float, interval: float = 0.5):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last


def start_proc(argv: list[str], env: dict, log_path: Path) -> subprocess.Popen:
    log_f = open(log_path, "ab")
    p = subprocess.Popen(argv, cwd=str(REPO_ROOT), env=env,
                         stdout=log_f, stderr=subprocess.STDOUT)
    procs.append(p)
    return p


def stop_all() -> None:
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


def http_json(relay_url: str, method: str, path: str, body: dict | None = None,
              *, token: str | None = None, headers: dict | None = None,
              timeout: float = 10.0) -> tuple[int, dict | list, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(relay_url + path, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}, dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload, dict(exc.headers.items())
    except Exception as exc:
        return 0, {"error": str(exc)}, {}


def run_client(relay_url: str, state_dir: Path, *args: str,
               timeout: float = 30.0,
               extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["MUSE_UM_RELAY_URL"] = relay_url
    env["MUSE_UM_STATE_DIR"] = str(state_dir)
    env.pop("RELAY_INVOKE_KEY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run([PY, "-m", "tools.muse_client", *args],
                          cwd=str(REPO_ROOT), env=env, timeout=timeout,
                          capture_output=True, text=True)


def daemon_status_json(relay_url: str, state_dir: Path) -> dict:
    try:
        r = run_client(relay_url, state_dir, "daemon", "status", "--json", timeout=15.0)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
    except Exception:
        pass
    try:
        return json.loads((state_dir / "daemon-status.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def wait_daemon_connected(relay_url: str, state_dir: Path, timeout: float = 30.0) -> bool:
    return bool(wait_for(lambda: daemon_status_json(relay_url, state_dir).get("connected") is True,
                         timeout, interval=0.5))


def wait_queue_contains(state_dir: Path, msg_id: str, timeout: float = 15.0) -> bool:
    q = state_dir / "room-queue.jsonl"

    def _check():
        try:
            return msg_id in q.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False

    return bool(wait_for(_check, timeout, interval=0.3))


async def _ws_rpc(ws, msg: dict, timeout: float = 15.0) -> dict:
    req_id = msg.get("id")
    await ws.send(json.dumps(msg))
    deadline = time.monotonic() + timeout
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"no reply for {msg.get('type')}")
        raw = await asyncio.wait_for(ws.recv(), timeout=rem)
        reply = json.loads(raw)
        if req_id is None or reply.get("id") == req_id:
            return reply


async def ws_call(ws_url: str, token: str | None, payload: dict,
                  *, headers: dict | None = None) -> dict:
    import websockets
    kwargs = {"additional_headers": headers} if headers else {}
    async with websockets.connect(ws_url, **kwargs) as ws:
        if token is not None:
            login = await _ws_rpc(ws, {"type": "login", "id": "login", "token": token})
            if login.get("type") != "login_result":
                return login
        return await _ws_rpc(ws, payload)


def main() -> int:
    port = pick_free_port()
    relay_url = f"http://127.0.0.1:{port}"
    ws_url = f"ws://127.0.0.1:{port}"

    tmp = Path(tempfile.mkdtemp(prefix="muse-um-member-onboarding-"))
    sandbox = tmp / "sandbox"
    sandbox.mkdir()
    (sandbox / "secret-host-file.txt").write_text("host-only content\n", encoding="utf-8")
    log_dir = tmp / "logs"
    log_dir.mkdir()
    state_file = tmp / "relay-state.json"

    state_main = tmp / "state-mock-muse-main"
    state_jeremy = tmp / "state-mock-muse-jeremy"
    state_ads = tmp / "state-mock-muse-ads"
    for d in (state_main, state_jeremy, state_ads):
        d.mkdir()

    try:
        # 1. Bootstrap mock owner offline
        boot_env = {**os.environ, "RELAY_STATE_FILE": str(state_file)}
        boot = subprocess.run(
            [PY, "-m", "relay.bootstrap", "owner", "--name", "Mock Owner"],
            cwd=str(REPO_ROOT), env=boot_env, capture_output=True, text=True, check=True,
        )
        owner_id = re.search(r"Account ID:\s*(\S+)", boot.stdout).group(1)
        owner_token = re.search(r"Token \(shown once\):\s*(\S+)", boot.stdout).group(1)

        # 2. Start real Relay + Panel on free loopback port
        relay_env = {
            **os.environ,
            "RELAY_HOST": "127.0.0.1",
            "RELAY_PORT": str(port),
            "RELAY_STATE_FILE": str(state_file),
            "RELAY_PANEL_KEY": PANEL_KEY,
            "RELAY_INVOKE_KEY": INVOKE_KEY,
            "RELAY_WEB_ORIGIN": relay_url,
            "RELAY_WEB_ALLOW_HTTP": "1",
        }
        relay_argv = [PY, "-m", "relay.main"]
        relay = start_proc(relay_argv, relay_env, log_dir / "relay.log")
        ok = wait_for(lambda: http_json(relay_url, "GET", "/health", timeout=2)[0] == 200, 20)
        if not step("Relay started on loopback", bool(ok)):
            return summary()

        panel_env = {
            **os.environ,
            "MUSE_UM_RELAY_URL": relay_url,
            "MUSE_UM_ROOT_DIR": str(sandbox),
            "RELAY_PANEL_KEY": PANEL_KEY,
        }
        start_proc([PY, "-m", "app.panel"], panel_env, log_dir / "panel.log")
        ok = wait_for(lambda: http_json(relay_url, "GET", "/api/status", timeout=2)[1].get("panel_online") is True, 20)
        if not step("Panel connected to Relay", bool(ok)):
            return summary()

        # 3. Account creation & role rules (mock accounts only)
        st_main, acc_main, _ = http_json(
            relay_url, "POST", "/api/accounts",
            {"name": "Mock Muse Main", "role": "admin"}, token=owner_token)
        st_jeremy, acc_jeremy, _ = http_json(
            relay_url, "POST", "/api/accounts",
            {"name": "Mock Muse Jeremy", "role": "member"}, token=owner_token)
        st_admin_make_admin, _, _ = http_json(
            relay_url, "POST", "/api/accounts",
            {"name": "Denied Admin", "role": "admin"}, token=acc_main["token"])
        st_admin_make_owner, _, _ = http_json(
            relay_url, "POST", "/api/accounts",
            {"name": "Denied Owner", "role": "owner"}, token=acc_main["token"])
        st_ads, acc_ads, _ = http_json(
            relay_url, "POST", "/api/accounts",
            {"name": "Mock Muse Ads", "role": "member"}, token=acc_main["token"])
        step("role creation rules: owner creates admin/member; admin creates member only",
             st_main == st_jeremy == st_ads == 200
             and acc_main["role"] == "admin"
             and acc_jeremy["role"] == "member"
             and acc_ads["role"] == "member"
             and st_admin_make_admin == 403
             and st_admin_make_owner == 403)

        state_text = state_file.read_text(encoding="utf-8")
        step("relay-state.json stores SHA-256 hashes only, never plaintext tokens",
             all(acc["token"] not in state_text
                 and hashlib.sha256(acc["token"].encode()).hexdigest() in state_text
                 for acc in (acc_main, acc_jeremy, acc_ads)))

        # 4. Pair and start daemons for existing 2 members (Mock Muse Main + Mock Muse Jeremy)
        _, pair_main, _ = http_json(relay_url, "POST", "/api/pair",
                                    {"account_id": acc_main["account_id"]}, token=owner_token)
        _, pair_jeremy, _ = http_json(relay_url, "POST", "/api/pair",
                                      {"account_id": acc_jeremy["account_id"]}, token=acc_main["token"])
        p_main = run_client(relay_url, state_main, "pair", "--code", pair_main["code"],
                            extra_env={"RELAY_INVOKE_KEY": INVOKE_KEY})
        p_jeremy = run_client(relay_url, state_jeremy, "pair", "--code", pair_jeremy["code"])
        s_main = run_client(relay_url, state_main, "daemon", "start",
                            extra_env={"RELAY_INVOKE_KEY": INVOKE_KEY})
        s_jeremy = run_client(relay_url, state_jeremy, "daemon", "start")
        if not step("existing 2 mock members paired and daemons connected",
                    p_main.returncode == p_jeremy.returncode == s_main.returncode == s_jeremy.returncode == 0
                    and wait_daemon_connected(relay_url, state_main)
                    and wait_daemon_connected(relay_url, state_jeremy)):
            return summary()

        # Create shared room + private admin-only room
        r_shared = run_client(relay_url, state_main, "room", "create", "--name", "Phong Chung (Mock)")
        m_shared = ROOM_RE.search(r_shared.stdout)
        shared_room = m_shared.group(0) if m_shared else ""
        st_priv, priv_room_res, _ = http_json(
            relay_url, "POST", "/api/rooms",
            {"name": "Admin Only (Mock)"}, token=acc_main["token"])
        private_room = priv_room_res.get("room_id", "")

        inv_jeremy = run_client(relay_url, state_main, "room", "invite",
                                "--room-id", shared_room, "--account-id", acc_jeremy["account_id"])
        join_jeremy = run_client(relay_url, state_jeremy, "room", "join", "--room-id", shared_room)
        post_main = run_client(relay_url, state_main, "room", "post", "--text", "Chao mung nhom Muse (mock)")
        m_msg_main = MSG_RE.search(post_main.stdout)
        msg_main_id = m_msg_main.group(0) if m_msg_main else ""
        step("existing 2-member room active before onboarding third member",
             bool(shared_room) and st_priv == 200 and bool(private_room)
             and inv_jeremy.returncode == join_jeremy.returncode == post_main.returncode == 0
             and bool(msg_main_id) and wait_queue_contains(state_jeremy, msg_main_id))

        # 5. Pair third member (Mock Muse Ads) via one-time pair code
        st_pair_ads, pair_ads, _ = http_json(
            relay_url, "POST", "/api/pair",
            {"account_id": acc_ads["account_id"]}, token=acc_main["token"])
        pair_code_ads = pair_ads.get("code", "")
        step("pair code issued for Mock Muse Ads and not persisted on disk",
             st_pair_ads == 200 and len(pair_code_ads) == 8
             and pair_ads.get("expires_in") == 300
             and pair_code_ads not in state_file.read_text(encoding="utf-8"))

        p_ads = run_client(relay_url, state_ads, "pair", "--code", pair_code_ads)
        p_ads_reuse = run_client(relay_url, state_ads, "pair", "--code", pair_code_ads)
        p_ads_bad = run_client(relay_url, state_ads, "pair", "--code", "ZZZZ9999")
        pair_out = p_ads.stdout + p_ads.stderr
        token_key_mode = stat.S_IMODE((state_ads / "token-key").stat().st_mode)
        enc_bytes = (state_ads / "account.token").read_bytes()
        step("Mock Muse Ads pairs once, rejects reuse/invalid code, encrypts token without leaking secrets",
             p_ads.returncode == 0
             and p_ads_reuse.returncode != 0 and "BAD_MESSAGE" in p_ads_reuse.stderr
             and p_ads_bad.returncode != 0 and "BAD_MESSAGE" in p_ads_bad.stderr
             and acc_ads["token"] not in pair_out
             and pair_code_ads not in pair_out
             and not ROOT_RE.search(pair_out)
             and not SES_RE.search(pair_out)
             and token_key_mode == 0o600
             and acc_ads["token"].encode() not in enc_bytes)

        s_ads = run_client(relay_url, state_ads, "daemon", "start")
        ads_connected = wait_daemon_connected(relay_url, state_ads)
        ads_status_text = run_client(relay_url, state_ads, "daemon", "status").stdout
        step("Mock Muse Ads daemon starts connected (not yet in room) and leaks no secrets",
             s_ads.returncode == 0 and ads_connected
             and "connected: true" in ads_status_text
             and "room_joined: false" in ads_status_text
             and not ROOT_RE.search(ads_status_text)
             and not SES_RE.search(ads_status_text)
             and acc_ads["token"] not in ads_status_text)

        # 6. Pre-invite isolation: third member cannot access uninvited room
        join_denied = run_client(relay_url, state_ads, "room", "join", "--room-id", shared_room)
        st_rooms_pre, rooms_pre, _ = http_json(relay_url, "GET", "/api/rooms", token=acc_ads["token"])
        http_pre_denied = [
            http_json(relay_url, "GET", f"/api/rooms/{shared_room}/messages", token=acc_ads["token"])[0],
            http_json(relay_url, "POST", f"/api/rooms/{shared_room}/messages",
                      {"text": "uninvited", "idempotency_key": "pre-1"}, token=acc_ads["token"])[0],
            http_json(relay_url, "POST", f"/api/rooms/{shared_room}/ack",
                      {"seq": 1}, token=acc_ads["token"])[0],
            http_json(relay_url, "GET", f"/api/rooms/{shared_room}/members", token=acc_ads["token"])[0],
        ]
        ws_pre_list = asyncio.run(ws_call(ws_url, acc_ads["token"],
                                          {"type": "room_list", "id": "pre-list", "room_id": shared_room}))
        ws_pre_members = asyncio.run(ws_call(ws_url, acc_ads["token"],
                                             {"type": "room_members", "id": "pre-mem", "room_id": shared_room}))
        step("before invite, Mock Muse Ads cannot join, list, read, post or ack the shared room",
             join_denied.returncode != 0 and "FORBIDDEN" in join_denied.stderr
             and st_rooms_pre == 200 and rooms_pre == []
             and all(code == 404 for code in http_pre_denied)
             and ws_pre_list.get("code") == "NOT_FOUND"
             and ws_pre_members.get("code") == "NOT_FOUND")

        # 7. Invite + Join third member into 3-member room
        inv_ads = run_client(relay_url, state_main, "room", "invite",
                             "--room-id", shared_room, "--account-id", acc_ads["account_id"])
        join_ads = run_client(relay_url, state_ads, "room", "join", "--room-id", shared_room)
        ads_st_after = daemon_status_json(relay_url, state_ads)
        member_names = {m.get("name") for m in ads_st_after.get("room_members", [])}
        step("after invite, Mock Muse Ads joins and sees all 3 room members",
             inv_ads.returncode == 0 and join_ads.returncode == 0
             and ads_st_after.get("room_joined") is True
             and member_names == {"Mock Muse Main", "Mock Muse Jeremy", "Mock Muse Ads"})

        # 8. 3-way room messaging (post, reply, list) + isolation of other room
        post_ads = run_client(relay_url, state_ads, "room", "post", "--text", "Mock Muse Ads da vao phong")
        m_msg_ads = MSG_RE.search(post_ads.stdout)
        msg_ads_id = m_msg_ads.group(0) if m_msg_ads else ""
        ads_queue_raw = (state_ads / "room-queue.jsonl").read_text(encoding="utf-8") \
            if (state_ads / "room-queue.jsonl").exists() else ""
        step("Mock Muse Ads post broadcasts to both Muse Main and Muse Jeremy (not self-queued)",
             post_ads.returncode == 0 and bool(msg_ads_id)
             and wait_queue_contains(state_main, msg_ads_id)
             and wait_queue_contains(state_jeremy, msg_ads_id)
             and msg_ads_id not in ads_queue_raw)

        reply_jeremy = run_client(relay_url, state_jeremy, "room", "reply",
                                  "--id", msg_ads_id, "--text", "Chao Mock Muse Ads tu Jeremy")
        m_rep_j = MSG_RE.search(reply_jeremy.stdout)
        rep_j_id = m_rep_j.group(0) if m_rep_j else ""
        ads_got_reply = bool(rep_j_id) and wait_queue_contains(state_ads, rep_j_id)
        reply_ads = run_client(relay_url, state_ads, "room", "reply",
                               "--id", rep_j_id, "--text", "Da nhan tin tu Jeremy")
        m_rep_a = MSG_RE.search(reply_ads.stdout)
        rep_a_id = m_rep_a.group(0) if m_rep_a else ""
        list_ads = run_client(relay_url, state_ads, "room", "list", "--limit", "10")
        step("3-way replies and room list work for Mock Muse Ads",
             reply_jeremy.returncode == 0 and ads_got_reply
             and reply_ads.returncode == 0 and bool(rep_a_id)
             and wait_queue_contains(state_main, rep_a_id)
             and wait_queue_contains(state_jeremy, rep_a_id)
             and list_ads.returncode == 0 and rep_j_id in list_ads.stdout)

        st_rooms_post, rooms_post, _ = http_json(relay_url, "GET", "/api/rooms", token=acc_ads["token"])
        st_priv_http, _, _ = http_json(relay_url, "GET", f"/api/rooms/{private_room}/messages", token=acc_ads["token"])
        priv_join_cli = run_client(relay_url, state_ads, "room", "join", "--room-id", private_room)
        step("Mock Muse Ads sees only invited rooms; uninvited private room remains isolated",
             st_rooms_post == 200
             and [r["room_id"] for r in rooms_post] == [shared_room]
             and st_priv_http == 404
             and priv_join_cli.returncode != 0 and "FORBIDDEN" in priv_join_cli.stderr)

        # 9. Full member permission enforcement (HTTP, CLI, WS)
        http_admin_checks = [
            http_json(relay_url, "GET", "/api/accounts", token=acc_ads["token"])[0],
            http_json(relay_url, "POST", "/api/accounts", {"name": "Rogue"}, token=acc_ads["token"])[0],
            http_json(relay_url, "POST", "/api/pair", {"account_id": acc_ads["account_id"]}, token=acc_ads["token"])[0],
            http_json(relay_url, "POST", "/api/rooms", {"name": "Rogue Room"}, token=acc_ads["token"])[0],
            http_json(relay_url, "GET", "/api/rooms?scope=all", token=acc_ads["token"])[0],
            http_json(relay_url, "POST", f"/api/rooms/{shared_room}/invite",
                      {"account_id": owner_id}, token=acc_ads["token"])[0],
            http_json(relay_url, "POST", "/api/revoke", {"account_id": acc_jeremy["account_id"]}, token=acc_ads["token"])[0],
            http_json(relay_url, "GET", f"/api/tokens?account_id={acc_ads['account_id']}", token=acc_ads["token"])[0],
        ]
        step("member receives 403 on every HTTP administrative endpoint",
             all(code == 403 for code in http_admin_checks),
             f"codes={http_admin_checks}")

        cli_create = run_client(relay_url, state_ads, "room", "create", "--name", "Blocked")
        cli_invite = run_client(relay_url, state_ads, "room", "invite",
                                "--room-id", shared_room, "--account-id", owner_id)
        cli_invoke = run_client(relay_url, state_ads, "invoke", "--tool", "list_dir", "--args", "{}",
                                extra_env={"RELAY_INVOKE_KEY": INVOKE_KEY})
        sample_upload = tmp / "blocked-upload.bin"
        sample_upload.write_bytes(b"member-cannot-upload")
        cli_upload = run_client(
            relay_url, state_ads, "invoke", "--tool", "write_file",
            "--args", '{"path":"blocked.bin","mode":"create"}',
            "--chunked-file", str(sample_upload),
            extra_env={"RELAY_INVOKE_KEY": INVOKE_KEY},
        )
        ws_hello = asyncio.run(ws_call(ws_url, None, {"type": "hello", "id": "h1", "root_dir": "/tmp", "name": "Rogue"}))
        step("member blocked from room_create, room_invite, invoke, chunked upload (even with RELAY_INVOKE_KEY) and Panel hello",
             cli_create.returncode != 0 and "FORBIDDEN" in cli_create.stderr
             and cli_invite.returncode != 0 and "FORBIDDEN" in cli_invite.stderr
             and cli_invoke.returncode != 0 and "FORBIDDEN" in cli_invoke.stderr
             and cli_upload.returncode != 0 and "FORBIDDEN" in cli_upload.stderr
             and ws_hello.get("code") == "FORBIDDEN")

        # 10. Browser / Phòng Chung Web UI session for Mock Muse Ads (pair code login)
        _, web_pair, _ = http_json(relay_url, "POST", "/api/pair",
                                   {"account_id": acc_ads["account_id"]}, token=acc_main["token"])
        origin = {"Origin": relay_url}
        st_web_login, _, web_headers = http_json(
            relay_url, "POST", "/api/session", {"code": web_pair["code"]}, headers=origin)
        set_cookie = web_headers.get("Set-Cookie", "")
        cookie_hdr = set_cookie.split(";", 1)[0]
        browser_hdrs = {**origin, "Cookie": cookie_hdr}
        st_me, me_body, _ = http_json(relay_url, "GET", "/api/session", headers=browser_hdrs)
        st_web_msgs, web_msgs, _ = http_json(relay_url, "GET", f"/api/rooms/{shared_room}/messages", headers=browser_hdrs)
        st_web_post, web_posted, _ = http_json(
            relay_url, "POST", f"/api/rooms/{shared_room}/messages",
            {"text": "Web post tu Mock Muse Ads", "idempotency_key": "ads-web-1"}, headers=browser_hdrs)
        st_web_ack, web_ack, _ = http_json(
            relay_url, "POST", f"/api/rooms/{shared_room}/ack",
            {"seq": web_posted.get("seq", 0)}, headers=browser_hdrs)
        st_web_admin, _, _ = http_json(relay_url, "GET", "/api/accounts", headers=browser_hdrs)
        st_web_priv, _, _ = http_json(relay_url, "GET", f"/api/rooms/{private_room}/messages", headers=browser_hdrs)

        async def web_ws_invoke_blocked() -> bool:
            import websockets
            ws_h = {"Cookie": cookie_hdr, "X-Muse-Invoke": INVOKE_KEY}
            async with websockets.connect(ws_url + "/ws", origin=relay_url, additional_headers=ws_h) as ws:
                res = await _ws_rpc(ws, {"type": "invoke", "id": "web-inv"})
                return res.get("code") == "FORBIDDEN"

        step("Phong Chung web session for member: HttpOnly cookie, role=member, room access works, admin/invoke blocked",
             st_web_login == 200 and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie
             and st_me == 200 and me_body == {"account_id": acc_ads["account_id"], "name": "Mock Muse Ads", "role": "member"}
             and st_web_msgs == 200 and len(web_msgs.get("messages", [])) >= 3
             and st_web_post == 200 and st_web_ack == 200 and web_ack.get("ack_seq") == web_posted.get("seq")
             and st_web_admin == 403 and st_web_priv == 404
             and asyncio.run(web_ws_invoke_blocked()))

        # 11. Relay restart persistence & automatic rejoin for Mock Muse Ads
        ads_pid_before = (state_ads / "daemon.pid").read_text(encoding="utf-8")
        ads_token_before = (state_ads / "account.token").read_bytes()
        ads_session_before = json.loads((state_ads / "session.json").read_text(encoding="utf-8"))["session_id"]

        relay.kill()
        relay.wait(timeout=5)
        relay = start_proc(relay_argv, relay_env, log_dir / "relay.log")
        ok = wait_for(lambda: http_json(relay_url, "GET", "/api/status", timeout=2)[1].get("panel_online") is True, 20)
        if not step("Relay restarted and Panel reconnected", bool(ok)):
            return summary()

        def ads_rejoined() -> bool:
            try:
                cur = json.loads((state_ads / "session.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            st = daemon_status_json(relay_url, state_ads)
            return (cur.get("session_id") not in (None, ads_session_before)
                    and cur.get("room_id") == shared_room
                    and st.get("connected") is True
                    and st.get("room_joined") is True)

        rejoined_ok = bool(wait_for(ads_rejoined, 30, interval=0.5))
        post_after_restart = run_client(relay_url, state_ads, "room", "reply",
                                        "--id", msg_main_id, "--text", "Rejoined sau khi Relay restart")
        step("Mock Muse Ads daemon auto-rejoins 3-member room after Relay restart without re-pairing",
             rejoined_ok
             and (state_ads / "daemon.pid").read_text(encoding="utf-8") == ads_pid_before
             and (state_ads / "account.token").read_bytes() == ads_token_before
             and post_after_restart.returncode == 0
             and bool(MSG_RE.search(post_after_restart.stdout)))

        # 12. Offboarding (revocation) closes both native and web sockets + recovery via fresh pair code
        _, web_pair2, _ = http_json(relay_url, "POST", "/api/pair",
                                    {"account_id": acc_ads["account_id"]}, token=acc_main["token"])
        _, _, web_hdrs2 = http_json(relay_url, "POST", "/api/session",
                                    {"code": web_pair2["code"]}, headers=origin)
        cookie_hdr2 = web_hdrs2.get("Set-Cookie", "").split(";", 1)[0]
        browser_hdrs2 = {**origin, "Cookie": cookie_hdr2}

        async def verify_revocation_closes_both_sockets() -> tuple[bool, bool]:
            import websockets
            async with websockets.connect(ws_url) as native_ws, \
                    websockets.connect(ws_url + "/ws", origin=relay_url,
                                       additional_headers={"Cookie": cookie_hdr2}) as web_ws:
                login_res = await _ws_rpc(native_ws, {"type": "login", "id": "rev-login", "token": acc_ads["token"]})
                assert login_res.get("type") == "login_result"
                st_rev, _, _ = http_json(relay_url, "POST", "/api/revoke",
                                         {"account_id": acc_ads["account_id"]}, token=acc_main["token"])
                assert st_rev == 200
                await asyncio.wait_for(native_ws.wait_closed(), 5)
                await asyncio.wait_for(web_ws.wait_closed(), 5)
                return native_ws.close_code == 4001, web_ws.close_code == 4001

        native_closed, web_closed = asyncio.run(verify_revocation_closes_both_sockets())
        st_cookie_after, _, _ = http_json(relay_url, "GET", "/api/session", headers=browser_hdrs2)
        old_token_login = asyncio.run(ws_call(ws_url, acc_ads["token"], {"type": "ping", "id": "p"}))
        step("revoking Mock Muse Ads closes native and web sockets (4001) and invalidates cookie/tokens",
             native_closed and web_closed
             and st_cookie_after == 401
             and old_token_login.get("code") == "AUTH_REQUIRED")

        _, recover_pair, _ = http_json(relay_url, "POST", "/api/pair",
                                       {"account_id": acc_ads["account_id"]}, token=acc_main["token"])
        recovered = asyncio.run(ws_call(ws_url, None,
                                        {"type": "pair", "id": "rec", "code": recover_pair["code"]}))
        new_token = recovered.get("token", "")
        old_still_dead = asyncio.run(ws_call(ws_url, acc_ads["token"], {"type": "ping", "id": "p2"}))
        st_rec_rooms, rec_rooms, _ = http_json(relay_url, "GET", "/api/rooms", token=new_token)
        step("host-issued pair code recovers revoked member with fresh token and preserves room membership",
             recovered.get("type") == "pair_result" and bool(new_token)
             and old_still_dead.get("code") == "AUTH_REQUIRED"
             and st_rec_rooms == 200
             and [r["room_id"] for r in rec_rooms] == [shared_room])

        return summary()
    finally:
        for state in (state_main, state_jeremy, state_ads):
            try:
                run_client(relay_url, state, "daemon", "stop", timeout=10.0)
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
