"""Preflight and supervise the private Windows Relay and Panel."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import os
import signal
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from relay.config import load_config
from relay.host_status import write_status

REPO = Path(__file__).resolve().parents[1]
TAILSCALE_IPV4 = ipaddress.ip_network("100.64.0.0/10")
LOG = logging.getLogger("windows-host")
CONFIG_FIELDS = (
    "RELAY_STATE_FILE", "RELAY_HISTORY_LIMIT", "RELAY_MAX_MESSAGE_CHARS",
    "RELAY_WEB_ORIGIN",
    "RELAY_WEB_ALLOW_HTTP", "RELAY_PANEL_KEY", "RELAY_INVOKE_KEY", "RELAY_TLS_CERT",
    "RELAY_TLS_KEY", "MUSE_UM_ROOT_DIR",
)
MODULES = {"relay": "relay.main", "panel": "app.panel"}
POLL_SECONDS = 2
STARTUP_GRACE = 20
MAX_BACKOFF = 60


class PreflightError(RuntimeError):
    pass


def check_runtime():
    if sys.version_info < (3, 12):
        raise PreflightError("Python 3.12+ required; install it and recreate .venv.")
    if sys.prefix == sys.base_prefix:
        raise PreflightError("The repo .venv is required; run the Windows launcher in Register mode.")
    try:
        import cryptography
        import websockets
        from websockets.asyncio import client, server

        if sys.platform == "win32":
            import win32api
            import win32job
    except (ImportError, OSError) as exc:
        name = getattr(exc, "name", None) or "native dependency"
        raise PreflightError(f"Cannot import {name}; run Register to install requirements.txt.") from None
    if websockets.__version__ != "17.4":
        raise PreflightError("websockets 17.4 required; run Register to install requirements.txt.")


def _port(value):
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 5:
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise PreflightError("RELAY_PORT must be an integer from 1 to 65535.")
    return value


def _parse_url(value, field):
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https", "ws", "wss") or not url.hostname
                or url.username is not None or url.password is not None
                or url.path not in ("", "/") or "?" in value or "#" in value
                or any(c.isspace() for c in value) or "%" in url.netloc or url.port == 0):
            raise ValueError
        secure = url.scheme in ("https", "wss")
        return url, url.port or (443 if secure else 80), secure
    except (AttributeError, ValueError):
        raise PreflightError(f"{field} must be a root HTTP(S) URL without credentials, query or fragment.") from None


@dataclass(frozen=True)
class HostConfig:
    repo: Path
    address: str
    port: int
    hostname: str
    tls: bool
    env: dict
    alert_after: int

    @classmethod
    def read(cls, repo):
        try:
            data = json.loads((repo / "windows-host.json").read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raise PreflightError("Missing windows-host.json; copy windows-host.example.json and fill it in.") from None
        except (ValueError, UnicodeError):
            raise PreflightError("Invalid JSON in windows-host.json; validate the file locally.") from None
        except OSError:
            raise PreflightError("Cannot read windows-host.json; check file permissions.") from None
        if not isinstance(data, dict):
            raise PreflightError("windows-host.json must contain a JSON object.")
        normalized = {name.upper(): value for name, value in data.items()}
        if len(normalized) != len(data):
            raise PreflightError("windows-host.json contains duplicate setting names with different casing.")
        data = normalized
        try:
            address = ipaddress.IPv4Address(data.get("RELAY_HOST"))
            if str(address) != data["RELAY_HOST"] or address not in TAILSCALE_IPV4:
                raise ValueError
        except (KeyError, ValueError):
            raise PreflightError("Set RELAY_HOST to the host Tailscale IPv4 address (tailscale ip -4).") from None
        port = _port(data.get("RELAY_PORT", 8000))
        env = os.environ.copy()
        for name in (*CONFIG_FIELDS, "MUSE_UM_RELAY_URL"):
            value = data.get(name)
            if value is None or value == "":
                continue
            if type(value) is int and name in ("RELAY_HISTORY_LIMIT", "RELAY_MAX_MESSAGE_CHARS"):
                value = str(value)
            if not isinstance(value, str) or any(c in value for c in "\x00\r\n"):
                raise PreflightError(f"{name} must be a valid single-line value in windows-host.json.")
            env[name] = value
        panel_key = env.get("RELAY_PANEL_KEY", "")
        if len(panel_key) < 32 or panel_key.startswith("<") or not panel_key.isascii() or not panel_key.isprintable():
            raise PreflightError("Set RELAY_PANEL_KEY to a random ASCII capability of at least 32 characters.")
        invoke_key = env.get("RELAY_INVOKE_KEY")
        if invoke_key and (len(invoke_key) < 32 or invoke_key == panel_key):
            raise PreflightError("RELAY_INVOKE_KEY must be at least 32 characters and differ from RELAY_PANEL_KEY.")
        cert, key = env.get("RELAY_TLS_CERT"), env.get("RELAY_TLS_KEY")
        if cert or key:
            if not (cert and key):
                raise PreflightError("Configure both RELAY_TLS_CERT and RELAY_TLS_KEY or remove both.")
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=lambda: "")
            except (OSError, ValueError):
                raise PreflightError("Cannot load Relay TLS files; check their paths, permissions and certificate/key match.") from None
        tls = bool(cert)
        if origin := env.get("RELAY_WEB_ORIGIN"):
            parsed, _, secure = _parse_url(origin, "RELAY_WEB_ORIGIN")
            if (parsed.scheme not in ("http", "https") or secure != tls
                    or (not secure and env.get("RELAY_WEB_ALLOW_HTTP") != "1")):
                raise PreflightError("RELAY_WEB_ORIGIN must use HTTPS with Relay TLS, or HTTP with explicit opt-in.")
            env["RELAY_WEB_ORIGIN"] = parsed.geturl().rstrip("/")
        url = data.get("MUSE_UM_RELAY_URL") or (origin if tls else None)
        url = url or f"{'https' if tls else 'http'}://{address}:{port}"
        parsed, target_port, secure = _parse_url(url, "MUSE_UM_RELAY_URL")
        hostname = parsed.hostname
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            literal = None
        if target_port != port or (literal is not None and literal != address) or hostname.rstrip(".") == "localhost":
            raise PreflightError("MUSE_UM_RELAY_URL does not match Relay bind: use its Tailscale address/DNS name and RELAY_PORT, not loopback.")
        if secure != tls:
            raise PreflightError("MUSE_UM_RELAY_URL scheme does not match Relay TLS settings.")
        alert_after = data.get("WATCHDOG_ALERT_SECONDS", 120)
        if type(alert_after) is not int or not 1 <= alert_after <= 86400:
            raise PreflightError("WATCHDOG_ALERT_SECONDS must be an integer from 1 to 86400.")
        proxy_bypass = ",".join(filter(None, (env.get("NO_PROXY"), str(address), hostname)))
        env.update(RELAY_HOST=str(address), RELAY_PORT=str(port), RELAY_ALLOW_PUBLIC_BIND="0",
                   MUSE_UM_RELAY_URL=parsed.geturl(), NO_PROXY=proxy_bypass,
                   no_proxy=proxy_bypass, MUSE_UM_PANEL_CONNECT_HOST=str(address),
                   MUSE_UM_HOST_STATUS_FILE=str(repo / "windows-watchdog-status.json"))
        for name in ("RELAY_STATE_FILE", "MUSE_UM_ROOT_DIR"):
            if not env.get(name):
                continue
            path = Path(env[name]).expanduser()
            env[name] = str(repo / path)
        try:
            load_config(env)
        except ValueError as exc:
            raise PreflightError(str(exc)) from None
        return cls(repo, str(address), port, hostname, tls, env, alert_after)

    def check_target(self):
        if self.hostname == self.address:
            return
        try:
            addresses = {row[4][0] for row in socket.getaddrinfo(
                self.hostname, self.port, socket.AF_INET, socket.SOCK_STREAM)}
        except OSError:
            raise PreflightError("Cannot resolve MUSE_UM_RELAY_URL on the host; check Tailscale DNS and Run Unattended.") from None
        if self.address not in addresses:
            raise PreflightError("MUSE_UM_RELAY_URL DNS does not point to RELAY_HOST; use the host's Tailscale DNS name.")

    def check_bind(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                if sys.platform == "win32":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((self.address, self.port))
        except OSError as exc:
            code = exc.winerror if hasattr(exc, "winerror") else exc.errno
            raise PreflightError(f"Cannot bind RELAY_HOST:RELAY_PORT (socket error {code}); check Tailscale is up and the port is not in use.") from None

    def health(self):
        connection = http.client.HTTPConnection(self.hostname, self.port, timeout=2)
        try:
            connection.sock = socket.create_connection((self.address, self.port), timeout=2)
            if self.tls:
                connection.sock = ssl.create_default_context().wrap_socket(
                    connection.sock, server_hostname=self.hostname)
            connection.request("GET", "/health", headers={"Connection": "close"})
            response = connection.getresponse()
            if response.status != 200:
                raise PreflightError(f"Relay /health returned HTTP {response.status}; check the process on RELAY_PORT.")
            data = json.loads(response.read(4096))
            if not isinstance(data, dict) or data.get("status") != "ok" or type(data.get("panel_online")) is not bool:
                raise ValueError
            return data
        except ssl.SSLError:
            raise PreflightError("Relay TLS health check failed; verify the certificate is trusted and matches MUSE_UM_RELAY_URL.") from None
        except (OSError, http.client.HTTPException) as exc:
            code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
            raise PreflightError(f"Cannot reach Relay /health ({code or type(exc).__name__}); check windows-relay.log and the bind address/port.") from None
        except (ValueError, UnicodeError):
            raise PreflightError("Invalid Relay /health response; check the process listening on RELAY_PORT.") from None
        finally:
            connection.close()


_JOB_HANDLE = None


def _set_pdeathsig():
    """Linux: ask the kernel to SIGTERM this child when the watchdog dies."""
    import ctypes

    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    if libc.prctl(1, signal.SIGTERM) != 0:  # PR_SET_PDEATHSIG
        os._exit(1)
    if os.getppid() == 1:  # watchdog already died before prctl ran
        os.kill(os.getpid(), signal.SIGTERM)


def _assign_child_to_job(process):
    if sys.platform != "win32" or _JOB_HANDLE is None:
        return
    try:
        import win32job

        win32job.AssignProcessToJobObject(_JOB_HANDLE, process._handle)
    except Exception:
        LOG.warning("Cannot assign child pid %d to the watchdog job object.", process.pid)


def _start(config, component):
    if component == "relay":
        config.check_bind()
    else:
        config.check_target()
        config.health()
    kwargs = {}
    if sys.platform.startswith("linux"):
        kwargs["preexec_fn"] = _set_pdeathsig
    with (config.repo / f"windows-{component}.log").open("ab") as output:
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", MODULES[component]], cwd=config.repo,
            env=config.env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            **kwargs,
        )
    _assign_child_to_job(process)
    return process


def _listener_present(config):
    """True when something already accepts TCP on the Relay bind address."""
    try:
        with socket.create_connection((config.address, config.port), timeout=0.5):
            return True
    except OSError:
        return False


class _SingleInstance:
    """Exclusive watchdog lock held for the process lifetime.

    A second watchdog (manual run next to the Scheduled Task) must not
    spawn a duplicate Relay/Panel pair or fight over the status file.
    The OS releases the lock when the holder dies, however it dies.
    """

    def __init__(self, repo):
        self.path = Path(repo) / "windows-watchdog.lock"
        self.handle = None

    def __enter__(self):
        self.handle = self.path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            self.handle = None
            raise PreflightError(
                "Another Muse-UM watchdog is already running; stop it before starting a second one."
            ) from None
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(f"{os.getpid()}\n".encode())
        self.handle.flush()
        return self

    def __exit__(self, *exc):
        if self.handle is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self.handle.close()
            self.handle = None
        return False


def _stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@dataclass
class Component:
    process: subprocess.Popen | None = None
    next_attempt: float = 0
    backoff: int = 1
    unhealthy_since: float | None = None
    down_since: float | None = None
    alerted: bool = False

    def advance(self, config, name, now, healthy, ready, reason):
        if healthy:
            if self.alerted:
                LOG.info("RECOVERY %s is healthy after %ds", name, now - self.down_since)
            self.backoff = 1
            self.next_attempt = now
            self.unhealthy_since = self.down_since = None
            self.alerted = False
            return {"online": True, "alert": False, "down_seconds": 0}
        if self.down_since is None:
            self.down_since = now
        elapsed = int(now - self.down_since)
        if not self.alerted and elapsed >= config.alert_after:
            LOG.error("ALERT %s down for %ds: %s", name, elapsed, reason)
            self.alerted = True
        if self.process is not None and self.process.poll() is not None:
            LOG.warning("%s exited (code %s); retrying", name, self.process.returncode)
            self.process = None
            self.unhealthy_since = None
            self.next_attempt = max(self.next_attempt, now + 1)
        if not ready:
            self.unhealthy_since = None
        elif self.process is not None:
            if self.unhealthy_since is None:
                self.unhealthy_since = now
            if now - self.unhealthy_since >= STARTUP_GRACE:
                LOG.warning("Restarting unhealthy %s: %s", name, reason)
                _stop(self.process)
                self.process = None
                self.unhealthy_since = None
                self.next_attempt = max(self.next_attempt, now + 1)
        elif now >= self.next_attempt:
            delay = self.backoff
            self.next_attempt = now + delay
            self.backoff = min(MAX_BACKOFF, delay * 2)
            try:
                self.process = _start(config, name)
            except PreflightError as exc:
                LOG.warning("%s startup blocked: %s Retrying in %ds.", name, exc, delay)
            except OSError as exc:
                LOG.warning("Cannot launch %s (OS error %s); retrying in %ds.", name,
                            getattr(exc, "winerror", None) or exc.errno, delay)
            else:
                self.unhealthy_since = now
                LOG.info("Started %s (pid %d)", name, self.process.pid)
        return {"online": False, "alert": self.alerted, "down_seconds": elapsed}

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None


class Watchdog:
    def __init__(self, config):
        self.config = config
        self.relay = Component()
        self.panel = Component()
        self.last_status = None
        self.last_write = 0.0
        self._adopted_relay = False
        self._adopted_panel = False

    def tick(self):
        health = None
        relay_reason = "Managed Relay process is not running"
        # Probe health even when Relay is not our child: a Relay left over
        # from a previous watchdog (or started manually) may already serve
        # the port. Adopt it instead of spawning a duplicate that cannot
        # bind and reporting offline while /health is fine.
        if self.relay.running or _listener_present(self.config):
            try:
                health = self.config.health()
            except PreflightError as exc:
                relay_reason = str(exc)
        relay_online = health is not None
        adopted_relay = relay_online and not self.relay.running
        if adopted_relay and not self._adopted_relay:
            LOG.warning(
                "Adopted an existing Relay already serving /health (not a watchdog "
                "child); status reflects live health and no duplicate will be "
                "spawned. Stopping the watchdog task will not stop that Relay; "
                "stop it manually or restart Windows to return to a managed pair."
            )
        self._adopted_relay = adopted_relay
        panel_online = relay_online and health["panel_online"]
        adopted_panel = panel_online and not self.panel.running
        if adopted_panel and not self._adopted_panel:
            LOG.warning(
                "Adopted an existing Panel already registered with Relay (not a "
                "watchdog child); no duplicate Panel will be spawned."
            )
        self._adopted_panel = adopted_panel
        now = time.monotonic()
        status = {
            "relay": self.relay.advance(self.config, "relay", now, relay_online, True, relay_reason),
            "panel": self.panel.advance(
                self.config, "panel", now, panel_online, relay_online,
                "Panel is not registered with Relay" if relay_online else "Relay is not reachable",
            ),
        }
        key = tuple((value["online"], value["alert"]) for value in status.values())
        if key != self.last_status or now - self.last_write >= 10:
            try:
                write_status(Path(self.config.env["MUSE_UM_HOST_STATUS_FILE"]), status)
            except OSError as exc:
                LOG.warning("Cannot update windows-watchdog-status.json (OS error %s).",
                            getattr(exc, "winerror", None) or exc.errno)
            self.last_status, self.last_write = key, now
        return status

    def run(self):
        def _terminate(signum, frame):
            raise KeyboardInterrupt

        previous = {}
        for name in ("SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                previous[sig] = signal.signal(sig, _terminate)
            except (ValueError, OSError):
                pass
        try:
            with _SingleInstance(self.config.repo):
                while True:
                    self.tick()
                    time.sleep(POLL_SECONDS)
        finally:
            _stop(self.panel.process)
            _stop(self.relay.process)
            for sig, handler in previous.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass


def _windows_job():
    """Put the watchdog in a kill-on-close job so Relay/Panel die with it.

    The handle is kept in a module global for the process lifetime; when
    the watchdog process ends for any reason (Task Scheduler stop kills
    the task action process, which Register now points straight at this
    Python watchdog), the OS closes the handle and the job terminates
    every child still in it. Children are also assigned explicitly in
    _start in case breakaway was inherited.
    """
    global _JOB_HANDLE
    if sys.platform != "win32":
        return
    import win32api
    import win32job

    try:
        job = win32job.CreateJobObject(None, "")
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        _JOB_HANDLE = job
    except Exception:
        raise PreflightError("Cannot create the Windows process job; check Scheduled Task permissions and Windows version.") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "watchdog", *MODULES))
    mode = parser.parse_args().mode
    options = {}
    if mode == "watchdog":
        options["filename"] = REPO / "windows-watchdog.log"
        options["encoding"] = "utf-8"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s", **options)
    try:
        check_runtime()
        config = HostConfig.read(REPO)
        if mode == "check":
            config.check_target()
            LOG.info("Host configuration and dependencies are valid.")
            return 0
        elif mode == "watchdog":
            _windows_job()
            LOG.info("Watching Relay and Panel (alert threshold %ds)", config.alert_after)
            Watchdog(config).run()
        else:
            _windows_job()
            process = _start(config, mode)
            LOG.info("Started %s; see windows-%s.log", mode, mode)
            try:
                result = process.wait()
            finally:
                _stop(process)
            return result if result >= 0 else 1
    except KeyboardInterrupt:
        return 0
    except PreflightError as exc:
        LOG.error("%s", exc)
    except OSError as exc:
        LOG.error("Host launcher OS error %s; check access to the repo, logs and local configuration.",
                  getattr(exc, "winerror", None) or exc.errno)
    return 2


if __name__ == "__main__":
    sys.exit(main())
