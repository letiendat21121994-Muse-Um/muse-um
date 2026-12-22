"""muse-um Relay — HTTP + WebSocket server on one port (PROTOCOL.md §§0-9, 15).

Run from the repo root::

    python -m relay.main

Configuration comes from the environment (see ``relay/config.py``):
``RELAY_HOST`` (default ``127.0.0.1``) and ``RELAY_PORT`` (default ``8000``).
Only loopback or Tailscale bind addresses are allowed.

Accounts and bounded room history survive restart; pair codes, live
sessions and Panel roots do not (PROTOCOL.md §3).

Security: never log a login token, root_id or session_id value — only
masked account/room prefixes and counts (PROTOCOL.md §15).

NOTE — POST bodies vs ``websockets.serve`` (PROTOCOL.md §0 vs §9):
§0 mandates ``websockets.serve(..., process_request=...)``, but
websockets 17.4's HTTP handshake parser rejects *any* request whose
``Content-Length`` is not ``0`` ("unsupported request body"), so a plain
``process_request`` implementation can never receive a JSON POST body —
``POST /api/accounts`` etc. (§9) would fail before ``process_request``
runs. This server therefore passes ``create_connection`` with
:class:`RelayServerConnection`, which intercepts the pre-handshake bytes,
stashes a plain-HTTP request body, and re-presents the request to the
handshake parser with ``Content-Length: 0``. WebSocket upgrades pass
through untouched. The server is still ``websockets.serve`` +
``process_request`` on a single port; only the body is recovered.
Chunked ``Transfer-Encoding`` is not supported (websockets rejects it).
"""

from __future__ import annotations

import asyncio
import hmac
import http
import ipaddress
import json
import logging
import os
import re
import secrets
import ssl
import sys
import time
import urllib.parse
from pathlib import Path

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.protocol import State

try:  # `python -m relay.main` from the repo root
    from relay import auth, host_status, storage
    from relay.config import RelayConfig, load_config
except ImportError:  # `python relay/main.py`
    import auth
    import host_status
    import storage
    from config import RelayConfig, load_config

log = logging.getLogger("relay")

MAX_WS_SIZE = 1_048_576
# A maximum-length room message (65536 chars) as JSON needs well over
# the old 64 KiB body cap, even ASCII-escaped; 1 MiB covers it.
MAX_HTTP_BODY = 1024 * 1024
# room_list pages are trimmed to this JSON size so a page of long
# non-ASCII messages never exceeds the 1 MB WebSocket/IPC frame limit.
PAGE_BYTE_BUDGET = 512_000
PAIR_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
PAIR_CODE_LENGTH = 8
PAIR_TTL_SECONDS = 300
MAX_PAIR_TTL_SECONDS = 1800
INVOKE_TIMEOUT_SECONDS = 120

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "app" / "static"

