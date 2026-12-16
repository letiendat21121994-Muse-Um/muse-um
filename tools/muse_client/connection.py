"""Verified Relay routes for client setup and normal WebSocket connections."""
from __future__ import annotations

import json
import ssl
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

import websockets
from websockets.exceptions import InvalidMessage, InvalidProxyMessage, InvalidProxyStatus

from .state import write_text_private

CONFIG_FILE = "connection.json"
LOOPBACK = "127.0.0.1"
TIMEOUT = 5


class RouteError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def endpoint(url: str, schemes: dict[str, int]) -> tuple[str, int]:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else schemes[parsed.scheme]
        if (parsed.scheme in schemes and host and port and "@" not in parsed.netloc
                and host.isascii() and not any(c in url for c in "\r\n\t ")
                and not parsed.query and not parsed.fragment and parsed.path in ("", "/")):
            return host, port
    except (KeyError, ValueError):
        pass
    raise ValueError("Use a host URL without credentials, query, fragment or path.")


def relay_endpoint(url: str) -> tuple[str, int]:
    return endpoint(url, {"http": 80, "https": 443, "ws": 80, "wss": 443})


def proxy_endpoint(url: str) -> tuple[str, int]:
    return endpoint(url, {"http": 80})


@dataclass(frozen=True)
class Route:
    relay_url: str
    mode: str
    proxy: str | None = None
    listen_port: int = 8879
    expected_tailnet: str | None = None

    def __post_init__(self):
        relay_endpoint(self.relay_url)
        if self.mode not in ("direct", "proxy", "forwarder"):
            raise ValueError("Invalid route mode.")
        if self.mode == "forwarder" and urlsplit(self.relay_url).scheme not in ("https", "wss"):
            raise RouteError("FORWARDER_TLS_REQUIRED",
                             "Use HTTPS/WSS with a trusted Relay certificate for forwarder mode.")
        if self.mode != "direct":
            if not self.proxy:
                raise ValueError("Specify an HTTP tunnel proxy URL and port.")
            proxy_endpoint(self.proxy)
        if type(self.listen_port) is not int or not 1 <= self.listen_port <= 65535:
            raise ValueError("Invalid forwarder listen port.")

    def save(self, state_dir: Path) -> None:
        write_text_private(state_dir / CONFIG_FILE, json.dumps(asdict(self)) + "\n")


def load_route(state_dir: Path) -> Route | None:
    try:
        data = json.loads((state_dir / CONFIG_FILE).read_text(encoding="utf-8"))
        return Route(**data)
    except FileNotFoundError:
        return None
    except (OSError, TypeError, ValueError) as exc:
        raise RouteError("ROUTE_CONFIG", "Invalid connection config; rerun connection setup.") from exc


async def connect_route(ws_url: str, route: Route, **kwargs):
    options = {"proxy": route.proxy if route.mode == "proxy" else None}
    if route.mode == "forwarder":
        options.update(host=LOOPBACK, port=route.listen_port)
    try:
        return await websockets.connect(ws_url, **kwargs, **options, open_timeout=TIMEOUT)
    except InvalidProxyStatus as exc:
        status = exc.response.status_code
        if status in {502, 503, 504}:
            raise RouteError(
                "TUNNEL_NO_RELAY_RESPONSE",
                f"CONNECT returned HTTP {status}; check upstream Relay availability.",
            ) from exc
        raise RouteError(
            "PROXY_CONNECT_REJECTED",
            f"CONNECT returned HTTP {status}; check proxy port and Relay approval.",
        ) from exc
    except InvalidProxyMessage as exc:
        raise RouteError(
            "PROXY_CONNECT_INVALID", "Invalid CONNECT response; check the tunnel proxy port."
        ) from exc
    except ssl.SSLCertVerificationError as exc:
        raise RouteError("RELAY_TLS_CERT", "Check Relay hostname and certificate trust.") from exc
    except (ssl.SSLEOFError, InvalidMessage, TimeoutError, ConnectionResetError) as exc:
        if route.mode != "direct":
            raise RouteError(
                "TUNNEL_NO_RELAY_RESPONSE",
                "No valid Relay response through the tunnel; check proxy port, Relay approval and bind.",
            ) from exc
        raise RouteError("RELAY_NO_RESPONSE", "Check Relay bind, TLS and tailnet reachability.") from exc
    except ssl.SSLError as exc:
        raise RouteError("RELAY_TLS", "Check for a TLS/port mismatch on the Relay route.") from exc
    except OSError as exc:
        if route.mode == "forwarder":
            raise RouteError(
                "FORWARDER_UNREACHABLE", "Check systemctl --user status 'muse-connect-forwarder-*.service'."
            ) from exc
        if route.mode == "proxy":
            raise RouteError("PROXY_UNREACHABLE", "Check tunnel proxy host and port.") from exc
        if isinstance(exc, PermissionError):
            raise RouteError("DIRECT_DENIED", "Direct TCP denied; try the approved tunnel proxy.") from exc
        raise RouteError("DIRECT_UNREACHABLE", "Check tailnet enrollment, ACL and Relay bind.") from exc
    except websockets.exceptions.WebSocketException as exc:
        raise RouteError("RELAY_WEBSOCKET", "The endpoint rejected the Relay WebSocket handshake.") from exc
