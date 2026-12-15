"""Select and verify the Relay route without pairing or logging credentials."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from .client import relay_url_to_ws
from .connection import CONFIG_FILE, Route, RouteError, connect_route, load_route, relay_endpoint
from .forwarder import Forwarder, open_tunnel
from .state import get_state_dir, write_text_private

def forwarder_unit(state_dir: Path) -> str:
    profile = hashlib.sha256(os.fsencode(state_dir.resolve())).hexdigest()[:24]
    return f"muse-connect-forwarder-{profile}.service"


def check_tailnet(expected: str | None) -> None:
    if expected is None:
        return
    tailscale = shutil.which("tailscale") or "/opt/hatch/bin/tailscale"
    try:
        result = subprocess.run([tailscale, "status", "--json"], capture_output=True,
                                check=True, timeout=5)
        status = json.loads(result.stdout)
        tailnet = status.get("CurrentTailnet") or {}
        suffix = tailnet.get("MagicDNSSuffix") or status.get("MagicDNSSuffix")
        if status.get("BackendState") != "Running" or not isinstance(suffix, str) or not suffix:
            raise ValueError
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
        raise RouteError("TAILNET_UNVERIFIED", "Cannot verify tailnet identity with tailscale status --json.") from exc
    if suffix.rstrip(".").lower() != expected.rstrip(".").lower():
        raise RouteError("WRONG_TAILNET", "Connected to a different tailnet; enroll in the Relay's tailnet.")


async def probe(route: Route) -> None:
    try:
        ws = await connect_route(relay_url_to_ws(route.relay_url), route, close_timeout=1)
    except RouteError as exc:
        if route.mode == "forwarder" and exc.code == "TUNNEL_NO_RELAY_RESPONSE":
            # Surface a non-200 CONNECT separately from empty TLS/WebSocket data.
            _, writer = await open_tunnel(route)
            writer.close()
        raise
    await ws.close()


async def select_route(relay_url, mode, proxy, listen_port, expected_tailnet, report):
    check_tailnet(expected_tailnet)
    if mode != "auto" and mode != "direct" and not proxy:
        raise ValueError("Specify --proxy with the approved HTTP tunnel proxy URL.")
    modes = ("direct", "proxy", "forwarder") if mode == "auto" and proxy else (
        ("direct",) if mode == "auto" else (mode,)
    )
    for candidate in modes:
        try:
            route = Route(relay_url, candidate, proxy if candidate != "direct" else None,
                          listen_port, expected_tailnet)
            if candidate == "forwarder":
                server = await Forwarder(route).start(0)
                async with server:
                    await probe(replace(route, listen_port=server.sockets[0].getsockname()[1]))
            else:
                await probe(route)
        except RouteError as exc:
            report(f"{candidate}: {exc.code}: {exc}")
        else:
            report(f"{candidate}: Relay WebSocket handshake OK")
            return route
    raise RouteError("NO_RELAY_ROUTE", "No verified route; fix the failing stage above and retry.")


def _unit_path(value: Path) -> str:
    raw = str(value)
    if any(ch in raw for ch in "\r\n"):
        raise ValueError("Newlines are not supported in systemd paths.")
    return raw.replace("%", "%%")


def _unit_quote(value: Path) -> str:
    return '"' + _unit_path(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _systemctl(*args):
    try:
        subprocess.run(["systemctl", "--user", *args], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RouteError("FORWARDER_SERVICE", "Check the systemd user manager and forwarder journal.") from exc


def install_service(state_dir: Path) -> None:
    if sys.platform != "linux":
        raise RouteError("FORWARDER_SERVICE", "Managed forwarder setup requires Linux with systemd.")
    try:
        subprocess.run(["loginctl", "enable-linger"], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RouteError(
            "FORWARDER_BOOT", "Enable systemd lingering for this account, then rerun setup."
        ) from exc
    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    repo = Path(__file__).resolve().parents[2]
    unit = forwarder_unit(state_dir)
    write_text_private(unit_dir / unit, f"""[Unit]
Description=Muse Um loopback CONNECT forwarder
StartLimitIntervalSec=0

[Service]
Type=notify
NotifyAccess=main
TimeoutStartSec=10
WorkingDirectory={_unit_path(repo)}
ExecStart={_unit_quote(Path(sys.executable))} -m tools.muse_client.connection_setup --state-dir {_unit_quote(state_dir.resolve())} serve
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
""")
    _systemctl("daemon-reload")
    _systemctl("enable", unit)
    _systemctl("restart", unit)


def save_setup(route: Route, state_dir: Path) -> None:
    unit = forwarder_unit(state_dir)
    try:
        old = load_route(state_dir)
    except RouteError:
        old = None
    if route.mode == "forwarder":
        route.save(state_dir)
        try:
            install_service(state_dir)
            asyncio.run(probe(route))
        except (RouteError, OSError, ValueError):
            if old:
                old.save(state_dir)
            else:
                (state_dir / CONFIG_FILE).unlink(missing_ok=True)
            try:
                if old and old.mode == "forwarder":
                    _systemctl("restart", unit)
                else:
                    _systemctl("disable", "--now", unit)
            except RouteError:
                pass
            raise
    else:
        if old and old.mode == "forwarder":
            _systemctl("disable", "--now", unit)
        route.save(state_dir)


async def serve(route: Route) -> None:
    if route.mode != "forwarder":
        raise RouteError("ROUTE_CONFIG", "Set up forwarder mode before starting the service.")
    server = await Forwarder(route).start()
    async with server:
        if address := os.environ.get("NOTIFY_SOCKET"):
            if address.startswith("@"):
                address = "\0" + address[1:]
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
                notifier.settimeout(2)
                notifier.sendto(b"READY=1", address)
        print("Forwarder listening on loopback", flush=True)
        await server.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup")
    setup.add_argument("--relay", required=True)
    setup.add_argument("--mode", choices=("auto", "direct", "proxy", "forwarder"), default="auto")
    setup.add_argument("--proxy", help="Approved HTTP CONNECT URL (no credentials)")
    setup.add_argument("--listen-port", type=int, default=8879)
    setup.add_argument("--expected-tailnet", help="Relay tailnet's MagicDNS suffix")
    commands.add_parser("status")
    commands.add_parser("serve")
    args = parser.parse_args()
    try:
        state_dir = args.state_dir or get_state_dir()
        if args.command == "setup":
            relay_endpoint(args.relay)
            route = asyncio.run(select_route(args.relay, args.mode, args.proxy, args.listen_port,
                                             args.expected_tailnet, print))
            save_setup(route, state_dir)
            print(f"Saved verified {route.mode} route; no pair code or token was used.")
        else:
            route = load_route(state_dir)
            if route is None:
                raise RouteError("ROUTE_CONFIG", "No saved route; run connection setup first.")
            if args.command == "status":
                check_tailnet(route.expected_tailnet)
                asyncio.run(probe(route))
                print(f"{route.mode}: Relay WebSocket handshake OK (session not checked)")
            else:
                logging.basicConfig(level=logging.INFO)
                asyncio.run(serve(route))
    except RouteError as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("SETUP_IO: Check the state-directory permissions and whether the listen port is in use.",
              file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"ROUTE_CONFIG: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