PLACEHOLDER_INDEX = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>muse-um Relay</title></head>
<body>
<h1>muse-um Relay</h1>
<p>The Relay is running. The Panel web UI has not been installed yet
(<code>app/static/index.html</code> is missing).</p>
<ul>
<li><a href="/health">/health</a></li>
<li><a href="/api/status">/api/status</a></li>
<li><a href="/api/accounts">/api/accounts</a></li>
<li><a href="/api/rooms">/api/rooms</a></li>
</ul>
</body></html>
"""

_STATIC_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------------------
# IDs (PROTOCOL.md §1 — all generated live with `secrets`)
# ---------------------------------------------------------------------------

def _new_account_id() -> str:
    return "acc_" + secrets.token_hex(8)


def _new_room_id() -> str:
    return "room_conn_" + secrets.token_hex(8)


def _new_session_id() -> str:
    return "ses_" + secrets.token_hex(8)


def _new_root_id() -> str:
    return "root_" + secrets.token_hex(4)


def _new_message_id() -> str:
    return "msg_" + secrets.token_hex(8)


def _new_pair_code() -> str:
    return "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(PAIR_CODE_LENGTH))


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _token_hash(token: str) -> str:
    return auth.digest(token)


def _token_id(digest: str) -> str:
    return _token_hash(digest)[:32]


def _short(value: str, keep: int = 12) -> str:
    """Masked id for logs, e.g. ``acc_d1b23e…`` (never a full secret)."""
    if not isinstance(value, str):
        return "?"
    return value[:keep] + "…" if len(value) > keep else value


# ---------------------------------------------------------------------------
# Relay state (PROTOCOL.md §3)
# ---------------------------------------------------------------------------

class RelayState:
    def __init__(self, config: RelayConfig) -> None:
        self.state_file = config.state_file
        self.history_limit = config.history_limit
        self.max_message_chars = config.max_message_chars
        self.audit_limit = config.audit_limit
        self.max_tokens = config.max_tokens
        self.accounts, self.rooms, self.audit = storage.load(self.state_file, self.history_limit)
        for account in self.accounts.values():
            account["token_hashes"] = account["token_hashes"][-self.max_tokens:]
        self.audit = self.audit[-self.audit_limit:]
        self.auth = auth.Auth()
        self.pair_key = secrets.token_bytes(32)
        self.pair_codes: dict[str, dict] = {}     # HMAC -> {account_id, expires_at, recover}
        self.sessions: dict[str, dict] = {}       # session_id -> {"account_id"}
        self.panel_ws = None                      # at most one Panel connection
        self.panel_root_id: str | None = None
        self.panel_root_dir: str | None = None
        self.panel_name: str | None = None
        # invoke_id -> {"ws", "request_id"} for invokes awaiting a Panel reply
        self.pending_invokes: dict[str, dict] = {}
        self.connections: set = set()             # all live WS connections
        self.conn_meta: dict = {}                 # ws -> per-connection state

    def commit(self, *, accounts=None, rooms=None, event=None) -> None:
        accounts = self.accounts if accounts is None else accounts
        rooms = self.rooms if rooms is None else rooms
        audit = self.audit if event is None else [*self.audit, {**event, "ts": time.time()}][-self.audit_limit:]
        storage.save(self.state_file, accounts, rooms, audit)
        self.accounts, self.rooms, self.audit = accounts, rooms, audit

    def put_account(self, account_id: str, account: dict, *, event=None, reply_socket=None) -> None:
        prior = self.accounts.get(account_id, {}).get("token_hashes", [])
        self.commit(accounts=self.accounts | {account_id: account}, event=event)
        revoked = {_token_id(digest) for digest in prior if digest not in account["token_hashes"]}
        if revoked or account["revoked"]:
            for ws, meta in self.conn_meta.items():
                if (ws is not reply_socket and meta["account_id"] == account_id
                        and (account["revoked"] or meta.get("token_id") in revoked)):
                    asyncio.create_task(ws.close(4001, "account credential revoked"))

    def issue_pair_token(self, account_id: str) -> str:
        account = self.accounts[account_id]
        token = _new_token()
        hashes = [] if account["revoked"] else account["token_hashes"]
        self.put_account(account_id, {**account, "revoked": False,
                                      "token_hashes": [*hashes, _token_hash(token)][-self.max_tokens:]})
        return token

    def put_room(self, room_id: str, room: dict, *, event=None) -> None:
        self.commit(rooms=self.rooms | {room_id: room}, event=event)

    def add_member(self, room_id: str, account_id: str, *, event=None) -> dict:
        room = self.rooms[room_id]
        if account_id not in room["members"]:
            room = {**room, "members": room["members"] | {account_id}}
            self.put_room(room_id, room, event=event)
        return room

    def append_message(self, room_id: str, message: dict, key=None) -> dict:
        room = self.rooms[room_id]
        seq = room["last_seq"] + 1
        message = {**message, "seq": seq}
        index = room["idempotency"]
        if key is not None:
            account_id = message["author_account_id"]
            entries = index.get(account_id, {})
            record = {"id": message["id"], "seq": seq}
            message["idempotency_key"] = key
            index = index | {account_id: entries | {key: record}}
        messages = [*room["messages"], message][-self.history_limit:]
        self.put_room(room_id, {**room, "messages": messages, "last_seq": seq,
                               "idempotency": index})
        return message

    def pair_digest(self, code: str) -> str:
        return hmac.digest(self.pair_key, code.encode("ascii"), "sha256").hex()

    def redeem_pair(self, code, ip, *, issue_token):
        now = time.monotonic()
        if not self.auth.rate_limit("redeem-ip", ip, 30):
            return 429, None, None
        if (not isinstance(code, str) or len(code) != PAIR_CODE_LENGTH
                or any(char not in PAIR_CODE_ALPHABET for char in code)):
            return 401, None, None
        digest = self.pair_digest(code)
        entry = self.pair_codes.get(digest)
        if not entry or entry["expires_at"] <= now:
            return 401, None, None
        account_id = entry["account_id"]
        if not self.auth.rate_limit("redeem-account", account_id, 10):
            return 429, None, None
        account = self.accounts[account_id]
        if account["revoked"] and not entry.get("recover"):
            return 401, None, None
        if issue_token:
            credential = self.issue_pair_token(account_id)
        else:
            credential = self.auth.start_session(account_id)
            if credential is None:
                return 429, None, None
            if account["revoked"]:
                try:
                    self.put_account(account_id, {**account, "revoked": False})
                except storage.StateWriteError:
                    state_cookie = credential.split(";", 1)[0].split("=", 1)[1]
                    self.auth.sessions.pop(auth.digest(state_cookie), None)
                    raise
        del self.pair_codes[digest]
        return 200, account_id, credential

    @property
    def panel_online(self) -> bool:
        return self.panel_ws is not None and self.panel_root_id is not None


def _members_list(state: RelayState, room: dict) -> list[dict]:
    """Room members as [{account_id, name}] (PROTOCOL.md §4)."""
    out = []
    for account_id in sorted(room["members"]):
        account = state.accounts.get(account_id)
        out.append({"account_id": account_id, "name": account["name"] if account else ""})
    return out


def _account(name: str, token: str, role: str = "member") -> dict:
    return {"name": name, "token_hashes": [_token_hash(token)], "role": role,
            "revoked": False, "created_at": time.time()}


def _room(name: str, members: set[str]) -> dict:
    return {"name": name, "members": members, "messages": [], "last_seq": 0,
            "acks": {}, "idempotency": {}}


def _event(action: str, actor: str | None, **target: str) -> dict:
    return {"action": action, "actor_account_id": actor, **target}


def _peer(connection):
    return (connection.remote_address or ("unknown",))[0]


def _fit_page(messages, *, keep_newest):
    """Trim a page to PAGE_BYTE_BUDGET of JSON, keeping at least one.

    Sizes are measured once per message and accumulated, so trimming a
    5000-message history stays linear instead of re-serialising the
    whole page after dropping each message.
    """
    sizes = [len(json.dumps(message)) + 2 for message in messages]
    if sum(sizes) <= PAGE_BYTE_BUDGET:
        return messages
    total, keep = 0, 0
    order = reversed(sizes) if keep_newest else iter(sizes)
    for size in order:
        if keep and total + size > PAGE_BYTE_BUDGET:
            break
        total += size
        keep += 1
    return messages[-keep:] if keep_newest else messages[:keep]


def _cursor(room, account_id, since_seq, limit, *, before_seq=None):
    if since_seq is not None:
        messages = [m for m in room["messages"] if m["seq"] > since_seq][:limit]
        messages = _fit_page(messages, keep_newest=False)
    else:
        messages = [m for m in room["messages"] if before_seq is None or m["seq"] < before_seq][-limit:]
        messages = _fit_page(messages, keep_newest=True)
    return {"messages": messages, "next_seq": messages[-1]["seq"] if messages else (since_seq or 0),
            "last_seq": room["last_seq"], "ack_seq": room["acks"].get(account_id, 0),
            "first_seq": room["messages"][0]["seq"] if room["messages"] else 1}


def _ack(state, room_id, account_id, seq):
    room = state.rooms[room_id]
    if type(seq) is not int or not 0 <= seq <= room["last_seq"]:
        raise ValueError("invalid ack sequence")
    current = room["acks"].get(account_id, 0)
    if seq > current:
        state.put_room(room_id, {**room, "acks": room["acks"] | {account_id: seq}})
    return max(current, seq)


def _post(state, room_id, account_id, text, reply_to, key):
    room = state.rooms[room_id]
    if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 128):
        raise ValueError("invalid idempotency key")
    if key is not None:
        prior = room["idempotency"].get(account_id, {}).get(key)
        if prior is not None:
            return prior, None
    if (not isinstance(text, str) or not text.strip()
            or len(text) > state.max_message_chars):
        raise ValueError(
            f"text must contain 1 to {state.max_message_chars} characters")
    if reply_to is not None and not any(m["id"] == reply_to for m in room["messages"]):
        raise ValueError("reply_to message not found in room history")
    message = state.append_message(room_id, {
        "id": _new_message_id(), "room_id": room_id, "author_account_id": account_id,
        "author_name": state.accounts[account_id]["name"], "text": text,
        "reply_to": reply_to, "ts": time.time(),
    }, key)
    return {"id": message["id"], "seq": message["seq"]}, message


# ---------------------------------------------------------------------------
# HTTP body recovery (see module docstring: websockets rejects POST bodies)
# ---------------------------------------------------------------------------

class RelayServerConnection(ServerConnection):
    """ServerConnection that recovers plain-HTTP POST bodies.

    Before the WebSocket handshake, incoming bytes are buffered until the
    header block is complete. For a plain HTTP request with a body, the
    body is stashed in ``self.http_body`` and only the headers — with
    ``Content-Length`` rewritten to ``0`` — are fed to websockets, whose
    handshake parser otherwise rejects the request outright. WebSocket
    upgrade requests are passed through byte-for-byte.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.http_body: bytes = b""
        self._http_buf = bytearray()
        self._http_preamble_done = False

    def data_received(self, data: bytes) -> None:  # noqa: D102
        if self._http_preamble_done or self.protocol.state is not State.CONNECTING:
            self._http_preamble_done = True
            super().data_received(data)
            return
        self._http_buf += data
        head_end = self._http_buf.find(b"\r\n\r\n")
        if (head_end == -1 and len(self._http_buf) > 16384) or head_end > 16384:
            self.transport.close()
            return
        if head_end == -1:
            return  # headers not complete yet; wait for more bytes
        head = bytes(self._http_buf[:head_end])
        lines = head.split(b"\r\n")
        is_upgrade = any(
            line.lower().startswith(b"upgrade:") and b"websocket" in line.lower()
            for line in lines[1:]
        )
        content_length = 0
        has_transfer_encoding = False
        for line in lines[1:]:
            lowered = line.lower()
            if lowered.startswith(b"content-length:"):
                try:
                    content_length = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    content_length = 0
            elif lowered.startswith(b"transfer-encoding:"):
                has_transfer_encoding = True
        if content_length < 0 or (not is_upgrade and content_length > MAX_HTTP_BODY):
            self.transport.close()
            return
        if is_upgrade or has_transfer_encoding or content_length == 0:
            # Nothing to recover: hand the bytes over unchanged.
            self._http_preamble_done = True
            buffered = bytes(self._http_buf)
            self._http_buf = bytearray()
            super().data_received(buffered)
            return
        total = head_end + 4 + content_length
        if len(self._http_buf) < total:
            return  # body not complete yet; wait for more bytes
        self.http_body = bytes(self._http_buf[head_end + 4:total])
        new_lines = [
            line if not line.lower().startswith(b"content-length:")
            else b"Content-Length: 0"
            for line in lines
        ]
        self._http_preamble_done = True
        self._http_buf = bytearray()
        super().data_received(b"\r\n".join(new_lines) + b"\r\n\r\n")

    def eof_received(self) -> None:  # noqa: D102
        if self._http_buf:
            # Flush whatever was buffered and let websockets decide.
            buffered = bytes(self._http_buf)
            self._http_buf = bytearray()
            self._http_preamble_done = True
            super().data_received(buffered)
        super().eof_received()


