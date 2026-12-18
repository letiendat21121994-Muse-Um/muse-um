"""Hop-by-hop connection diagnostics (``diagnose`` command).

Walks the same path the client uses, one hop at a time, and stops at the
first broken hop with its likely cause and a concrete fix instead of the
generic ``APP_OFFLINE``:

  config -> dns -> tailnet -> proxy (tunnel / forwarder) -> tcp -> tls
  -> http (/health) -> panel -> websocket -> session -> room -> daemon

DNS and proxy selection reuse what ``websockets`` does for the real client
(Python resolver, ``MUSE_UM_PROXY`` or the environment proxy with
``NO_PROXY``), so a DNS shim or proxy variable that only Python sees is
checked on the path the client really takes (unlike ``curl``).

Security (PROTOCOL.md §15): never prints the login token, session_id or
root_id; ``--redact`` also hides the Relay / proxy hosts for pasting the
report into a room or chat.
"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import errno
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path

from websockets.proxy import get_proxy, parse_proxy
from websockets.uri import parse_uri

from .client import PROXY_ENV, RELAY_URL_ENV, RelayClient, RelayError, relay_url_to_ws
from .daemon import daemon_call, daemon_pid, evaluate_liveness, pid_alive
from .state import DAEMON_STATUS_FILE, get_state_dir, load_session, state_path
from .token_crypto import has_saved_token, load_token

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
STATUS_STALE_S = 60.0
READ_LIMIT = 65536

RECOVER = "run hooks/recover-daemon.sh (or: python -m tools.muse_client daemon restart)"


@dataclass
class Hop:
    name: str
    status: str
    detail: str
    cause: str = ""
    fix: str = ""


@dataclass
class Target:
    url: str
    ws_url: str
    host: str
    port: int
    secure: bool
    proxy: str | None = None
    proxy_source: str = ""
    addresses: list[str] = field(default_factory=list)


class Report:
    def __init__(self) -> None:
        self.hops: list[Hop] = []
        self.target: Target | None = None

    def add(self, name: str, status: str, detail: str, cause: str = "", fix: str = "") -> Hop:
        hop = Hop(name, status, detail, cause, fix)
        self.hops.append(hop)
        return hop

    @property
    def first_failure(self) -> Hop | None:
        return next((h for h in self.hops if h.status == FAIL), None)

    def skip_rest(self, names: list[str], blocked_by: str) -> None:
        for name in names:
            if not any(h.name == name for h in self.hops):
                self.add(name, SKIP, f"not checked: blocked by '{blocked_by}'")


# ---------------------------------------------------------------------
# Error classification (shared by the tcp / proxy / tls / http hops)
# ---------------------------------------------------------------------

def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _in_tailnet(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip in (TAILNET_V4 if ip.version == 4 else TAILNET_V6)


def classify_connect_error(exc: BaseException, *, via_proxy: bool, loopback: bool) -> tuple[str, str]:
    """(cause, fix) for a failed TCP connect to the Relay or the proxy."""
    code = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    if isinstance(exc, (socket.timeout, TimeoutError)) or code == errno.ETIMEDOUT:
        if via_proxy:
            return ("the proxy did not accept the connection in time",
                    "check the proxy host/port; on Muse VMs the tunnel proxy port is 3130")
        return ("no answer from the Relay address (packets dropped): this machine is not on "
                "the Relay's tailnet, Tailscale is down, or a firewall drops port 8000",
                "run 'tailscale status' and check the Relay IP is listed as a peer of the SAME "
                "tailnet; re-enroll the machine in the right tailnet if not")
    if code == errno.ECONNREFUSED or winerror == 10061 or winerror == 1225:
        if via_proxy:
            return ("nothing listens on the proxy port (tunnel proxy down or wrong port)",
                    "check MUSE_UM_PROXY / HTTP(S)_PROXY host and port (3130 on Muse VMs)")
        if loopback:
            return ("nothing listens on this local port: the local forwarder (socat / Python "
                    "CONNECT forwarder) died, e.g. after a VM restart, or the local demo Relay "
                    "is not running",
                    "restart the forwarder (or the local Relay) and check the port in "
                    "MUSE_UM_RELAY_URL")
        return ("the host answered but nothing listens on that IP:port: Relay is down or "
                "bound to a different address (RELAY_HOST)",
                "on the host: Start-ScheduledTask for the Relay (or python -m relay.main) and "
                "check RELAY_HOST matches the IP in MUSE_UM_RELAY_URL")
    if code in (errno.EPERM, errno.EACCES):
        return ("the OS / sandbox forbids direct outbound connections from this machine "
                "('Operation not permitted')",
                "go through the tunnel proxy (set MUSE_UM_PROXY=http://<proxy>:3130) or a "
                "local forwarder instead of the Tailscale IP")
    if code in (errno.EHOSTUNREACH, errno.ENETUNREACH) or winerror in (10065, 10051):
        return ("no route to the address: Tailscale is not up on this machine or the IP is wrong",
                "run 'tailscale up' / 'tailscale status'; check the IP in MUSE_UM_RELAY_URL")
    return (f"connect failed: {type(exc).__name__}: {exc}", "check the address and port")


def classify_tls_error(exc: BaseException) -> tuple[str, str]:
    text = f"{getattr(exc, 'reason', '')} {exc}".upper()
    if "WRONG_VERSION_NUMBER" in text or "HTTP_REQUEST" in text:
        return ("the server speaks plain HTTP, not TLS (https:// URL to an http port, or the "
                "proxy/forwarder answered in clear text)",
                "use http:// in MUSE_UM_RELAY_URL for the Relay port 8000 (Relay has no TLS), "
                "and check the proxy port")
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return ("the server certificate is not trusted for this host name",
                "use the host name on the certificate, or http:// over Tailscale")
    if isinstance(exc, (ssl.SSLEOFError, ConnectionResetError, EOFError)) or "EOF" in text:
        return ("TLS handshake got an empty reply: the connection was closed before any TLS "
                "data (wrong proxy port or broken forwarder upstream; looks like 'host down')",
                "check the proxy port (3130 on Muse VMs, not 3128) and the forwarder's upstream")
    return (f"TLS failed: {type(exc).__name__}: {exc}", "check the URL scheme and port")


# ---------------------------------------------------------------------
# Raw socket helpers
# ---------------------------------------------------------------------

def _recv_until(sock: socket.socket, marker: bytes | None, timeout: float) -> bytes:
    sock.settimeout(timeout)
    data = b""
    deadline = time.monotonic() + timeout
    while len(data) < READ_LIMIT:
        sock.settimeout(max(0.05, deadline - time.monotonic()))
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
        if marker is not None and marker in data:
            break
    return data


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((host, port), timeout=timeout)


# ---------------------------------------------------------------------
# Hops
# ---------------------------------------------------------------------

def check_config(report: Report, url: str | None) -> Target | None:
    if not url:
        report.add("config", FAIL, f"{RELAY_URL_ENV} is not set",
                   "the client has no Relay address (it never defaults to 127.0.0.1)",
                   f"export {RELAY_URL_ENV}=http://<relay-tailscale-ip>:8000 "
                   "(or the local forwarder URL)")
        return None
    try:
        ws_url = relay_url_to_ws(url)
        uri = parse_uri(ws_url)
    except Exception as exc:  # noqa: BLE001 - any parse error is a config error
        report.add("config", FAIL, f"invalid {RELAY_URL_ENV} ({type(exc).__name__})",
                   "the URL must be http(s):// or ws(s):// with a host",
                   f"export {RELAY_URL_ENV}=http://<relay-tailscale-ip>:8000")
        return None
    target = Target(url=url, ws_url=ws_url, host=uri.host, port=uri.port, secure=uri.secure)
    override = os.environ.get(PROXY_ENV, "").strip()
    if override:
        target.proxy, target.proxy_source = override, PROXY_ENV
    else:
        target.proxy = get_proxy(uri)
        target.proxy_source = "environment proxy variables" if target.proxy else ""
    path = f"via proxy ({target.proxy_source})" if target.proxy else "direct (no proxy)"
    report.add("config", OK, f"relay {target.host}:{target.port} "
               f"{'TLS' if target.secure else 'plain'}; {path}")
    return target


def check_dns(report: Report, target: Target, timeout: float) -> bool:
    if target.proxy:
        report.add("dns", SKIP, "the proxy resolves the Relay host")
        return True
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(socket.getaddrinfo, target.host, target.port, type=socket.SOCK_STREAM)
    pool.shutdown(wait=False)
    try:
        infos = future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        report.add("dns", FAIL, f"resolving the Relay host took more than {timeout:g}s",
                   "the resolver (DNS shim / MagicDNS) does not answer",
                   "use the Relay's Tailscale IP in MUSE_UM_RELAY_URL, or restore the DNS shim")
        return False
    except socket.gaierror as exc:
        report.add("dns", FAIL, f"cannot resolve the Relay host: {exc}",
                   "the name does not resolve for Python (DNS shim / hosts entry missing)",
                   "use the Relay's Tailscale IP in MUSE_UM_RELAY_URL, or restore the DNS shim")
        return False
    target.addresses = sorted({info[4][0] for info in infos})
    tailnet = [a for a in target.addresses if _in_tailnet(a)]
    loop = [a for a in target.addresses if _is_loopback(a)]
    if tailnet or loop:
        kind = "Tailscale address" if tailnet else "loopback (local Relay or forwarder)"
        report.add("dns", OK, f"{len(target.addresses)} address(es); {kind}")
    else:
        report.add("dns", WARN, f"{len(target.addresses)} address(es), none Tailscale/loopback",
                   "the Relay only binds loopback or a Tailscale IP",
                   "point MUSE_UM_RELAY_URL at the Relay's Tailscale IP (100.x)")
    return True


def check_tailnet(report: Report, target: Target, timeout: float) -> bool:
    if target.proxy:
        report.add("tailnet", SKIP, "the proxy / tunnel reaches the tailnet, not this machine")
        return True
    tailnet = [a for a in target.addresses if _in_tailnet(a)]
    if not tailnet:
        report.add("tailnet", SKIP, "the Relay address is not a Tailscale address")
        return True
    exe = shutil.which("tailscale")
    if exe is None:
        report.add("tailnet", SKIP, "tailscale CLI not found on this machine")
        return True
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True,
                             timeout=timeout)
        status = json.loads(out.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        report.add("tailnet", WARN, f"cannot read 'tailscale status --json': {type(exc).__name__}")
        return True
    backend = status.get("BackendState")
    tailnet_name = (status.get("CurrentTailnet") or {}).get("Name") or "?"
    if backend != "Running":
        report.add("tailnet", FAIL, f"Tailscale backend state is {backend!r}",
                   "Tailscale is not connected on this machine",
                   "run 'tailscale up' and log in to the Relay owner's tailnet")
        return False
    known = set((status.get("Self") or {}).get("TailscaleIPs") or [])
    for peer in (status.get("Peer") or {}).values():
        known.update(peer.get("TailscaleIPs") or [])
    if not any(a in known for a in tailnet):
        report.add("tailnet", FAIL, f"connected to tailnet '{tailnet_name}', "
                   "but the Relay IP is not a peer there",
                   "this machine is enrolled in a different tailnet (status shows Connected, "
                   "yet no port on the Relay is reachable)",
                   "re-enroll with 'tailscale up --force-reauth' into the Relay owner's tailnet")
        return False
    report.add("tailnet", OK, f"Relay IP is a peer in tailnet '{tailnet_name}'")
    return True


def open_path(report: Report, target: Target, timeout: float) -> socket.socket | None:
    """Open a TCP stream to the Relay, directly or via an HTTP CONNECT proxy."""
    if target.proxy:
        try:
            proxy = parse_proxy(target.proxy)
        except Exception as exc:  # noqa: BLE001
            report.add("proxy", FAIL, f"invalid proxy URL from {target.proxy_source} "
                       f"({type(exc).__name__})",
                       "the proxy setting cannot be parsed",
                       f"fix or unset {PROXY_ENV} / HTTP(S)_PROXY / ALL_PROXY")
            return None
        if proxy.scheme.startswith("socks"):
            report.add("proxy", SKIP, "SOCKS proxy: checked by the websocket hop")
            report.add("tcp", SKIP, "SOCKS proxy")
            return None
        try:
            sock = _connect(proxy.host, proxy.port, timeout)
        except OSError as exc:
            cause, fix = classify_connect_error(exc, via_proxy=True, loopback=False)
            report.add("proxy", FAIL, f"cannot connect to proxy {proxy.host}:{proxy.port}: "
                       f"{type(exc).__name__}", cause, fix)
            return None
        try:
            if proxy.scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=proxy.host)
            host = f"[{target.host}]" if ":" in target.host else target.host
            headers = f"CONNECT {host}:{target.port} HTTP/1.1\r\nHost: {host}:{target.port}\r\n"
            if proxy.username is not None:
                credentials = f"{proxy.username}:{proxy.password or ''}".encode()
                headers += f"Proxy-Authorization: Basic {base64.b64encode(credentials).decode()}\r\n"
            request = (headers + "\r\n").encode()
            sock.sendall(request)
            head = _recv_until(sock, b"\r\n\r\n", timeout)
        except (OSError, ssl.SSLError) as exc:
            sock.close()
            if isinstance(exc, (socket.timeout, TimeoutError)):
                report.add("proxy", FAIL, f"proxy {proxy.host}:{proxy.port} did not answer CONNECT",
                           "the port accepts TCP but is not an HTTP proxy",
                           "use the tunnel proxy port (3130 on Muse VMs)")
            else:
                cause, fix = classify_tls_error(exc) if isinstance(exc, ssl.SSLError) else \
                    (f"proxy dropped the connection: {type(exc).__name__}", "check the proxy port")
                report.add("proxy", FAIL, f"CONNECT via {proxy.host}:{proxy.port} failed", cause, fix)
            return None
        if not head:
            sock.close()
            report.add("proxy", FAIL, f"proxy {proxy.host}:{proxy.port} closed the connection "
                       "without any reply to CONNECT",
                       "wrong proxy port: something listens there but silently drops tunnels "
                       "(seen with proxyport=3128 -> empty TLS, repeated APP_OFFLINE)",
                       "use the tunnel proxy port 3130 (MUSE_UM_PROXY or the forwarder's proxyport)")
            return None
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = status_line.split()
        if not status_line.startswith("HTTP/") or len(parts) < 2:
            sock.close()
            report.add("proxy", FAIL, f"proxy {proxy.host}:{proxy.port} answered non-HTTP data",
                       "this port is not an HTTP CONNECT proxy",
                       "use the tunnel proxy port 3130")
            return None
        if parts[1] != "200":
            sock.close()
            report.add("proxy", FAIL, f"proxy refused the tunnel: {status_line}",
                       "the proxy rejects CONNECT to the Relay (allowlist / auth / upstream down)",
                       "check the proxy allowlist for the Relay host:port, or its upstream")
            return None
        report.add("proxy", OK, f"CONNECT tunnel via {proxy.host}:{proxy.port} ({status_line})")
        report.add("tcp", OK, "TCP stream through the proxy tunnel")
        return sock
    loopback = all(_is_loopback(a) for a in target.addresses) or _is_loopback(target.host)
    report.add("proxy", SKIP, "direct connection (no proxy configured)")
    started = time.monotonic()
    try:
        sock = _connect(target.host, target.port, timeout)
    except OSError as exc:
        cause, fix = classify_connect_error(exc, via_proxy=False, loopback=loopback)
        report.add("tcp", FAIL, f"cannot connect to {target.host}:{target.port}: "
                   f"{type(exc).__name__}: {exc.strerror or exc}", cause, fix)
        return None
    report.add("tcp", OK, f"connected to {target.host}:{target.port} in "
               f"{(time.monotonic() - started) * 1000:.0f} ms")
    return sock


def check_tls(report: Report, target: Target, sock: socket.socket, timeout: float):
    if not target.secure:
        report.add("tls", SKIP, "http:// URL: no TLS on this hop")
        return sock
    try:
        sock.settimeout(timeout)
        wrapped = ssl.create_default_context().wrap_socket(sock, server_hostname=target.host)
    except (OSError, ssl.SSLError) as exc:
        sock.close()
        cause, fix = classify_tls_error(exc)
        if isinstance(exc, (socket.timeout, TimeoutError)) and _speaks_plain_http(target, timeout):
            cause, fix = classify_tls_error(ssl.SSLError("WRONG_VERSION_NUMBER"))
        report.add("tls", FAIL, f"TLS handshake failed: {type(exc).__name__}", cause, fix)
        return None
    report.add("tls", OK, f"TLS {wrapped.version()} handshake ok")
    return wrapped


def _speaks_plain_http(target: Target, timeout: float) -> bool:
    """A plain-HTTP Relay waits silently on a TLS ClientHello; probe it in clear text."""
    probe = open_path(Report(), target, timeout)
    if probe is None:
        return False
    try:
        with probe:
            probe.sendall(f"GET /health HTTP/1.0\r\nHost: {target.host}\r\n\r\n".encode())
            return _recv_until(probe, b"\r\n", timeout).startswith(b"HTTP/")
    except (OSError, ssl.SSLError):
        return False


def check_http(report: Report, target: Target, sock, timeout: float) -> dict | None:
    request = (f"GET /health HTTP/1.1\r\nHost: {target.host}:{target.port}\r\n"
               "Accept: application/json\r\nConnection: close\r\n\r\n").encode()
    try:
        sock.sendall(request)
        data = _recv_until(sock, None, timeout)
    except (socket.timeout, TimeoutError):
        report.add("http", FAIL, "no HTTP reply to GET /health (timeout; curl error 28)",
                   "the stream opens but nothing answers: a forwarder with a dead upstream, "
                   "or a hung Relay",
                   "check the forwarder's upstream/proxy port; restart the Relay on the host")
        return None
    except (OSError, ssl.SSLError) as exc:
        report.add("http", FAIL, f"connection reset during GET /health: {type(exc).__name__}",
                   "the far end dropped the connection (curl error 35/56)",
                   "check the URL scheme (http:// for the Relay) and the proxy/forwarder")
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass
    if not data:
        report.add("http", FAIL, "empty reply to GET /health (curl error 52)",
                   "the connection closed without a byte: wrong port, or a forwarder whose "
                   "upstream (proxy port) is wrong",
                   "check the port in MUSE_UM_RELAY_URL and the forwarder's proxyport (3130)")
        return None
    if data[:1] == b"\x15" or data[:2] == b"\x16\x03":
        report.add("http", FAIL, "server answered with TLS to a plain HTTP request",
                   "the port speaks TLS", "use https:// in MUSE_UM_RELAY_URL")
        return None
    head, _, body = data.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    parts = status_line.split()
    if not status_line.startswith("HTTP/") or len(parts) < 2:
        report.add("http", FAIL, "non-HTTP reply on the Relay port",
                   "something other than the muse-um Relay listens there",
                   "check the port (Relay listens on 8000)")
        return None
    try:
        health = json.loads(body.decode("utf-8"))
    except ValueError:
        health = None
    if parts[1] != "200" or not isinstance(health, dict) or health.get("status") != "ok":
        report.add("http", FAIL, f"GET /health returned {status_line!r}",
                   "this is not a muse-um Relay /health endpoint (wrong service or path)",
                   "check MUSE_UM_RELAY_URL host and port")
        return None
    report.add("http", OK, f"Relay /health ok (accounts={health.get('accounts')}, "
               f"rooms={health.get('rooms')})")
    return health


def check_panel(report: Report, health: dict) -> bool:
    if health.get("panel_online") is True:
        report.add("panel", OK, "Panel is connected to the Relay")
        return True
    report.add("panel", FAIL, "Relay is up but panel_online is false",
               "the Panel is not connected: it is stopped, or its MUSE_UM_RELAY_URL points at "
               "127.0.0.1 while the Relay binds the Tailscale IP (WinError 1225), or "
               "RELAY_PANEL_KEY differs from the Relay's",
               "on the host: start the Panel task, set the Panel's MUSE_UM_RELAY_URL to "
               "http://<RELAY_HOST>:8000, check the Panel log for the connect error")
    return False


def _ws_cause(exc: BaseException) -> BaseException:
    while isinstance(exc, RelayError) and exc.__cause__ is not None:
        exc = exc.__cause__
    return exc


async def _session_hops(report: Report, target: Target, state_dir: Path, timeout: float,
                        do_login: bool, panel_ok: bool) -> None:
    client = RelayClient(target.url, state_dir)
    try:
        try:
            async with asyncio.timeout(timeout):
                await client.connect()
            await client.request("ping", timeout=timeout)
        except (RelayError, TimeoutError, OSError) as exc:
            inner = _ws_cause(exc)
            text = f"{type(inner).__name__}: {inner}"
            for value in (target.ws_url, target.url):
                text = text.replace(value, "[relay]")
            if "InvalidStatus" in type(inner).__name__ or "403" in text:
                cause = "the Relay refused the WebSocket upgrade (Origin header or missing key)"
                fix = "native clients must not send a browser Origin; check RELAY_INVOKE_KEY"
            elif "Proxy" in type(inner).__name__:
                cause = "the proxy refused or broke the WebSocket tunnel"
                fix = f"set {PROXY_ENV} to the working tunnel proxy, or unset the proxy variables"
            else:
                cause = ("HTTP works but the WebSocket does not: the proxy/forwarder drops the "
                         "Upgrade, or Python websockets picks a different proxy than curl")
                fix = (f"run the client with the proxy variables unset and a local forwarder, "
                       f"or set {PROXY_ENV} explicitly")
            report.add("websocket", FAIL, f"WebSocket connect/ping failed: {text}", cause, fix)
            return
        report.add("websocket", OK, "WebSocket connected, ping -> pong")
        if not do_login:
            report.add("session", SKIP, "--no-login")
            report.add("room", SKIP, "--no-login")
            return
        if not has_saved_token(state_dir):
            report.add("session", FAIL, "no saved account token in the state dir",
                       "this machine was never paired (or uses another MUSE_UM_STATE_DIR)",
                       "ask an owner/admin for a pair code and run 'pair --code <code>' "
                       "within its 5 minutes")
            return
        token = load_token(state_dir)
        if token is None:
            report.add("session", FAIL, "saved token cannot be decrypted",
                       "token-key does not match account.token (copied or regenerated)",
                       "pair again with a fresh code from an owner/admin")
            return
        if not panel_ok:
            report.add("session", SKIP, "login needs the Panel online (see 'panel')")
            return
        try:
            async with asyncio.timeout(timeout):
                result = await client.login(token, via_account_login=True)
        except TimeoutError:
            report.add("session", FAIL, f"no login reply within {timeout:g}s",
                       "the Relay accepted the WebSocket but does not answer login (overloaded "
                       "or hung)", "check the Relay log on the host; restart the Relay task")
            return
        except RelayError as exc:
            if exc.code == "AUTH_REQUIRED":
                report.add("session", FAIL, "Relay rejected the saved token (AUTH_REQUIRED)",
                           "the token was revoked/rotated out or the Relay lost its state file",
                           "ask an owner/admin for a new pair code and run 'pair --code <code>'")
            else:
                report.add("session", FAIL, f"login failed: {exc.code}",
                           "the Relay refused the login", "see the Relay log on the host")
            return
        finally:
            token = None
        report.add("session", OK, f"login ok as '{result.get('account_name')}' (saved token)")
        saved = load_session(state_dir) or {}
        status = _read_json(state_path(DAEMON_STATUS_FILE, state_dir))
        room_id = saved.get("room_id") or saved.get("last_room_id") or status.get("room_id")
        if not room_id:
            report.add("room", WARN, "no saved room for this client",
                       "the client never joined a room", "run 'room join --room-id <id>'")
            return
        try:
            async with asyncio.timeout(timeout):
                joined = await client.room_join(room_id)
        except TimeoutError:
            report.add("room", FAIL, f"no room_join reply within {timeout:g}s",
                       "the Relay does not answer room_join (overloaded or hung)",
                       "check the Relay log on the host; restart the Relay task")
            return
        except RelayError as exc:
            if exc.code == "NOT_FOUND":
                cause = "the saved room no longer exists on this Relay (state lost or other state file)"
                fix = "check RELAY_STATE_FILE on the host; join the current room with 'room join'"
            elif exc.code == "FORBIDDEN":
                cause = "this account is not a member of the saved room"
                fix = "ask an owner/admin to invite the account, then 'room join'"
            else:
                cause, fix = f"room_join failed: {exc.code}", "see the Relay log"
            report.add("room", FAIL, f"cannot join the saved room: {exc.code}", cause, fix)
            return
        members = joined.get("members") or []
        report.add("room", OK, f"saved room joinable ({len(members)} member(s))")
    finally:
        await client.close()


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def check_daemon(report: Report, target: Target | None, state_dir: Path, timeout: float) -> None:
    live = daemon_call({"command": "status"}, state_dir, timeout=timeout)
    pid = daemon_pid(state_dir)
    saved = load_session(state_dir) or {}
    if target is not None and saved.get("relay_url") and saved["relay_url"] != target.url:
        report.add("daemon-config", WARN, "session.json was written for a different Relay URL",
                   "the daemon may have been started with another MUSE_UM_RELAY_URL",
                   "restart the daemon from a shell with the right MUSE_UM_RELAY_URL")
    if live is None or not live.get("ok"):
        status = _read_json(state_path(DAEMON_STATUS_FILE, state_dir))
        age = evaluate_liveness(status)["heartbeat_age_s"]
        if pid_alive(pid):
            report.add("daemon", FAIL, "daemon process is alive but its socket does not answer",
                       "the daemon is hung", RECOVER)
        else:
            stale = f"; last status written {age:.0f}s ago" if age is not None else ""
            report.add("daemon", FAIL, f"daemon is not running{stale}",
                       "the daemon stopped (VM restart, crash) and nothing restarted it",
                       RECOVER)
        return
    liveness = evaluate_liveness(live)
    if not liveness["alive"]:
        report.add("daemon", FAIL, "daemon socket responds but liveness failed",
                   liveness["liveness_reason"], RECOVER)
        return
    if not live.get("connected"):
        last = live.get("last_error") or "none"
        report.add("daemon", FAIL, f"daemon running but not connected (attempts="
                   f"{live.get('login_attempts')}, last_error={last})",
                   "the daemon is retrying; the first failing hop above is the reason",
                   "fix that hop; the daemon reconnects by itself (or " + RECOVER + ")")
        return
    if not live.get("room_joined"):
        report.add("daemon", WARN, "daemon connected but room_joined is false",
                   "no saved room, or the saved room was rejected",
                   "run 'room join --room-id <id>'")
        return
    report.add("daemon", OK, f"daemon connected, room joined, "
               f"{live.get('pending_room_messages', 0)} queued message(s)")


NETWORK_HOPS = ["dns", "tailnet", "proxy", "tcp", "tls", "http", "panel",
                "websocket", "session", "room"]


def run(state_dir: Path | None = None, timeout: float = 5.0, do_login: bool = True,
        check_daemon_hop: bool = True) -> Report:
    state_dir = state_dir or get_state_dir()
    report = Report()
    target = check_config(report, os.environ.get(RELAY_URL_ENV, "").strip() or None)

    def network() -> None:
        if target is None:
            return report.skip_rest(NETWORK_HOPS, "config")
        if not check_dns(report, target, timeout):
            return report.skip_rest(NETWORK_HOPS, "dns")
        if not check_tailnet(report, target, timeout):
            return report.skip_rest(NETWORK_HOPS, "tailnet")
        sock = open_path(report, target, timeout)
        health = None
        if sock is not None:
            sock = check_tls(report, target, sock, timeout)
            if sock is None:
                return report.skip_rest(NETWORK_HOPS, "tls")
            health = check_http(report, target, sock, timeout)
            if health is None:
                return report.skip_rest(NETWORK_HOPS, "http")
        elif report.first_failure is not None:
            return report.skip_rest(NETWORK_HOPS, report.first_failure.name)
        panel_ok = check_panel(report, health) if health is not None else True
        if health is None:
            report.add("tls", SKIP, "SOCKS proxy")
            report.add("http", SKIP, "SOCKS proxy")
            report.add("panel", SKIP, "SOCKS proxy: checked through login")
        asyncio.run(_session_hops(report, target, state_dir, timeout, do_login, panel_ok))
        report.skip_rest(NETWORK_HOPS, report.first_failure.name if report.first_failure else "")

    network()
    if check_daemon_hop:
        check_daemon(report, target, state_dir, min(timeout, 5.0))
    report.target = target
    return report


# ---------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------

def redact(report: Report) -> None:
    target = report.target
    if target is None:
        return
    values = {target.url: "[relay-url]", target.ws_url: "[relay-url]", target.host: "[relay-host]"}
    if target.proxy:
        values[target.proxy] = "[proxy]"
        try:
            values[parse_proxy(target.proxy).host] = "[proxy-host]"
        except Exception:  # noqa: BLE001
            pass
    for hop in report.hops:
        for attr in ("detail", "cause", "fix"):
            text = getattr(hop, attr)
            for value, mask in sorted(values.items(), key=lambda kv: -len(kv[0])):
                if value:
                    text = text.replace(value, mask)
            setattr(hop, attr, text)


def as_dict(report: Report) -> dict:
    failure = report.first_failure
    return {"ok": failure is None,
            "first_failure": failure.name if failure else None,
            "hops": [asdict(h) for h in report.hops]}


def render(report: Report) -> str:
    labels = {OK: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]", SKIP: "[SKIP]"}
    lines = []
    for hop in report.hops:
        lines.append(f"{labels[hop.status]} {hop.name:<13} {hop.detail}")
        if hop.cause:
            lines.append(f"       cause: {hop.cause}")
        if hop.fix:
            lines.append(f"       fix:   {hop.fix}")
    failure = report.first_failure
    if failure is None:
        lines.append("result: all hops ok")
    else:
        lines.append(f"result: first failing hop is '{failure.name}' — fix it first; "
                     "later hops depend on it")
    return "\n".join(lines)
