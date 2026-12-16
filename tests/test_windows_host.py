import builtins
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from relay import host_backup, host_status, storage
from relay.config import load_config
from relay.main import RelayState
from tools import windows_host as host


class HostTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="Muse host with spaces ")
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in host.CONFIG_FIELDS:
            os.environ.pop(name, None)
        self.config = {
            "RELAY_HOST": str(host.TAILSCALE_IPV4.network_address + 2),
            "RELAY_PANEL_KEY": secrets.token_urlsafe(32),
        }

    def read(self):
        (self.repo / "windows-host.json").write_text(json.dumps(self.config), encoding="utf-8")
        return host.HostConfig.read(self.repo)

    def test_main_check_returns_zero_on_success(self):
        with (patch.object(sys, "argv", ["windows_host", "check"]),
              patch.object(host, "check_runtime") as check_runtime,
              patch.object(host.HostConfig, "read") as read_config):
            result = host.main()

        check_runtime.assert_called_once_with()
        read_config.assert_called_once_with(host.REPO)
        read_config.return_value.check_target.assert_called_once_with()
        self.assertEqual(result, 0)

    def test_main_check_returns_two_on_preflight_error(self):
        with (patch.object(sys, "argv", ["windows_host", "check"]),
              patch.object(host, "check_runtime"),
              patch.object(host.HostConfig, "read") as read_config,
              self.assertLogs(host.LOG, "ERROR")):
            read_config.return_value.check_target.side_effect = host.PreflightError("not ready")
            result = host.main()

        read_config.return_value.check_target.assert_called_once_with()
        self.assertEqual(result, 2)

    def test_missing_venv_and_websockets_have_actionable_errors(self):
        with patch.object(sys, "prefix", sys.base_prefix):
            with self.assertRaisesRegex(host.PreflightError, r"\.venv.*Register"):
                host.check_runtime()

        real_import = builtins.__import__

        def missing_websockets(name, *args, **kwargs):
            if name == "websockets":
                raise ModuleNotFoundError(name=name)
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=missing_websockets):
            with self.assertRaisesRegex(host.PreflightError, "Cannot import websockets.*requirements.txt"):
                host.check_runtime()

    def test_missing_malformed_and_unsafe_config(self):
        with self.assertRaisesRegex(host.PreflightError, "Missing windows-host.json"):
            host.HostConfig.read(self.repo)
        (self.repo / "windows-host.json").write_text("{invalid", encoding="utf-8")
        with self.assertRaisesRegex(host.PreflightError, "Invalid JSON"):
            host.HostConfig.read(self.repo)
        self.config["RELAY_HOST"] = "0.0.0.0"
        with self.assertRaisesRegex(host.PreflightError, "Tailscale IPv4"):
            self.read()

    def test_backup_copies_live_state_with_mixed_case_path(self):
        self.config["Relay_State_File"] = "live state.json"
        live = self.repo / self.config["Relay_State_File"]
        fallback = self.repo / "fallback state.json"
        room = {"name": "Test room", "members": set(),
                "messages": [{"id": "first", "seq": 1}], "last_seq": 1,
                "acks": {}, "idempotency": {}}
        for path in (live, fallback):
            storage.save(path, {}, {"room": room}, [])
        root = host_backup.private_root(self.repo / "backups", create=True)
        day = date.today()
        with patch.dict(os.environ, RELAY_STATE_FILE=str(fallback)), patch.object(host_backup, "REPO", self.repo):
            relay = RelayState(load_config(self.read().env))
            relay.append_message("room", {"id": "second"})
            host_backup.create_snapshot(root, self.repo / host_backup.CONFIG, day)
        saved = root / host_backup.snapshot_name(day) / host_backup.STATE
        _, rooms, _ = storage.load(saved, 500)
        self.assertEqual(rooms["room"]["last_seq"], 2)
        self.assertEqual(saved.read_bytes(), live.read_bytes())

    def test_rejects_differently_cased_duplicates(self):
        self.config.update(RELAY_STATE_FILE="live.json", Relay_State_File="other.json")
        with self.assertRaisesRegex(host.PreflightError, "duplicate setting names"):
            self.read()

    def test_loopback_url_and_wrong_port_fail_before_panel_starts(self):
        for url in ("http://127.0.0.1:8000", f"http://{self.config['RELAY_HOST']}:8001"):
            with self.subTest(url=url), self.assertRaisesRegex(host.PreflightError, "does not match Relay bind"):
                self.config["MUSE_UM_RELAY_URL"] = url
                self.read()

    def test_panel_hostname_must_resolve_to_relay_bind(self):
        self.config["MUSE_UM_RELAY_URL"] = "WS://host.example.invalid:8000"
        config = self.read()
        self.assertEqual(config.env["MUSE_UM_RELAY_URL"], "ws://host.example.invalid:8000")
        wrong = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8000))
        with patch.object(socket, "getaddrinfo", return_value=[wrong]):
            with self.assertRaisesRegex(host.PreflightError, "DNS does not point to RELAY_HOST"):
                config.check_target()
        right = (*wrong[:4], (config.address, config.port))
        with patch.object(socket, "getaddrinfo", return_value=[right]):
            config.check_target()
        self.assertEqual(config.env["MUSE_UM_PANEL_CONNECT_HOST"], config.address)

    def test_bad_url_does_not_echo_credentials(self):
        credential = secrets.token_urlsafe(32)
        self.config["MUSE_UM_RELAY_URL"] = f"http://user:{credential}@host.example.invalid:8000"
        with self.assertRaises(host.PreflightError) as exc:
            self.read()
        self.assertTrue("without credentials" in str(exc.exception)
                        and credential not in str(exc.exception))

    def test_retry_backoff_alerts_once_and_resets_on_recovery(self):
        self.config["WATCHDOG_ALERT_SECONDS"] = 3
        config = self.read()
        service = host.Component()
        with patch.object(host, "_start", side_effect=host.PreflightError("not ready")) as start:
            with self.assertLogs(host.LOG, "INFO") as log:
                for now in range(8):
                    status = service.advance(config, "relay", now, False, True, "not ready")
                    self.assertEqual(status["alert"], now >= 3)
                self.assertEqual(start.call_count, 4)
                self.assertEqual(service.next_attempt, 15)
                service.advance(config, "relay", 16, True, True, "")
                service.advance(config, "relay", 17, False, True, "not ready")
                self.assertEqual(service.next_attempt, 18)
        self.assertEqual(sum("ALERT relay" in line for line in log.output), 1)
        self.assertTrue(any("RECOVERY relay" in line for line in log.output))

    def test_real_relay_and_panel_recover_from_process_death(self):
        with socket.socket() as free_port:
            free_port.bind(("127.0.0.1", 0))
            port = free_port.getsockname()[1]
        self.config.update(RELAY_HOST="127.0.0.1", RELAY_PORT=port, WATCHDOG_ALERT_SECONDS=1)
        os.environ["PYTHONPATH"] = str(host.REPO)
        with patch.object(host, "TAILSCALE_IPV4", ipaddress.ip_network("127.0.0.0/8")):
            config = self.read()
        watchdog = host.Watchdog(config)
        self.addCleanup(lambda: host._stop(watchdog.relay.process))
        self.addCleanup(lambda: host._stop(watchdog.panel.process))

        def wait_for(predicate):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if predicate(watchdog.tick()):
                    return
                time.sleep(0.1)
            self.fail("Watchdog did not reach expected status; inspect service logs.")

        def online(status):
            return all(component["online"] for component in status.values())

        wait_for(online)
        relay = watchdog.relay.process
        panel = watchdog.panel.process
        relay.kill()
        relay.wait(timeout=5)
        # Keep Relay down for longer than the alert threshold, as when its bind is unavailable after boot.
        with self.assertLogs(host.LOG, "INFO") as log:
            with patch.object(host.HostConfig, "check_bind", side_effect=host.PreflightError("bind unavailable")):
                wait_for(lambda status: status["relay"]["alert"] and status["panel"]["alert"])
            local = json.loads(Path(config.env["MUSE_UM_HOST_STATUS_FILE"]).read_text(encoding="utf-8"))
            self.assertTrue(local["relay"]["alert"])
            self.assertTrue(local["panel"]["alert"])
            wait_for(online)
        self.assertIsNot(watchdog.relay.process, relay)
        self.assertIs(watchdog.panel.process, panel)
        self.assertTrue(any("ALERT relay" in line for line in log.output))
        self.assertTrue(any("RECOVERY relay" in line for line in log.output))
        self.assertFalse(config.health()["host_watchdog"]["relay"]["alert"])
        panel.kill()
        panel.wait(timeout=5)
        wait_for(online)
        self.assertIsNot(watchdog.panel.process, panel)
        old_relay, old_panel = watchdog.relay.process, watchdog.panel.process
        host._stop(old_panel)
        host._stop(old_relay)
        watchdog = host.Watchdog(config)
        wait_for(online)
        self.assertIsNot(watchdog.relay.process, old_relay)
        self.assertIsNot(watchdog.panel.process, old_panel)

    def test_stale_status_is_not_advertised(self):
        path = self.repo / "status.json"
        with patch.object(host_status.time, "time", return_value=100):
            host_status.write_status(path, {
                name: {"online": False, "alert": True, "down_seconds": 9}
                for name in ("relay", "panel")
            })
        with patch.dict(os.environ, MUSE_UM_HOST_STATUS_FILE=str(path)):
            with patch.object(host_status.time, "time", return_value=110):
                self.assertTrue(host_status.read_status()["relay"]["alert"])
            with patch.object(host_status.time, "time", return_value=131):
                self.assertIsNone(host_status.read_status())

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows cmd.exe and PowerShell")
    def test_batch_path_with_spaces_and_missing_venv(self):
        for script in ("windows-autostart.bat", "windows-autostart.ps1"):
            shutil.copyfile(host.REPO / script, self.repo / script)
        result = subprocess.run(
            'cmd.exe /d /c ""' + str(self.repo / "windows-autostart.bat") + '" -Mode Check"',
            cwd=self.repo.parent, capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 2)
        log = (self.repo / "windows-launcher.log").read_text(encoding="utf-8-sig")
        self.assertIn("Missing .venv", log)

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows PowerShell")
    def test_preflight_and_backup_can_log_while_watchdog_is_running(self):
        script = self.repo / "windows-autostart.ps1"
        shutil.copyfile(host.REPO / script.name, script)
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", ".venv"],
                       cwd=self.repo, check=True, timeout=30)
        tools = self.repo / "tools"
        tools.mkdir()
        (tools / "windows_host.py").write_text(
            "import sys, time\n"
            "from pathlib import Path\n"
            "if sys.argv[1] == 'watchdog':\n"
            "    print('Watchdog ready')\n"
            "    Path('ready').touch()\n"
            "    while not Path('stop').exists():\n"
            "        time.sleep(0.05)\n"
            "else:\n"
            "    print('Preflight ran')\n",
            encoding="utf-8",
        )
        relay = self.repo / "relay"
        relay.mkdir()
        (relay / "host_backup.py").write_text(
            "import sys\n"
            "assert sys.argv[1:] == ['create']\n"
            "print('Backup ran')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        launcher = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                    "RemoteSigned", "-File", str(script), "-Mode"]
        watchdog = subprocess.Popen([*launcher, "Watchdog"], cwd=self.repo, stdout=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 15
            while not (self.repo / "ready").exists():
                self.assertIsNone(watchdog.poll(), "Watchdog exited before it was ready")
                self.assertLess(time.monotonic(), deadline, "Watchdog startup timed out")
                time.sleep(0.05)
            check = subprocess.run([*launcher, "Check"], cwd=self.repo, capture_output=True, timeout=15)
            self.assertEqual(check.returncode, 0, check.stderr)
            backup = subprocess.run([*launcher, "Backup"], cwd=self.repo, capture_output=True, timeout=15)
            self.assertEqual(backup.returncode, 1, backup.stderr)
            self.assertIsNone(watchdog.poll())
        finally:
            (self.repo / "stop").touch()
            try:
                watchdog.wait(timeout=15)
            except subprocess.TimeoutExpired:
                watchdog.kill()
                watchdog.wait()
        self.assertIn("Preflight ran", (self.repo / "windows-launcher.log").read_text(encoding="utf-8-sig"))
        self.assertIn("Watchdog ready", (self.repo / "windows-watchdog-launcher.log").read_text(encoding="utf-8-sig"))
        self.assertIn("Backup ran", (self.repo / "windows-backup-launcher.log").read_text(encoding="utf-8-sig"))