# ---------------------------------------------------------------------------
# HTTP API (PROTOCOL.md §9)
# ---------------------------------------------------------------------------

def _http_response(status: int, body: bytes, content_type: str) -> Response:
    headers = Headers([
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"),
    ])
    return Response(status, http.HTTPStatus(status).phrase, headers, body)


def _json_response(status: int, payload) -> Response:
    return _http_response(
        status,
        json.dumps(payload).encode("utf-8"),
        "application/json; charset=utf-8",
    )


def _parse_json_body(connection, request: Request):
    """Parse the recovered POST body (b"" when there is none)."""
    raw = getattr(connection, "http_body", b"") or b""
    if not raw:
        return {}, None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "invalid JSON body"
    if not isinstance(parsed, dict):
        return None, "JSON body must be an object"
    return parsed, None


async def process_request(state: RelayState, connection, request: Request):
    """``websockets.serve`` process_request hook: HTTP on the same port."""
    upgrade = auth.header(request, "Upgrade")
    if upgrade and upgrade.lower() == "websocket":
        if len(state.connections) >= auth.MAX_CONNECTIONS:
            return _json_response(503, {"error": "connection limit"})
        origins = request.headers.get_all("Origin")
        cookies = request.headers.get_all("Cookie")
        if origins or cookies:
            if request.path != "/ws" or not state.auth.valid_origin(request):
                return _json_response(403, {"error": "invalid websocket origin"})
            key = state.auth.cookie_session(request)
            if not state.auth.session_account(key, state.accounts):
                return _json_response(401, {"error": "login required"})
        elif request.path != "/":
            return _json_response(403, {"error": "browser socket requires a session"})
        elif _preauth_full(state, connection, request):
            return _json_response(503, {"error": "unauthenticated connection limit"})
        return None  # WebSocket handshake — let websockets handle it.
    try:
        return await _handle_http(state, connection, request)
    except storage.StateWriteError:
        log.exception("Could not persist Relay state")
        return _json_response(500, {"error": "could not save Relay state"})


