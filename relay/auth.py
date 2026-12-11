"""Relay credentials, web sessions and request limits."""

import hashlib
import hmac
import os
import secrets
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

COOKIE = "muse_session"
SESSION_TTL = 12 * 3600
ADMIN_ROLES = {"owner", "admin"}
MAX_CONNECTIONS = 128
MAX_ACCOUNT_CONNECTIONS = 8
MAX_UNAUTHENTICATED_CONNECTIONS = 16
MAX_UNAUTHENTICATED_PER_IP = 4
AUTH_TIMEOUT = 10
IDLE_TIMEOUT = 300


def digest(token):
    return hashlib.sha256(token.encode("utf-8", errors="surrogatepass")).hexdigest()


def header(request, name):
    values = request.headers.get_all(name)
    return values[0] if len(values) == 1 else None


class Auth:
    def __init__(self):
        self.sessions = {}
        self.limits = {}
        self.origin = os.environ.get("RELAY_WEB_ORIGIN", "").rstrip("/")
        self.insecure = os.environ.get("RELAY_WEB_ALLOW_HTTP") == "1"
        self.panel_key = os.environ.get("RELAY_PANEL_KEY")
        self.invoke_key = os.environ.get("RELAY_INVOKE_KEY")
        if self.origin:
            parsed = urlsplit(self.origin)
            if (parsed.scheme not in ({"https", "http"} if self.insecure else {"https"})
                    or not parsed.hostname or parsed.username or parsed.path
                    or parsed.query or parsed.fragment):
                raise ValueError("RELAY_WEB_ORIGIN must be the exact HTTPS origin (HTTP requires explicit opt-in)")
        for key in (self.panel_key, self.invoke_key):
            if key and len(key) < 32:
                raise ValueError("Relay capability keys must be at least 32 characters")
        if self.panel_key and self.panel_key == self.invoke_key:
            raise ValueError("Panel and invoke capability keys must differ")

    def valid_origin(self, request):
        return bool(self.origin and header(request, "Origin") == self.origin)

    def capability(self, request, name, key):
        value = header(request, name)
        return bool(key and value and hmac.compare_digest(digest(value), digest(key)))

    def account(self, accounts, token):
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return None
        hashed = digest(token)
        match = None
        for account_id, account in accounts.items():
            for stored in account["token_hashes"]:
                if hmac.compare_digest(stored, hashed) and not account["revoked"]:
                    match = account_id
        return match

    def _prune_sessions(self):
        now = time.monotonic()
        self.sessions = {k: record for k, record in self.sessions.items() if record[1] > now}

    def cookie_session(self, request):
        raw = header(request, "Cookie")
        if not raw:
            return None
        try:
            cookie = SimpleCookie(raw).get(COOKIE)
        except CookieError:
            return None
        return digest(cookie.value) if cookie else None

    def session_account(self, key, accounts):
        record = self.sessions.get(key)
        if not record or record[1] <= time.monotonic():
            self.sessions.pop(key, None)
            return None
        account_id = record[0]
        account = accounts[account_id]
        if account["revoked"] or (record[2] and record[2] not in account["token_hashes"]):
            return None
        return account_id

    def start_session(self, account_id, token_hash=None):
        self._prune_sessions()
        if len(self.sessions) >= 1024 or sum(record[0] == account_id for record in self.sessions.values()) >= 16:
            return None
        token = secrets.token_urlsafe(32)
        self.sessions[digest(token)] = (account_id, time.monotonic() + SESSION_TTL, token_hash)
        return self.cookie(token, SESSION_TTL)

    def cookie(self, token="", ttl=0):
        secure = "" if self.origin.startswith("http://") else "; Secure"
        return f"{COOKIE}={token}; Path=/; Max-Age={ttl}; HttpOnly; SameSite=Strict{secure}"

    def rate_limit(self, scope, key, limit, period=300):
        now = time.monotonic()
        index = (scope, key)
        expiry, count = self.limits.get(index, (0, 0))
        if expiry <= now:
            if len(self.limits) >= 4096:
                self.limits = {k: v for k, v in self.limits.items() if v[0] > now}
                if len(self.limits) >= 4096:
                    return False
            expiry, count = now + period, 0
        if count >= limit:
            return False
        self.limits[index] = expiry, count + 1
        return True
