"""Offline incident simulations for the managed Relay connection routes."""
import asyncio
import json
import os
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import websockets

from tools.muse_client.client import RelayClient, RelayError, require_relay_url
from tools.muse_client.connection import Route, RouteError
from tools.muse_client.connection_setup import forwarder_unit, install_service, probe, select_route
from tools.muse_client.daemon import Daemon
from tools.muse_client.forwarder import Forwarder, _copy
from tools.muse_client.state import append_queue, save_session
from tools.muse_client.token_crypto import save_token


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.relay_port = await self.start_relay()
        self.relay_url = f"http://127.0.0.1:{self.relay_port}"
        self.targets = []

    async def start_relay(self, tls=None):
        async def relay(ws):
            async for message in ws:
                request = json.loads(message)
                await ws.send(json.dumps({"type": "status_result", "id": request["id"]}))

        server = await websockets.serve(relay, "127.0.0.1", 0, ssl=tls)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return server.sockets[0].getsockname()[1]

    async def proxy(self, behavior="tunnel", *, response_status=None):
        async def handle(reader, writer):
            remote = None
            tasks = []
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                self.targets.append(headers.split(b"\r\n", 1)[0].split()[1])
                status = response_status or (
                    b"403 Forbidden" if behavior == "reject" else b"200 Connection Established"
                )
                writer.write(b"HTTP/1.1 " + status + b"\r\n\r\n")
                await writer.drain()
                if behavior != "tunnel" or response_status is not None:
                    return
                upstream, remote = await asyncio.open_connection("127.0.0.1", self.relay_port)
                tasks = [asyncio.create_task(_copy(reader, remote)),
                         asyncio.create_task(_copy(upstream, writer))]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                writer.close()
                if remote:
                    remote.close()
                await asyncio.gather(*tasks, return_exceptions=True)

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    async def test_wrong_proxy_port_rejected_or_silent_tls(self):
        for behavior, code in (("reject", "PROXY_CONNECT_REJECTED"),
                               ("empty", "TUNNEL_NO_RELAY_RESPONSE")):
            proxy = await self.proxy(behavior)
            for mode in ("proxy", "forwarder"):
                with self.subTest(behavior=behavior, mode=mode):
                    stages = []
                    with self.assertRaisesRegex(RouteError, "No verified route"):
                        await select_route(self.relay_url.replace("http:", "https:"),
                                           mode, proxy, 8879, None, stages.append)
                    self.assertTrue(any(code in stage for stage in stages), stages)

    async def run_room_list(self, state, relay_override=None):
        env = {**os.environ, "MUSE_UM_STATE_DIR": str(state), "no_proxy": "127.0.0.1"}
        env.pop("MUSE_UM_PROXY", None)
        env.pop("MUSE_UM_RELAY_URL", None)
        if relay_override:
            env["MUSE_UM_RELAY_URL"] = relay_override
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tools.muse_client", "room", "list", env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        return proc.returncode, stdout.decode(), stderr.decode()

    async def test_offline_room_list_does_not_show_other_rooms(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        save_token("test-token", state)
        save_session({"room_id": "selected-room"}, state)
        append_queue({"id": "other-message", "room_id": "other-room", "seq": 1}, state)
        unreachable_url = "http://127.0.0.1:1"
        for managed, code in ((False, "APP_OFFLINE"), (True, "DIRECT_UNREACHABLE")):
            with self.subTest(managed=managed):
                if managed:
                    Route(unreachable_url, "direct").save(state)
                rc, stdout, stderr = await self.run_room_list(state, None if managed else unreachable_url)
                self.assertEqual(rc, 0, stderr)
                self.assertIn(f"({code}:", stderr)
                self.assertEqual(stdout, "")

    async def test_room_list_falls_back_on_proxy_gateway_errors_but_not_rejections(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        save_token("test-token", state)
        save_session({"room_id": "selected-room"}, state)
        message = {"id": "cached-message", "room_id": "selected-room", "seq": 1}
        append_queue(message, state)
        for status, fallback in ((b"502 Bad Gateway", True), (b"503 Service Unavailable", True),
                                 (b"504 Gateway Timeout", True), (b"403 Forbidden", False),
                                 (b"407 Proxy Authentication Required", False)):
            with self.subTest(status=status):
                proxy = await self.proxy(response_status=status)
                Route(self.relay_url, "proxy", proxy).save(state)
                rc, stdout, stderr = await self.run_room_list(state)
                self.assertIn(f"CONNECT returned HTTP {status[:3].decode()}", stderr)
                if fallback:
                    self.assertEqual(rc, 0, stderr)
                    self.assertIn("warning:", stderr)
                    self.assertEqual(json.loads(stdout), message)
                else:
                    self.assertNotEqual(rc, 0)
                    self.assertIn("PROXY_CONNECT_REJECTED", stderr)
                    self.assertEqual(stdout, "")

    async def test_direct_permission_denied_falls_back_to_working_proxy(self):
        proxy = await self.proxy()
        real_connect = websockets.connect

        def connect(*args, **kwargs):
            if kwargs["proxy"] is None:
                raise PermissionError(1, "Operation not permitted")
            return real_connect(*args, **kwargs)

        stages = []
        with patch("tools.muse_client.connection.websockets.connect", connect):
            route = await select_route(self.relay_url, "auto", proxy, 8879, None, stages.append)
        self.assertEqual(route.mode, "proxy")
        self.assertIn("DIRECT_DENIED", stages[0])
        self.assertEqual(self.targets, [f"127.0.0.1:{self.relay_port}".encode()])

    async def test_connected_on_wrong_tailnet_is_not_accepted(self):
        status = {"BackendState": "Running", "CurrentTailnet": {"MagicDNSSuffix": "wrong.invalid"}}
        with patch("tools.muse_client.connection_setup.subprocess.run") as run:
            run.return_value.stdout = json.dumps(status).encode()
            with self.assertRaises(RouteError) as error:
                await select_route(self.relay_url, "auto", None, 8879, "right.invalid", self.fail)
            self.assertEqual(error.exception.code, "WRONG_TAILNET")
            self.assertEqual(run.call_args.args[0][1:], ["status", "--json"])
            run.return_value.stdout = json.dumps({"BackendState": "Running"}).encode()
            with self.assertRaises(RouteError) as unverified:
                await select_route(self.relay_url, "auto", None, 8879, "right.invalid", self.fail)
            self.assertEqual(unverified.exception.code, "TAILNET_UNVERIFIED")

    async def test_forwarder_requires_authenticated_relay_tls(self):
        with self.assertRaises(RouteError) as error:
            Route(self.relay_url, "forwarder", "http://127.0.0.1:1")
        self.assertEqual(error.exception.code, "FORWARDER_TLS_REQUIRED")

    async def test_forwarder_releases_silent_and_idle_tunnels(self):
        for initial in (b"", b"upstream data"):
            async def stall(reader, writer):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n" + initial)
                    await writer.drain()
                    await reader.read()
                finally:
                    writer.close()

            upstream = await asyncio.start_server(stall, "127.0.0.1", 0)
            async with upstream:
                proxy = f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}"
                forwarder = Forwarder(Route("https://relay.invalid", "forwarder", proxy))
                with patch("tools.muse_client.forwarder.TIMEOUT", 0.1), patch(
                        "tools.muse_client.forwarder.IDLE_TIMEOUT", 0.1):
                    server = await forwarder.start(0)
                    async with server:
                        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
                        try:
                            self.assertEqual(await asyncio.wait_for(reader.read(), 2), initial)
                            self.assertEqual(forwarder.active, 0)
                        finally:
                            writer.close()
                            await writer.wait_closed()

    @unittest.skipUnless(os.name == "posix", "needs Linux service paths")
    async def test_forwarder_profiles_keep_distinct_units(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = [root / "first", root / "second"]
            units = [forwarder_unit(state) for state in profiles]
            self.assertNotEqual(*units)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": directory}), patch(
                    "tools.muse_client.connection_setup.subprocess.run") as run:
                for state in profiles:
                    install_service(state)
            for unit, state in zip(units, profiles):
                file = root / "systemd" / "user" / unit
                self.assertIn(f'--state-dir "{state}" serve', file.read_text())
                self.assertIn(["systemctl", "--user", "restart", unit],
                              [call.args[0] for call in run.call_args_list])

    async def test_running_daemon_uses_new_saved_relay_on_reconnect(self):
        second_url = f"http://127.0.0.1:{await self.start_relay()}"
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"MUSE_UM_RELAY_URL": "", "MUSE_UM_PROXY": ""}):
            state = Path(directory)
            Route(self.relay_url, "direct").save(state)
            daemon = Daemon(state_dir=state)
            attempts = []

            async def login_and_join():
                attempts.append(daemon.client.ws.remote_address[1])
                if len(attempts) == 1:
                    Route(second_url, "direct").save(state)
                    await daemon.client.ws.close()
                else:
                    daemon._stop.set()

            with patch.object(daemon, "_login_and_join", login_and_join):
                await asyncio.wait_for(daemon._serve_forever(), 6)
            self.assertEqual(attempts, [self.relay_port, int(second_url.rsplit(":", 1)[1])])
            self.assertEqual(daemon.relay_url, second_url)

    @unittest.skipUnless(os.name == "posix" and shutil.which("openssl"), "needs systemd-style paths and OpenSSL")
    async def test_forwarder_relaunch_uses_same_saved_route(self):
        proxy = await self.proxy()
        reservation = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = reservation.sockets[0].getsockname()[1]
        reservation.close()
        await reservation.wait_closed()
        with tempfile.TemporaryDirectory(prefix="muse VM ") as directory:
            state = Path(directory)
            cert, key = state / "cert.pem", state / "key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=relay.invalid", "-addext", "subjectAltName=DNS:relay.invalid",
                 "-keyout", str(key), "-out", str(cert)],
                check=True, capture_output=True,
            )
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            self.relay_port = await self.start_relay(tls)
            trusted = patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)})
            trusted.start()
            self.addCleanup(trusted.stop)
            route = Route(f"https://relay.invalid:{self.relay_port}", "forwarder", proxy, port)
            route.save(state)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": directory}), patch(
                    "tools.muse_client.connection_setup.subprocess.run") as run:
                install_service(state)
            unit_name = forwarder_unit(state)
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                ["loginctl", "enable-linger"], ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", unit_name], ["systemctl", "--user", "restart", unit_name],
            ])
            unit = (state / "systemd" / "user" / unit_name).read_text()
            self.assertIn("WantedBy=default.target", unit)
            self.assertIn("Restart=always", unit)
            self.assertIn("Type=notify", unit)
            self.assertIn("NotifyAccess=main", unit)
            cwd = next(line.split("=", 1)[1] for line in unit.splitlines()
                       if line.startswith("WorkingDirectory="))
            argv = shlex.split(next(line.split("=", 1)[1] for line in unit.splitlines()
                                    if line.startswith("ExecStart=")))
            second_state = state / "second"
            route.save(second_state)
            second_argv = [str(second_state) if arg == str(state) else arg for arg in argv]
            loop = asyncio.get_running_loop()
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifications:
                address = str(state / "notify.sock")
                notifications.bind(address)
                notifications.setblocking(False)
                env = {**os.environ, "NOTIFY_SOCKET": address}
                for iteration in range(2):
                    process = await asyncio.create_subprocess_exec(
                        *argv, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                    )
                    try:
                        self.assertEqual(await asyncio.wait_for(loop.sock_recv(notifications, 1024), 5),
                                         b"READY=1")
                        if iteration == 0:
                            second = await asyncio.create_subprocess_exec(
                                *second_argv, cwd=cwd, env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            try:
                                self.assertEqual(await asyncio.wait_for(second.wait(), 5), 1)
                                with self.assertRaises(BlockingIOError):
                                    notifications.recv(1024)
                            finally:
                                if second.returncode is None:
                                    second.kill()
                                    await second.wait()
                        await probe(route)
                        with self.assertRaises(RouteError) as untrusted:
                            await probe(replace(route, relay_url=route.relay_url.replace("relay.invalid", "other.invalid")))
                        self.assertEqual(untrusted.exception.code, "RELAY_TLS_CERT")
                        # The WebSocket Host remains the Relay; ambient proxy cannot hijack the route.
                        with patch.dict(os.environ, {"MUSE_UM_RELAY_URL": "", "MUSE_UM_PROXY": "",
                                                     "MUSE_UM_STATE_DIR": directory,
                                                     "HTTP_PROXY": "http://127.0.0.1:1"}):
                            async with RelayClient(require_relay_url(), state) as client:
                                self.assertEqual((await client.request("status"))["type"], "status_result")
                    finally:
                        process.kill()
                        await process.wait()
                    with self.assertRaises(RelayError) as stopped:
                        await RelayClient(route.relay_url, state).connect()
                    self.assertEqual(stopped.exception.code, "FORWARDER_UNREACHABLE")
            self.assertEqual({target.decode() for target in self.targets},
                             {f"relay.invalid:{self.relay_port}"})


if __name__ == "__main__":
    unittest.main()