async def _handle_http(state: RelayState, connection, request: Request) -> Response:
    split = urllib.parse.urlsplit(request.path)
    path = urllib.parse.unquote(split.path)
    if len(path) > 1:
        path = path.rstrip("/")
    query = urllib.parse.parse_qs(split.query)
    method = request.method.upper()

    body, body_error = _parse_json_body(connection, request)
    if body is None:
        return _json_response(400, {"error": body_error})

    def param(name: str):
        if method != "GET":
            return body.get(name)
        values = query.get(name)
        return values[0] if values else None

    # -- GET /health ------------------------------------------------------
    if path == "/health" and method == "GET":
        return _json_response(200, {
            "status": "ok",
            "panel_online": state.panel_online,
            "accounts": len(state.accounts),
            "rooms": len(state.rooms),
            **({"host_watchdog": watchdog} if (watchdog := host_status.read_status()) is not None else {}),
        })

    # -- GET / ------------------------------------------------------------
    if path == "/" and method == "GET":
        index = STATIC_DIR / "index.html"
        if index.is_file():
            return _http_response(200, index.read_bytes(), "text/html; charset=utf-8")
        return _http_response(200, PLACEHOLDER_INDEX.encode("utf-8"), "text/html; charset=utf-8")

    # -- GET /static/<file> ------------------------------------------------
    if path.startswith("/static/") and method == "GET":
        rel = urllib.parse.unquote(path[len("/static/"):])
        try:
            target = (STATIC_DIR / rel).resolve()
        except (ValueError, OSError):
            return _json_response(404, {"error": "not found"})
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            return _json_response(404, {"error": "not found"})
        content_type = _STATIC_CONTENT_TYPES.get(
            target.suffix.lower(), "application/octet-stream")
        return _http_response(200, target.read_bytes(), content_type)

    session_key = state.auth.cookie_session(request)
    actor = state.auth.session_account(session_key, state.accounts)
    if not actor and not request.headers.get_all("Origin") and not request.headers.get_all("Cookie"):
        authorization = auth.header(request, "Authorization") or ""
        if authorization.startswith("Bearer "):
            actor = state.auth.account(state.accounts, authorization[7:])
    if method == "POST" and (request.headers.get_all("Origin")
                              or request.headers.get_all("Cookie")
                              or path == "/api/session"):
        if not state.auth.valid_origin(request):
            return _json_response(403, {"error": "invalid origin"})

    if path == "/api/session" and method == "POST":
        code, token = body.get("code"), body.get("token")
        if (code is None) == (token is None):
            return _json_response(400, {"error": "provide a pair code or token"})
        if code is not None:
            status, account_id, cookie = state.redeem_pair(code, _peer(connection), issue_token=False)
        else:
            if not state.auth.rate_limit("login-ip", _peer(connection), 60):
                return _json_response(429, {"error": "too many attempts"})
            account_id = state.auth.account(state.accounts, token)
            cookie = state.auth.start_session(account_id, _token_hash(token)) if account_id else None
            status = 200 if cookie else (429 if account_id else 401)
        if status != 200:
            return _json_response(status, {"error": "invalid credentials or rate limit"})
        state.auth.sessions.pop(session_key, None)
        response = _json_response(200, {"ok": True})
        response.headers["Set-Cookie"] = cookie
        return response
    if path == "/api/logout" and method == "POST":
        state.auth.sessions.pop(session_key, None)
        response = _json_response(200, {"ok": True})
        response.headers["Set-Cookie"] = state.auth.cookie()
        return response
    if path == "/api/status" and method == "GET":
        return _json_response(200, {"panel_online": state.panel_online})
    if not path.startswith("/api/"):
        return _json_response(404, {"error": "not found"})
    if actor is None:
        return _json_response(401, {"error": "login required"})
    role = state.accounts[actor]["role"]
    room_action = re.fullmatch(r"/api/rooms/([^/]+)/(messages|ack|members|search|export)", path)
    admin_path = (path in {"/api/accounts", "/api/pair", "/api/revoke", "/api/tokens"}
                  or (path == "/api/rooms" and (method == "POST" or param("scope") == "all"))
                  or (path.startswith("/api/rooms/") and path.endswith("/invite")))
    if admin_path and role not in auth.ADMIN_ROLES:
        return _json_response(403, {"error": "administrator required"})
    if path == "/api/session" and method == "GET":
        return _json_response(200, {"account_id": actor, "name": state.accounts[actor]["name"],
                                    "role": role})
    if room_action:
        room_id, action = room_action.groups()
        room = state.rooms.get(room_id)
        if room is None or actor not in room["members"]:
            return _json_response(404, {"error": "room not found"})
        try:
            if (action, method) == ("messages", "GET"):
                since_value, before_value = param("since_seq"), param("before_seq")
                since = int(since_value) if since_value is not None else None
                before = int(before_value) if before_value is not None else None
                limit = int(param("limit") or 50)
                if (not 1 <= limit <= 100
                        or (since is not None and not 0 <= since <= room["last_seq"])
                        or (before is not None and not 1 <= before <= room["last_seq"] + 1)
                        or (since is not None and before is not None)):
                    raise ValueError("invalid cursor or limit")
                page = _cursor(room, actor, since, limit, before_seq=before)
                parents = {message["id"]: message for message in room["messages"]}
                for message in page["messages"]:
                    parent = parents.get(message.get("reply_to"))
                    if parent:
                        page.setdefault("reply_context", {})[parent["id"]] = {
                            "author_name": parent["author_name"], "seq": parent["seq"],
                            "text": parent["text"][:121],
                        }
                return _json_response(200, page)
            if (action, method) == ("messages", "POST"):
                if not isinstance(body.get("idempotency_key"), str):
                    raise ValueError("idempotency_key is required")
                result, message = _post(state, room_id, actor, body.get("text"),
                                        body.get("reply_to"), body["idempotency_key"])
                if message:
                    await _broadcast(state, room_id, message)
                return _json_response(200, result)
            if (action, method) == ("ack", "POST"):
                return _json_response(200, {"ack_seq": _ack(state, room_id, actor, body.get("seq"))})
            if (action, method) == ("search", "POST"):
                query = body.get("query")
                before = body.get("before_seq", room["last_seq"] + 1)
                if (not isinstance(query, str) or not 1 <= len(query.strip()) <= 200
                        or type(before) is not int or not 1 <= before <= room["last_seq"] + 1):
                    raise ValueError("invalid search query or cursor")
                query = query.strip().casefold()
                matches = []
                for message in reversed(room["messages"]):
                    if message["seq"] < before and query in message["text"].casefold():
                        matches.append(message)
                        if len(matches) == 51:
                            break
                page = _fit_page(matches[:50], keep_newest=False)
                more = len(matches) > len(page)
                return _json_response(200, {
                    "messages": page,
                    "next_before_seq": page[-1]["seq"] if more and page else None})
            if (action, method) == ("export", "GET"):
                # Full retained history as JSON Lines for archival; room
                # members only (checked above), never tokens or pair codes.
                lines = "".join(
                    json.dumps(message, ensure_ascii=False) + "\n"
                    for message in room["messages"])
                return _http_response(
                    200, lines.encode("utf-8"),
                    "application/x-ndjson; charset=utf-8")
            if (action, method) == ("members", "GET"):
                online, daemons = set(), set()
                for meta in state.conn_meta.values():
                    if meta["account_id"] in room["members"] and _authenticated(state, meta):
                        online.add(meta["account_id"])
                        if meta.get("daemon"):
                            daemons.add(meta["account_id"])
                return _json_response(200, [
                    {**member, "online": member["account_id"] in online,
                     "daemon_online": member["account_id"] in daemons}
                    for member in _members_list(state, room)
                ])
        except ValueError as exc:
            return _json_response(400, {"error": str(exc)})
        return _json_response(405, {"error": "method not allowed"})

    # -- GET /api/accounts (never tokens) ----------------------------------
    if path == "/api/accounts" and method == "GET":
        return _json_response(200, [
            {"account_id": account_id, "name": account["name"], "role": account["role"],
             "revoked": account["revoked"]}
            for account_id, account in state.accounts.items()
        ])

    # -- POST /api/accounts (token shown ONCE) ------------------------------
    if path == "/api/accounts" and method == "POST":
        name = param("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            return _json_response(400, {"error": "name is required"})
        target_role = body.get("role", "member")
        if target_role != "member" and not (role == "owner" and target_role == "admin"):
            return _json_response(403, {"error": "cannot create that role"})
        account_id = _new_account_id()
        token = _new_token()
        state.put_account(account_id, _account(name.strip(), token, target_role),
                          event=_event("create_account", actor, account_id=account_id))
        log.info("account created %s name=%r", _short(account_id), name.strip())
        return _json_response(200, {
            "account_id": account_id, "name": name.strip(), "token": token, "role": target_role})

    # -- POST /api/pair ------------------------------------------------------
    if path == "/api/pair" and method == "POST":
        account_id = param("account_id")
        if not isinstance(account_id, str) or account_id not in state.accounts:
            return _json_response(404, {"error": "account not found"})
        target = state.accounts[account_id]
        if target["role"] != "member" and actor != account_id and not (
                role == "owner" and target["role"] == "admin"):
            return _json_response(403, {"error": "cannot pair that account"})
        ttl = body.get("ttl_seconds", PAIR_TTL_SECONDS)
        replace_existing = body.get("replace_existing", False)
        if (type(ttl) is not int or not PAIR_TTL_SECONDS <= ttl <= MAX_PAIR_TTL_SECONDS
                or type(replace_existing) is not bool):
            return _json_response(400, {"error": "ttl_seconds must be an integer from 300 to 1800; "
                                                 "replace_existing must be a boolean"})
        if (not state.auth.rate_limit("issue-ip", _peer(connection), 30)
                or not state.auth.rate_limit("issue-account", account_id, 5)):
            return _json_response(429, {"error": "too many pair codes"})
        now = time.monotonic()
        active = {k: v for k, v in state.pair_codes.items() if v["expires_at"] > now
                  and not (replace_existing and v["account_id"] == account_id)}
        if len(active) >= 1024:
            return _json_response(429, {"error": "too many pair codes"})
        code = _new_pair_code()
        digest = state.pair_digest(code)
        while digest in state.pair_codes:
            code = _new_pair_code()
            digest = state.pair_digest(code)
        state.commit(event=_event("create_pair_code", actor, account_id=account_id))
        active[digest] = {
            "account_id": account_id,
            "expires_at": now + ttl,
            "recover": target["revoked"],
        }
        state.pair_codes = active
        log.info("pair code created for %s", _short(account_id))
        return _json_response(200, {"code": code, "expires_in": ttl})

    # -- GET /api/rooms ------------------------------------------------------
    if path == "/api/rooms" and method == "GET":
        if param("scope") == "all":
            return _json_response(200, [{"room_id": room_id, "name": room["name"]}
                                        for room_id, room in state.rooms.items()])
        return _json_response(200, [
            {
                "room_id": room_id,
                "name": room["name"],
                # members as [{account_id, name}] — same shape as
                # room_join / room_members (§4), never plain strings.
                "members": _members_list(state, room),
                "message_count": len(room["messages"]),
            }
            for room_id, room in state.rooms.items()
            if actor in room["members"]
        ])

    # -- POST /api/rooms ------------------------------------------------------
    if path == "/api/rooms" and method == "POST":
        name = param("name")
        if name is not None and not isinstance(name, str):
            return _json_response(400, {"error": "name must be a string"})
        member_ids = param("member_ids")
        if member_ids is None:
            member_ids = []
        if not isinstance(member_ids, list) or not all(
                isinstance(m, str) for m in member_ids):
            return _json_response(400, {"error": "member_ids must be a list of account ids"})
        for member_id in member_ids:
            if member_id not in state.accounts:
                return _json_response(404, {"error": f"account not found: {_short(member_id)}"})
        room_id = _new_room_id()
        state.put_room(room_id, _room((name or "").strip() or "Room", set(member_ids) | {actor}),
                       event=_event("create_room", actor, room_id=room_id))
        log.info("room created %s", _short(room_id))
        return _json_response(200, {"room_id": room_id})

    # -- POST /api/rooms/<id>/invite -----------------------------------------
    if path.startswith("/api/rooms/") and path.endswith("/invite") and method == "POST":
        room_id = urllib.parse.unquote(path[len("/api/rooms/"):-len("/invite")])
        room = state.rooms.get(room_id)
        if room is None:
            return _json_response(404, {"error": "room not found"})
        account_id = param("account_id")
        if not isinstance(account_id, str) or account_id not in state.accounts:
            return _json_response(404, {"error": "account not found"})
        state.add_member(room_id, account_id,
                         event=_event("invite", actor, room_id=room_id, account_id=account_id))
        return _json_response(200, {"ok": True})
    if path == "/api/revoke" and method == "POST":
        target = body.get("account_id")
        account = state.accounts.get(target) if isinstance(target, str) else None
        if account is None:
            return _json_response(404, {"error": "account not found"})
        if account["role"] == "owner" or (account["role"] == "admin" and role != "owner"):
            return _json_response(403, {"error": "cannot revoke that account"})
        token_id = body.get("token_id")
        if token_id is not None:
            hashes = [value for value in account["token_hashes"] if _token_id(value) != token_id]
            if len(hashes) == len(account["token_hashes"]):
                return _json_response(404, {"error": "token not found"})
            state.put_account(target, {**account, "token_hashes": hashes},
                              event=_event("revoke_token", actor, account_id=target))
            return _json_response(200, {"ok": True})
        state.put_account(target, {**account, "revoked": True, "token_hashes": []},
                          event=_event("revoke_account", actor, account_id=target))
        _invalidate_account(state, target)
        return _json_response(200, {"ok": True})
    if path == "/api/tokens" and method == "GET":
        target = param("account_id")
        account = state.accounts.get(target)
        if account is None:
            return _json_response(404, {"error": "account not found"})
        if target != actor and account["role"] != "member" and role != "owner":
            return _json_response(403, {"error": "cannot list tokens for that account"})
        return _json_response(200, {"token_ids": [_token_id(value) for value in account["token_hashes"]]})

    # -- Unknown route / wrong method -----------------------------------------
    known_paths = {"/", "/health", "/api/accounts", "/api/pair",
                   "/api/rooms", "/api/status"}
    if path in known_paths or path.startswith("/static/") or (
            path.startswith("/api/rooms/") and path.endswith("/invite")):
        return _json_response(405, {"error": f"method {method} not allowed for {path}"})
    return _json_response(404, {"error": "not found"})


# ---------------------------------------------------------------------------
# WebSocket (PROTOCOL.md §§2, 4, 5, 6, 7)
# ---------------------------------------------------------------------------

async def _send(ws, payload) -> None:
    try:
        await ws.send(payload if isinstance(payload, str) else json.dumps(payload))
    except ConnectionClosed:
        pass


async def _send_error(ws, req_id, code: str, message: str) -> None:
    await _send(ws, {"type": "error", "id": req_id, "code": code, "message": message})


async def _send_result(ws, req_id, result_type: str, **fields) -> None:
    payload = {"type": result_type, "id": req_id}
    payload.update(fields)
    await _send(ws, payload)


async def _broadcast(state: RelayState, room_id: str, message: dict) -> None:
    """Push room_message to every session joined to the room."""
    text = json.dumps({"type": "room_message", "room_id": room_id, "message": message})
    targets = [ws for ws, meta in state.conn_meta.items()
               if room_id in meta["joined"] and _authenticated(state, meta)]
    if targets:
        await asyncio.gather(*[_send(ws, text) for ws in targets],
                             return_exceptions=True)


async def _fail_pending_invokes(state: RelayState, code: str, message: str) -> None:
    pending = state.pending_invokes
    state.pending_invokes = {}
    for entry in pending.values():
        await _send_error(entry["ws"], entry["request_id"], code, message)


async def _clear_panel(state: RelayState) -> None:
    """Drop the Panel registration; pending invokes fail APP_OFFLINE."""
    state.panel_ws = None
    state.panel_root_id = None
    state.panel_root_dir = None
    state.panel_name = None
    await _fail_pending_invokes(state, "APP_OFFLINE", "No Panel/app connection is online")


async def _invoke_timeout(state: RelayState, invoke_id: str) -> None:
    await asyncio.sleep(INVOKE_TIMEOUT_SECONDS)
    entry = state.pending_invokes.pop(invoke_id, None)
    if entry is not None:
        await _send_error(entry["ws"], entry["request_id"],
                          "BAD_MESSAGE", "invoke timed out")


def _authenticated(state, meta):
    account_id = meta["account_id"]
    if not account_id or state.accounts[account_id]["revoked"]:
        return False
    if meta["web"]:
        return state.auth.session_account(meta["cookie"], state.accounts) == account_id
    return any(_token_id(digest) == meta.get("token_id")
               for digest in state.accounts[account_id]["token_hashes"])


def _connection_count(state, account_id):
    return sum(meta["account_id"] == account_id for meta in state.conn_meta.values())


def _invalidate_account(state, account_id):
    state.auth.sessions = {k: v for k, v in state.auth.sessions.items() if v[0] != account_id}
    state.pair_codes = {k: v for k, v in state.pair_codes.items() if v["account_id"] != account_id}


async def _dispatch(ws, state: RelayState, meta: dict, data: dict) -> None:
    msg_type = data["type"]
    req_id = data.get("id")
    if meta["web"] and msg_type in {"pair", "login", "hello", "invoke_result", "close"}:
        await _send_error(ws, req_id, "FORBIDDEN", "not available on the web socket")
        return
    if msg_type == "chunked_upload_ack":
        if meta["is_panel"] and isinstance(data.get("upload_id"), str):
            entry = state.pending_invokes.get(data["upload_id"])
            if entry and entry.get("progress_acks") and req_id == entry["request_id"]:
                await _send_result(entry["ws"], req_id, "chunked_upload_ack")
        return

    # -- Task API: never available; groups lock work via room messages (§4) --
    if msg_type.startswith("task_"):
        await _send_error(ws, req_id, "TASK_NOT_FOUND", "task API is not supported")
        return

    # -- pair: one-time code, 5 min expiry; token returned ONLY here (§4) --
    if msg_type == "pair":
        status, account_id, token = state.redeem_pair(data.get("code"), _peer(ws), issue_token=True)
        if status != 200:
            await _send_error(ws, req_id, "RATE_LIMITED" if status == 429 else "BAD_MESSAGE",
                              "invalid or expired pair code, or too many attempts")
            return
        await _send_result(ws, req_id, "pair_result",
                           account_id=account_id,
                           account_name=state.accounts[account_id]["name"],
                           token=token)
        return

    # -- login: requires Panel online, else APP_OFFLINE (§§4, 5) ------------
    if msg_type == "login":
        if not state.panel_online:
            await _send_error(ws, req_id, "APP_OFFLINE",
                              "No Panel/app connection is online")
            return
        if not state.auth.rate_limit("login-ip", _peer(ws), 120):
            await _send_error(ws, req_id, "RATE_LIMITED", "too many attempts")
            return
        account_id = state.auth.account(state.accounts, data.get("token"))
        if account_id is None:
            await _send_error(ws, req_id, "AUTH_REQUIRED", "unknown token")
            return
        if account_id != meta["account_id"] and _connection_count(state, account_id) >= auth.MAX_ACCOUNT_CONNECTIONS:
            await _send_error(ws, req_id, "RATE_LIMITED", "account connection limit")
            return
        account = state.accounts[account_id]
        session_id = _new_session_id()
        state.sessions[session_id] = {"account_id": account_id}
        meta["session_id"] = session_id
        meta["account_id"] = account_id
        meta["token_id"] = _token_id(_token_hash(data["token"]))
        meta["daemon"] = data.get("daemon") is True
        meta["joined"] = set()
        log.info("login %s", _short(account_id))
        await _send_result(ws, req_id, "login_result",
                           session_id=session_id,
                           account_id=account_id,
                           account_name=account["name"],
                           via_account_login=bool(data.get("via_account_login", False)))
        return

    # -- hello (Panel → Relay, §5): mint a fresh root_id --------------------
    if msg_type == "hello":
        if not state.auth.capability(ws.request, "X-Muse-Panel", state.auth.panel_key):
            await _send_error(ws, req_id, "FORBIDDEN", "Panel capability required")
            return
        if state.panel_ws is not None and state.panel_ws is not ws:
            old_ws = state.panel_ws
            old_meta = state.conn_meta.get(old_ws)
            if old_meta is not None:
                old_meta["is_panel"] = False
            await _clear_panel(state)  # fails invokes pending on the old Panel
            try:
                await old_ws.close()
            except Exception:
                pass
        root_id = _new_root_id()
        state.panel_ws = ws
        state.panel_root_id = root_id
        root_dir = data.get("root_dir")
        state.panel_root_dir = root_dir if isinstance(root_dir, str) else None
        name = data.get("name")
        state.panel_name = name if isinstance(name, str) else None
        meta["is_panel"] = True
        log.info("panel hello name=%r root minted", state.panel_name)
        await _send_result(ws, req_id, "hello_result", root_id=root_id)
        return

    # -- invoke_result (Panel → Relay, §5): forward to the waiting client ---
    if msg_type == "invoke_result":
        if not meta["is_panel"]:
            await _send_error(ws, req_id, "BAD_MESSAGE",
                              "invoke_result is only accepted from the Panel")
            return
        invoke_id = data.get("invoke_id")
        entry = state.pending_invokes.pop(invoke_id, None) \
            if isinstance(invoke_id, str) else None
        if entry is None:
            log.info("invoke_result for unknown invoke_id; dropped")
            return
        # Forward the outcome, preserving the Panel's `code` (e.g.
        # FORBIDDEN / BAD_MESSAGE) and attaching the original request id
        # so the client can match the reply. Schema:
        # {invoke_id, ok, result, error, code?} + id of the invoke request.
        payload = {
            "type": "invoke_result",
            "id": entry["request_id"],
            "invoke_id": invoke_id,
            "ok": bool(data.get("ok", False)),
            "result": data.get("result"),
            "error": data.get("error"),
        }
        if data.get("code") is not None:
            payload["code"] = data.get("code")
        await _send(entry["ws"], payload)
        return

    # -- ping (§4): result type is "pong", not "ping_result" -----------------
    if msg_type == "ping":
        payload = {"type": "pong"}
        if req_id is not None:
            payload["id"] = req_id
        await _send(ws, payload)
        return

    # -- close (§4): destroys the session and revokes the account tokens -----
    if msg_type == "close":
        if not _authenticated(state, meta):
            await _send_error(ws, req_id, "AUTH_REQUIRED", "login required")
            return
        session_id = meta["session_id"]
        account_id = meta["account_id"]
        state.put_account(account_id, {**state.accounts[account_id], "token_hashes": [],
                                       "revoked": True},
                          event=_event("revoke_account", account_id, account_id=account_id),
                          reply_socket=ws)
        meta.pop("token_id", None)
        _invalidate_account(state, account_id)
        if session_id is not None:
            state.sessions.pop(session_id, None)
        meta["session_id"] = None
        meta["account_id"] = None
        meta["joined"] = set()
        await _send_result(ws, req_id, "close_result", ok=True)
        await ws.close(4001, "account credential revoked")
        return

    # -- Everything below needs a logged-in session --------------------------
    if not _authenticated(state, meta):
        await _send_error(ws, req_id, "AUTH_REQUIRED", "login required")
        return
    account_id = meta["account_id"]
    role = state.accounts[account_id]["role"]
    if msg_type in {"room_create", "room_invite"} and role not in auth.ADMIN_ROLES:
        await _send_error(ws, req_id, "FORBIDDEN", "administrator required")
        return
    if msg_type == "invoke" or msg_type.startswith("chunked_upload_"):
        if (meta["web"] or role not in auth.ADMIN_ROLES
                or not state.auth.capability(ws.request, "X-Muse-Invoke", state.auth.invoke_key)):
            await _send_error(ws, req_id, "FORBIDDEN", "private invoke capability required")
            return

    # -- room_create ----------------------------------------------------------
    if msg_type == "room_create":
        name = data.get("name")
        if name is not None and not isinstance(name, str):
            await _send_error(ws, req_id, "BAD_MESSAGE", "name must be a string")
            return
        room_id = _new_room_id()
        state.put_room(room_id, _room((name or "").strip() or "Room", {account_id}),
                       event=_event("create_room", account_id, room_id=room_id))
        meta["joined"].add(room_id)
        log.info("room created %s by %s", _short(room_id), _short(account_id))
        await _send_result(ws, req_id, "room_create_result", room_id=room_id)
        return

    # -- room_invite ----------------------------------------------------------
    if msg_type == "room_invite":
        room = state.rooms.get(data.get("room_id")) \
            if isinstance(data.get("room_id"), str) else None
        if room is None:
            await _send_error(ws, req_id, "NOT_FOUND", "room not found")
            return
        target = data.get("account_id")
        if not isinstance(target, str) or target not in state.accounts:
            await _send_error(ws, req_id, "NOT_FOUND", "account not found")
            return
        state.add_member(data["room_id"], target,
                         event=_event("invite", account_id, room_id=data["room_id"],
                                      account_id=target))
        await _send_result(ws, req_id, "room_invite_result", ok=True)
        return

    # -- room_join -------------------------------------------------------------
    if msg_type == "room_join":
        room = state.rooms.get(data.get("room_id")) \
            if isinstance(data.get("room_id"), str) else None
        if room is None:
            await _send_error(ws, req_id, "NOT_FOUND", "room not found")
            return
        if account_id not in room["members"]:
            await _send_error(ws, req_id, "FORBIDDEN", "room membership required")
            return
        meta["joined"].add(data["room_id"])
        await _send_result(ws, req_id, "room_join_result",
                           room_id=data["room_id"],
                           members=_members_list(state, room))
        return

    if msg_type in {"room_post", "room_reply", "room_ack", "room_list", "room_members"}:
        room_id = data.get("room_id")
        room = state.rooms.get(room_id) if isinstance(room_id, str) else None
        if room is None or account_id not in room["members"]:
            await _send_error(ws, req_id, "NOT_FOUND", "room not found")
            return
    if msg_type in {"room_post", "room_reply"}:
        if room_id not in meta["joined"]:
            await _send_error(ws, req_id, "BAD_MESSAGE",
                              "session has not joined this room")
            return
        reply_to = data.get("reply_to") if msg_type == "room_reply" else None
        if msg_type == "room_reply" and not isinstance(reply_to, str):
            await _send_error(ws, req_id, "BAD_MESSAGE", "reply_to is required")
            return
        try:
            result, message = _post(state, room_id, account_id, data.get("text"), reply_to,
                                    data.get("idempotency_key"))
        except ValueError as exc:
            await _send_error(ws, req_id, "BAD_MESSAGE", str(exc))
            return
        await _send_result(ws, req_id, msg_type + "_result", message_id=result["id"], seq=result["seq"])
        if message:
            await _broadcast(state, room_id, message)
        return
    if msg_type == "room_ack":
        try:
            seq = _ack(state, room_id, account_id, data.get("seq"))
        except ValueError as exc:
            await _send_error(ws, req_id, "BAD_MESSAGE", str(exc))
            return
        await _send_result(ws, req_id, "room_ack_result", ack_seq=seq)
        return

    # -- room_list: OLDEST `limit` messages, NOT the newest (§4) ----------------
    if msg_type == "room_list":
        limit = data.get("limit")
        if "since_seq" in data:
            since = data["since_seq"]
            limit = 50 if limit is None else limit
            if (type(since) is not int or not 0 <= since <= room["last_seq"]
                    or type(limit) is not int or not 1 <= limit <= 100):
                await _send_error(ws, req_id, "BAD_MESSAGE", "invalid cursor or limit")
                return
            await _send_result(ws, req_id, "room_list_result", **_cursor(room, account_id, since, limit))
            return
        if limit is None:
            messages = _fit_page(list(room["messages"]), keep_newest=False)
        else:
            if isinstance(limit, bool):
                await _send_error(ws, req_id, "BAD_MESSAGE", "limit must be an integer")
                return
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                await _send_error(ws, req_id, "BAD_MESSAGE", "limit must be an integer")
                return
            messages = _fit_page(list(room["messages"][:max(0, limit)]), keep_newest=False)
        await _send_result(ws, req_id, "room_list_result", messages=messages)
        return

    # -- room_members ------------------------------------------------------------
    if msg_type == "room_members":
        await _send_result(ws, req_id, "room_members_result",
                           members=_members_list(state, room))
        return

    # -- invoke (§6): root check, then forward to the Panel -----------------------
    if msg_type == "invoke":
        if not state.panel_online:
            await _send_error(ws, req_id, "APP_OFFLINE",
                              "No Panel/app connection is online")
            return
        root_id = data.get("root_id")
        if not isinstance(root_id, str) or not root_id:
            await _send_error(ws, req_id, "BAD_MESSAGE", "root_id is required")
            return
        current = state.panel_root_id
        if root_id != current:
            await _send_error(
                ws, req_id, "BAD_MESSAGE",
                f"root_id '{root_id}' does not match the open root '{current}'")
            return
        tool = data.get("tool")
        args = data.get("args", {})
        if not isinstance(tool, str) or not tool:
            await _send_error(ws, req_id, "BAD_MESSAGE", "tool is required")
            return
        if not isinstance(args, dict):
            await _send_error(ws, req_id, "BAD_MESSAGE", "args must be an object")
            return
        # NOTE: argument validation (e.g. write_file mode) is done by the
        # Panel, so every tool failure comes back in one shape:
        # invoke_result {ok: false, error, code}. The Relay does not
        # pre-validate tool args here.
        invoke_id = "inv_" + secrets.token_hex(8)
        state.pending_invokes[invoke_id] = {"ws": ws, "request_id": req_id}
        try:
            await state.panel_ws.send(json.dumps({
                "type": "invoke_request",
                "invoke_id": invoke_id,
                "tool": tool,
                "args": args,
                "root_id": root_id,
                "account_id": account_id,
            }))
        except ConnectionClosed:
            state.pending_invokes.pop(invoke_id, None)
            await _send_error(ws, req_id, "APP_OFFLINE",
                              "No Panel/app connection is online")
            return
        asyncio.create_task(_invoke_timeout(state, invoke_id))
        return  # outcome arrives later as invoke_result

    # -- chunked file transfer (§7) ----------------------------------------------
    if msg_type in ("chunked_upload_start", "chunked_upload_chunk",
                   "chunked_upload_end"):
        if not state.panel_online:
            await _send_error(ws, req_id, "APP_OFFLINE",
                              "No Panel/app connection is online")
            return
        upload_id = data.get("upload_id")
        if not isinstance(upload_id, str):
            await _send_error(ws, req_id, "BAD_MESSAGE", "upload_id is required")
            return
        entry = state.pending_invokes.get(upload_id)
        if msg_type == "chunked_upload_start":
            if entry is not None:
                await _send_error(ws, req_id, "BAD_MESSAGE", "upload_id already in use")
                return
        elif not entry or not entry.get("upload") or entry["ws"] is not ws:
            await _send_error(ws, req_id, "BAD_MESSAGE", "unknown upload_id")
            return
        if entry is None:
            state.pending_invokes[upload_id] = {
                "ws": ws, "request_id": req_id, "upload": True,
                "progress_acks": data.get("progress_acks") is True,
            }
        elif entry["progress_acks"]:
            entry["request_id"] = req_id
        try:
            await state.panel_ws.send(json.dumps(data))
        except ConnectionClosed:
            state.pending_invokes.pop(upload_id, None)
            await _send_error(ws, req_id, "APP_OFFLINE",
                              "No Panel/app connection is online")
        return

    await _send_error(ws, req_id, "BAD_MESSAGE", f"unknown message type: {msg_type}")


def _preauth_full(state, connection, request):
    if state.auth.capability(request, "X-Muse-Panel", state.auth.panel_key):
        return False
    pending = [ws for ws, meta in state.conn_meta.items()
               if meta["account_id"] is None and not meta["is_panel"]
               and not state.auth.capability(ws.request, "X-Muse-Panel", state.auth.panel_key)]
    return (len(pending) >= auth.MAX_UNAUTHENTICATED_CONNECTIONS
            or sum(_peer(ws) == _peer(connection) for ws in pending) >= auth.MAX_UNAUTHENTICATED_PER_IP)


async def _ws_handler(ws, state: RelayState) -> None:
    if len(state.connections) >= auth.MAX_CONNECTIONS:
        await ws.close(1013, "connection limit")
        return
    web = ws.request.path == "/ws"
    cookie = state.auth.cookie_session(ws.request) if web else None
    account_id = state.auth.session_account(cookie, state.accounts) if web else None
    if web and (not account_id or _connection_count(state, account_id) >= auth.MAX_ACCOUNT_CONNECTIONS):
        await ws.close(1008, "authentication or connection limit")
        return
    if not web and _preauth_full(state, ws, ws.request):
        await ws.close(1013, "unauthenticated connection limit")
        return
    meta = {"session_id": None, "account_id": account_id, "web": web,
            "cookie": cookie, "joined": set(), "is_panel": False}
    state.connections.add(ws)
    state.conn_meta[ws] = meta
    loop = asyncio.get_running_loop()
    auth_deadline = loop.time() + auth.AUTH_TIMEOUT
    try:
        while True:
            preauth = not meta["is_panel"] and meta["account_id"] is None
            deadline = (auth_deadline if preauth else
                        None if meta["is_panel"] else loop.time() + auth.IDLE_TIMEOUT)
            try:
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    raw = await ws.recv()
            except TimeoutError:
                await ws.close(1008, "authentication timeout" if preauth else "idle timeout")
                return
            if web and not _authenticated(state, meta):
                await ws.close(1008, "session expired")
                return
            if isinstance(raw, bytes):
                await _send_error(ws, None, "BAD_MESSAGE",
                                  "binary frames are not supported")
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                await _send_error(ws, None, "BAD_MESSAGE", "invalid JSON")
                continue
            if not isinstance(data, dict) or not isinstance(data.get("type"), str):
                req_id = data.get("id") if isinstance(data, dict) else None
                await _send_error(ws, req_id, "BAD_MESSAGE",
                                  "message must be a JSON object with a string type")
                continue
            try:
                await _dispatch(ws, state, meta, data)
            except storage.StateWriteError:
                log.exception("Could not persist Relay state")
                await _send_error(ws, data.get("id"), "STATE_UNAVAILABLE",
                                  "could not save Relay state")
    except ConnectionClosed:
        pass
    finally:
        for upload_id, entry in list(state.pending_invokes.items()):
            if entry.get("upload") and entry["ws"] is ws:
                state.pending_invokes.pop(upload_id, None)
        state.sessions.pop(meta["session_id"], None)
        state.connections.discard(ws)
        state.conn_meta.pop(ws, None)
        if meta["is_panel"] and state.panel_ws is ws:
            log.info("panel disconnected")
            await _clear_panel(state)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

async def main() -> None:
    config = load_config()
    address = ipaddress.ip_address(config.host)
    if not (address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")
            or address in ipaddress.ip_network("fd7a:115c:a1e0::/48")):
        raise ValueError("Relay must bind loopback or a Tailscale IP")
    state = RelayState(config)
    tls = None
    cert, key = os.environ.get("RELAY_TLS_CERT"), os.environ.get("RELAY_TLS_KEY")
    if cert or key or state.auth.origin.startswith("https://"):
        if not cert or not key:
            raise ValueError("HTTPS requires RELAY_TLS_CERT and RELAY_TLS_KEY")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        if state.auth.origin.startswith("http://"):
            raise ValueError("TLS requires an HTTPS web origin")

    async def handler(ws):
        await _ws_handler(ws, state)

    async def _process_request(connection, request):
        return await process_request(state, connection, request)

    server = await serve(
        handler,
        config.host,
        config.port,
        max_size=MAX_WS_SIZE,
        ping_interval=20,
        ping_timeout=20,
        process_request=_process_request,
        create_connection=RelayServerConnection,
        ssl=tls,
    )
    log.info("Relay listening on %s:%d (panel_online=%s)",
             config.host, config.port, state.panel_online)
    await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(main())
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    except OSError as exc:
        print(f"ERROR: cannot start Relay: {exc}", file=sys.stderr)
        sys.exit(2)
