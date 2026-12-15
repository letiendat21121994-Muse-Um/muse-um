#!/usr/bin/env python3
"""Incident-simulation tests for ``python -m tools.muse_client diagnose``.

    .venv/bin/python tests/test_diagnose.py

Each case reproduces a connection incident seen in operation with local
fake servers or the real Relay/Panel on free loopback ports, then asserts
that ``diagnose`` names the right failing hop with a concrete cause/fix:

  * MUSE_UM_RELAY_URL unset; Relay down (connection refused)
  * wrong proxy port that silently drops CONNECT (proxyport=3128 incident),
    dead proxy, proxy that never answers, proxy refusing the tunnel (403)
  * forwarder with a broken upstream: empty reply (curl 52), hung (curl 28),
    empty TLS on an https:// URL, https:// to the plain-HTTP Relay
  * EPERM / timeout classification (sandboxed VM, wrong tailnet)
  * tailnet: Tailscale stopped, Relay IP missing from the current tailnet
  * real Relay without Panel (panel_online false), revoked token
    (AUTH_REQUIRED), saved room gone (NOT_FOUND), daemon stopped / hung /
    connected, the full path via a working CONNECT forwarder
  * no token / session_id / root_id in the output; --redact hides hosts;
    CLI APP_OFFLINE errors point at ``diagnose``.
"""
from __future__ import annotations

import errno
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable

from tools.muse_client import diagnose  # noqa: E402
from tools.muse_client.token_crypto import save_token  # noqa: E402

PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy",
              "socks_proxy", "no_proxy")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    """Loopback TCP server whose per-connection behaviour is a callable."""

    def __init__(self, handler):
        self.handler = handler
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.conns: list[socket.socket] = []
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._run, args=(conn,), daemon=True).start()

    def _run(self, conn):
        try:
            self.handler(conn)
        except OSError:
            pass

    def close(self):
        self.sock.close()
        for conn in self.conns:
            try:
                conn.close()
            except OSError:
                pass


def read_head(conn: socket.socket) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def close_now(conn):
    read_head(conn)
    conn.close()


def hang(conn):
    read_head(conn)
    time.sleep(10)


def forbid(conn):
    read_head(conn)
    conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
    conn.close()


def connect_forwarder(conn):
    """Minimal HTTP CONNECT proxy (like the Python forwarder on Muse VMs)."""
    head = read_head(conn).decode("latin-1")
    host, port = head.split()[1].rsplit(":", 1)
    upstream = socket.create_connection((host, int(port)), timeout=5)
    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

    def pipe(a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    threading.Thread(target=pipe, args=(upstream, conn), daemon=True).start()
    pipe(conn, upstream)


class DiagnoseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="muse-diag-"))
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.saved_env = dict(os.environ)
        for key in list(os.environ):
            if key.lower() in PROXY_VARS or key in ("MUSE_UM_PROXY", "MUSE_UM_RELAY_URL"):
                del os.environ[key]
        os.environ["MUSE_UM_STATE_DIR"] = str(self.state)
        self.servers: list[FakeServer] = []

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)
        for server in self.servers:
            server.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def server(self, handler) -> FakeServer:
        server = FakeServer(handler)
        self.servers.append(server)
        return server

    def run_diag(self, url=None, **kwargs):
        if url is not None:
            os.environ["MUSE_UM_RELAY_URL"] = url
        kwargs.setdefault("timeout", 1.5)
        kwargs.setdefault("check_daemon_hop", False)
        return diagnose.run(self.state, **kwargs)

    def hop(self, report, name):
        return next(h for h in report.hops if h.name == name)

    def assert_first_failure(self, report, name, *needles):
        failure = report.first_failure
        self.assertIsNotNone(failure, diagnose.render(report))
        self.assertEqual(failure.name, name, diagnose.render(report))
        text = f"{failure.detail} {failure.cause} {failure.fix}"
        for needle in needles:
            self.assertIn(needle, text, diagnose.render(report))
        self.assertTrue(failure.fix, "every failing hop must carry a fix")


