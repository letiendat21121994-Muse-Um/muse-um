"""Loopback-only, fixed-destination HTTP CONNECT forwarder."""
from __future__ import annotations

import asyncio
import logging

from .connection import LOOPBACK, TIMEOUT, Route, RouteError, proxy_endpoint, relay_endpoint

log = logging.getLogger(__name__)
IDLE_TIMEOUT = 90


async def open_tunnel(route: Route):
    assert route.proxy is not None
    host, port = relay_endpoint(route.relay_url)
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    writer = None
    try:
        async with asyncio.timeout(TIMEOUT):
            try:
                reader, writer = await asyncio.open_connection(*proxy_endpoint(route.proxy), limit=8192)
            except OSError as exc:
                raise RouteError("PROXY_UNREACHABLE", "Check tunnel proxy host and port.") from exc
            writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
            await writer.drain()
            headers = await reader.readuntil(b"\r\n\r\n")
        status = headers.split(b"\r\n", 1)[0].split()
        if (len(status) < 2 or status[0] not in (b"HTTP/1.0", b"HTTP/1.1")
                or len(status[1]) != 3 or not status[1].isdigit()):
            raise RouteError("PROXY_CONNECT_INVALID", "Invalid CONNECT response; check tunnel proxy port.")
        if status[1] != b"200":
            raise RouteError(
                "PROXY_CONNECT_REJECTED",
                f"CONNECT returned HTTP {int(status[1])}; check proxy port and Relay approval.",
            )
    except (OSError, EOFError, asyncio.LimitOverrunError) as exc:
        if writer is not None:
            writer.close()
        raise RouteError("PROXY_CONNECT_INVALID", "No valid CONNECT response; check tunnel proxy port.") from exc
    except BaseException:
        if writer is not None:
            writer.close()
        raise
    return reader, writer


async def _copy(reader, writer, on_data=None):
    while data := await reader.read(65536):
        if on_data is not None:
            on_data()
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


class Forwarder:
    def __init__(self, route: Route):
        self.route = route
        self.lock = asyncio.Lock()
        self.delay = 0
        self.retry_at = 0
        self.active = 0

    async def start(self, port: int | None = None):
        return await asyncio.start_server(
            self.handle, LOOPBACK, self.route.listen_port if port is None else port
        )

    def backoff(self, exc):
        self.delay = min(30, max(1, self.delay * 2))
        self.retry_at = asyncio.get_running_loop().time() + self.delay
        log.warning("%s: %s; retry backoff %ss", exc.code, exc, self.delay)

    async def handle(self, local_reader, local_writer):
        if self.active >= 64:
            local_writer.close()
            return
        self.active += 1
        remote_writer = None
        tasks = []
        remote_data = False
        loop = asyncio.get_running_loop()
        deadline = 0.0

        def sent():
            nonlocal deadline
            if remote_data:
                deadline = loop.time() + IDLE_TIMEOUT

        def received():
            nonlocal remote_data
            if not remote_data:
                self.delay = self.retry_at = 0
                remote_data = True
            sent()

        async def expire():
            while (remaining := deadline - loop.time()) > 0:
                await asyncio.sleep(remaining)

        try:
            async with self.lock:
                remaining = self.retry_at - loop.time()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                try:
                    remote_reader, remote_writer = await open_tunnel(self.route)
                except RouteError as exc:
                    self.backoff(exc)
                    return
            deadline = loop.time() + TIMEOUT
            sending = asyncio.create_task(_copy(local_reader, remote_writer, sent))
            receiving = asyncio.create_task(_copy(remote_reader, local_writer, received))
            watchdog = asyncio.create_task(expire())
            tasks = [sending, receiving, watchdog]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if done == {sending} and sending.exception() is None:
                done, _ = await asyncio.wait([receiving, watchdog], return_when=asyncio.FIRST_COMPLETED)
            if not remote_data and (receiving in done or watchdog in done):
                self.backoff(RouteError("TUNNEL_NO_RELAY_RESPONSE",
                                        "CONNECT returned 200 but upstream sent no data"))
        finally:
            for task in tasks:
                task.cancel()
            local_writer.close()
            if remote_writer is not None:
                remote_writer.close()
            self.active -= 1
            await asyncio.gather(*tasks, return_exceptions=True)