class OfflineIncidents(DiagnoseCase):
    def test_relay_url_missing(self):
        report = self.run_diag()
        self.assert_first_failure(report, "config", "MUSE_UM_RELAY_URL is not set")
        self.assertEqual(self.hop(report, "tcp").status, diagnose.SKIP)

    def test_relay_down_connection_refused(self):
        report = self.run_diag(f"http://127.0.0.1:{free_port()}")
        self.assert_first_failure(report, "tcp", "ConnectionRefused", "forwarder")

    def test_wrong_proxy_port_silently_drops_connect(self):
        proxy = self.server(close_now)
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "proxy", "without any reply", "3130")

    def test_proxy_env_var_is_used_like_websockets(self):
        proxy = self.server(close_now)
        os.environ["HTTP_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        report = self.run_diag("http://100.101.102.103:8000")
        self.assertIn("environment proxy", self.hop(report, "config").detail)
        self.assert_first_failure(report, "proxy", "without any reply")

    def test_no_proxy_bypass_goes_direct(self):
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        os.environ["NO_PROXY"] = "127.0.0.1"
        report = self.run_diag(f"http://127.0.0.1:{free_port()}")
        self.assertIn("direct", self.hop(report, "config").detail)
        self.assert_first_failure(report, "tcp")

    def test_proxy_dead(self):
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{free_port()}"
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "proxy", "nothing listens on the proxy port")

    def test_proxy_never_answers_connect(self):
        proxy = self.server(hang)
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "proxy", "did not answer CONNECT")

    def test_proxy_refuses_tunnel(self):
        proxy = self.server(forbid)
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "proxy", "403", "allowlist")

    def test_proxy_credentials_sent_and_not_printed(self):
        seen = []

        def auth_proxy(conn):
            seen.append(read_head(conn))
            conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            conn.close()
        proxy = self.server(auth_proxy)
        os.environ["MUSE_UM_PROXY"] = f"http://user:s3cret-pw@127.0.0.1:{proxy.port}"
        report = self.run_diag("http://[fd7a:115c:a1e0::1]:8000")
        self.assertIn(b"CONNECT [fd7a:115c:a1e0::1]:8000 ", seen[0])
        self.assertIn(b"Proxy-Authorization: Basic ", seen[0])
        self.assert_first_failure(report, "proxy", "407")
        self.assertNotIn("s3cret-pw", diagnose.render(report))

    def test_invalid_urls_do_not_leak(self):
        os.environ["MUSE_UM_PROXY"] = "http://user:s3cret-pw@127.0.0.1:notaport"
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "proxy", "invalid proxy URL")
        self.assertNotIn("s3cret-pw", diagnose.render(report))
        report = self.run_diag("ftp://100.101.102.103:8000")
        self.assert_first_failure(report, "config", "invalid MUSE_UM_RELAY_URL")
        self.assertNotIn("100.101.102.103", diagnose.render(report))

    def test_forwarder_upstream_broken_empty_reply(self):
        forwarder = self.server(close_now)
        report = self.run_diag(f"http://127.0.0.1:{forwarder.port}")
        self.assertEqual(self.hop(report, "tcp").status, diagnose.OK)
        self.assert_first_failure(report, "http", "empty reply", "curl error 52")

    def test_forwarder_hung_timeout(self):
        forwarder = self.server(hang)
        report = self.run_diag(f"http://127.0.0.1:{forwarder.port}", timeout=1.0)
        self.assert_first_failure(report, "http", "timeout", "curl error 28")

    def test_empty_tls_reply(self):
        forwarder = self.server(lambda c: c.close())
        report = self.run_diag(f"https://127.0.0.1:{forwarder.port}")
        self.assert_first_failure(report, "tls", "empty reply", "3130")

    def test_not_a_relay(self):
        def other(conn):
            read_head(conn)
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            conn.close()
        server = self.server(other)
        report = self.run_diag(f"http://127.0.0.1:{server.port}")
        self.assert_first_failure(report, "http", "not a muse-um Relay")

    def test_classify_eperm_and_timeout(self):
        cause, fix = diagnose.classify_connect_error(
            PermissionError(errno.EPERM, "Operation not permitted"),
            via_proxy=False, loopback=False)
        self.assertIn("Operation not permitted", cause)
        self.assertIn("MUSE_UM_PROXY", fix)
        cause, fix = diagnose.classify_connect_error(
            TimeoutError("timed out"), via_proxy=False, loopback=False)
        self.assertIn("tailnet", cause)
        self.assertIn("tailscale status", fix)
        cause, fix = diagnose.classify_connect_error(
            ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
            via_proxy=False, loopback=False)
        self.assertIn("RELAY_HOST", fix)

    def fake_tailscale(self, status: dict):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / "tailscale"
        script.write_text("#!/bin/sh\ncat <<'JSON'\n" + json.dumps(status) + "\nJSON\n")
        script.chmod(0o755)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def test_tailscale_stopped(self):
        self.fake_tailscale({"BackendState": "Stopped"})
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "tailnet", "Stopped", "tailscale up")

    def test_wrong_tailnet(self):
        self.fake_tailscale({"BackendState": "Running",
                             "CurrentTailnet": {"Name": "other-tailnet"},
                             "Self": {"TailscaleIPs": ["100.64.0.5"]},
                             "Peer": {"x": {"TailscaleIPs": ["100.64.0.9"]}}})
        report = self.run_diag("http://100.101.102.103:8000")
        self.assert_first_failure(report, "tailnet", "other-tailnet", "different tailnet")

    def test_right_tailnet(self):
        self.fake_tailscale({"BackendState": "Running",
                             "CurrentTailnet": {"Name": "muse"},
                             "Peer": {"relay": {"TailscaleIPs": ["100.101.102.103"]}}})
        report = diagnose.Report()
        target = diagnose.Target(url="http://100.101.102.103:8000", ws_url="",
                                 host="100.101.102.103", port=8000, secure=False,
                                 addresses=["100.101.102.103"])
        self.assertTrue(diagnose.check_tailnet(report, target, 2.0))
        self.assertEqual(report.hops[0].status, diagnose.OK)

    def test_daemon_stopped_with_stale_status(self):
        (self.state / "daemon-status.json").write_text(
            json.dumps({"connected": True, "updated_at": time.time() - 3600}))
        report = self.run_diag(f"http://127.0.0.1:{free_port()}", check_daemon_hop=True)
        daemon = self.hop(report, "daemon")
        self.assertEqual(daemon.status, diagnose.FAIL)
        self.assertIn("not running", daemon.detail)
        self.assertIn("recover-daemon.sh", daemon.fix)

    def test_daemon_hung(self):
        (self.state / "daemon.pid").write_text(str(os.getpid()))
        report = self.run_diag(f"http://127.0.0.1:{free_port()}", check_daemon_hop=True)
        daemon = self.hop(report, "daemon")
        self.assertEqual(daemon.status, diagnose.FAIL)
        self.assertIn("socket does not answer", daemon.detail)

    def test_redact_and_json(self):
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{free_port()}"
        report = self.run_diag("http://100.101.102.103:8000")
        diagnose.redact(report)
        text = json.dumps(diagnose.as_dict(report))
        self.assertNotIn("100.101.102.103", text)
        self.assertNotIn("127.0.0.1", text)
        self.assertEqual(diagnose.as_dict(report)["first_failure"], "proxy")

    def test_cli_exit_code_and_app_offline_hint(self):
        env = dict(os.environ, MUSE_UM_RELAY_URL=f"http://127.0.0.1:{free_port()}")
        diag = subprocess.run([PY, "-m", "tools.muse_client", "diagnose", "--timeout", "1"],
                              cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(diag.returncode, 1, diag.stdout + diag.stderr)
        self.assertIn("first failing hop is 'tcp'", diag.stdout)
        inv = subprocess.run([PY, "-m", "tools.muse_client", "invoke", "--tool", "list_dir"],
                             cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(inv.returncode, 0)
        self.assertIn("APP_OFFLINE", inv.stderr)
        self.assertIn("diagnose", inv.stderr)


class RelayIncidents(DiagnoseCase):
    """Real Relay (and Panel) on a free loopback port."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="muse-diag-relay-"))
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.panel_key = secrets.token_urlsafe(32)
        cls.env = dict(os.environ, RELAY_HOST="127.0.0.1", RELAY_PORT=str(cls.port),
                       PYTHONPATH=str(REPO_ROOT), RELAY_STATE_FILE=str(cls.root / "relay.json"),
                       RELAY_PANEL_KEY=cls.panel_key, RELAY_INVOKE_KEY=secrets.token_urlsafe(32),
                       RELAY_WEB_ORIGIN=cls.url, RELAY_WEB_ALLOW_HTTP="1")
        for key in list(cls.env):
            if key.lower() in PROXY_VARS:
                del cls.env[key]
        out = subprocess.run([PY, "-m", "relay.bootstrap", "owner", "--name", "Diag owner"],
                             env=cls.env, cwd=REPO_ROOT, capture_output=True, text=True,
                             check=True)
        cls.owner_token = out.stdout.split("Token (shown once): ", 1)[1].strip()
        cls.procs = []
        cls.relay = cls.start(["-m", "relay.main"], cls.env, "relay.log")
        cls.wait(lambda: cls.http("GET", "/health")[0] == 200)
        cls.panel = None

    @classmethod
    def tearDownClass(cls):
        for proc in cls.procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        shutil.rmtree(cls.root, ignore_errors=True)

    @classmethod
    def start(cls, args, env, _log):
        proc = subprocess.Popen([PY, *args], cwd=REPO_ROOT, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.procs.append(proc)
        return proc

    @staticmethod
    def wait(fn, timeout=30.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if fn():
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        raise AssertionError("condition not met in time")

    @classmethod
    def http(cls, method, path, body=None):
        req = urllib.request.Request(cls.url + path, method=method,
                                     data=json.dumps(body).encode() if body else None)
        req.add_header("Authorization", f"Bearer {cls.owner_token}")
        req.add_header("Content-Type", "application/json")
        handler = urllib.request.ProxyHandler({})
        with urllib.request.build_opener(handler).open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")

    @classmethod
    def ensure_panel(cls, online: bool):
        if online and (cls.panel is None or cls.panel.poll() is not None):
            sandbox = cls.root / "sandbox"
            sandbox.mkdir(exist_ok=True)
            env = dict(cls.env, MUSE_UM_ROOT_DIR=str(sandbox), MUSE_UM_RELAY_URL=cls.url)
            cls.panel = cls.start(["app/panel.py"], env, "panel.log")
        if not online and cls.panel is not None and cls.panel.poll() is None:
            cls.panel.terminate()
            cls.panel.wait(timeout=5)
        cls.wait(lambda: cls.http("GET", "/health")[1]["panel_online"] is online)

    def paired_client(self, with_room=True) -> str:
        _, account = self.http("POST", "/api/accounts",
                               {"name": f"Diag {secrets.token_hex(2)}", "role": "member"})
        save_token(account["token"], self.state)
        session = {"account_id": account["account_id"], "relay_url": self.url, "room_id": None}
        if with_room:
            _, room = self.http("POST", "/api/rooms",
                                {"name": "diag", "member_ids": [account["account_id"]]})
            session["room_id"] = room["room_id"]
        (self.state / "session.json").write_text(json.dumps(session))
        return account["token"]

    def test_panel_offline(self):
        self.ensure_panel(False)
        self.paired_client()
        report = self.run_diag(self.url)
        self.assert_first_failure(report, "panel", "panel_online is false", "127.0.0.1")
        self.assertEqual(self.hop(report, "websocket").status, diagnose.OK)
        self.assertEqual(self.hop(report, "session").status, diagnose.SKIP)

    def test_https_to_plain_relay(self):
        report = self.run_diag(f"https://127.0.0.1:{self.port}")
        self.assert_first_failure(report, "tls", "plain HTTP", "http://")

    def test_https_to_plain_relay_via_proxy(self):
        proxy = self.server(connect_forwarder)
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        report = self.run_diag(f"https://127.0.0.1:{self.port}")
        self.assert_first_failure(report, "tls", "plain HTTP")

    def test_not_paired(self):
        self.ensure_panel(True)
        report = self.run_diag(self.url)
        self.assert_first_failure(report, "session", "no saved account token", "pair")

    def test_revoked_token(self):
        self.ensure_panel(True)
        save_token("not-a-valid-token-" + secrets.token_hex(8), self.state)
        report = self.run_diag(self.url)
        self.assert_first_failure(report, "session", "AUTH_REQUIRED", "pair code")

    def test_saved_room_gone(self):
        self.ensure_panel(True)
        self.paired_client(with_room=False)
        session = json.loads((self.state / "session.json").read_text())
        session["room_id"] = "room_conn_" + secrets.token_hex(8)
        (self.state / "session.json").write_text(json.dumps(session))
        report = self.run_diag(self.url)
        self.assert_first_failure(report, "room", "NOT_FOUND", "RELAY_STATE_FILE")

    def test_full_path_via_connect_forwarder_and_daemon(self):
        self.ensure_panel(True)
        token = self.paired_client()
        proxy = self.server(connect_forwarder)
        os.environ["MUSE_UM_PROXY"] = f"http://127.0.0.1:{proxy.port}"
        report = self.run_diag(self.url, timeout=5)
        self.assertIsNone(report.first_failure, diagnose.render(report))
        self.assertEqual(self.hop(report, "proxy").status, diagnose.OK)
        self.assertEqual(self.hop(report, "room").status, diagnose.OK)

        env = dict(os.environ, MUSE_UM_RELAY_URL=self.url)
        start = subprocess.run([PY, "-m", "tools.muse_client", "daemon", "start"],
                               cwd=REPO_ROOT, env=env, capture_output=True, text=True,
                               timeout=30)
        self.assertEqual(start.returncode, 0, start.stderr)
        try:
            self.wait(lambda: '"room_joined": true' in subprocess.run(
                [PY, "-m", "tools.muse_client", "daemon", "status", "--json"], cwd=REPO_ROOT,
                env=env, capture_output=True, text=True, timeout=30).stdout)
            out = subprocess.run([PY, "-m", "tools.muse_client", "diagnose"], cwd=REPO_ROOT,
                                 env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("[OK]   daemon", out.stdout)
            self.assertIn("result: all hops ok", out.stdout)
            for secret in (token,):
                self.assertNotIn(secret, out.stdout + out.stderr)
            self.assertNotRegex(out.stdout, r"ses_[0-9a-f]{16}|root_[0-9a-f]{8}")
        finally:
            subprocess.run([PY, "-m", "tools.muse_client", "daemon", "stop"], cwd=REPO_ROOT,
                           env=env, capture_output=True, text=True, timeout=30)


if __name__ == "__main__":
    unittest.main(verbosity=2)
