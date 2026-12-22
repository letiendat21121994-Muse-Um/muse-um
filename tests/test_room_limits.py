"""Room message/history limits and Panel composer placement (2026-12-22).

A long report (Gibson, seq 125-129) had to be split into five messages
under the old 8192-character cap, and room history trimmed at 500.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from relay.config import load_config
from relay.main import RelayState, _post

REPO = Path(__file__).resolve().parent.parent


class RoomLimitsTest(unittest.TestCase):
    def test_defaults(self):
        config = load_config({})
        self.assertEqual(config.history_limit, 5000)
        self.assertEqual(config.max_message_chars, 32768)

    def test_max_message_chars_bounds(self):
        self.assertEqual(
            load_config({"RELAY_MAX_MESSAGE_CHARS": "8192"}).max_message_chars,
            8192)
        for bad in ("100", "65537", "abc"):
            with self.assertRaises(ValueError):
                load_config({"RELAY_MAX_MESSAGE_CHARS": bad})

    def test_long_report_fits_one_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(
                {"RELAY_STATE_FILE": str(Path(tmp) / "state.json")})
            state = RelayState(config)
            state.accounts["acc_owner"] = {
                "name": "Owner", "token_hashes": [], "role": "owner",
                "revoked": False, "created_at": None}
            state.rooms["room_1"] = {
                "name": "Room", "members": {"acc_owner"}, "messages": [],
                "last_seq": 0, "acks": {}, "idempotency": {}}
            result, message = _post(
                state, "room_1", "acc_owner", "x" * 20000, None, None)
            self.assertEqual(result["seq"], 1)
            self.assertEqual(len(message["text"]), 20000)
            with self.assertRaises(ValueError):
                _post(state, "room_1", "acc_owner", "x" * 32769, None, None)

    def test_panel_composer_above_history_with_export(self):
        html = (REPO / "app/static/index.html").read_text(encoding="utf-8")
        self.assertIn('maxlength="32768"', html)
        self.assertLess(html.index('id="post"'), html.index('id="messages"'))
        self.assertIn('id="post-identity"', html)
        self.assertIn('id="export"', html)
        js = (REPO / "app/static/app.js").read_text(encoding="utf-8")
        self.assertIn('"/export"', js)
        self.assertIn("post-identity", js)


if __name__ == "__main__":
    unittest.main()


class DeployScriptTest(unittest.TestCase):
    """Deploy must run outside the watchdog job (2026-12-21 incident)."""

    def test_deploy_task_registered_outside_watchdog(self):
        autostart = (REPO / "windows-autostart.ps1").read_text(encoding="utf-8")
        self.assertIn("Register-ScheduledTask -TaskName 'Muse-UM Deploy'",
                      autostart)
        self.assertIn("windows_deploy.ps1", autostart)

    def test_deploy_script_guards_and_exclusions(self):
        script = (REPO / "tools/windows_deploy.ps1").read_text(encoding="utf-8")
        for needle in ("Stop-ScheduledTask -TaskName 'Muse-UM Watchdog'",
                       "Start-ScheduledTask -TaskName 'Muse-UM Watchdog'",
                       "relay.host_backup create",
                       "/R:1 /W:1",
                       "windows-host.json", "relay-state.json",
                       "*.crt", "*.key",
                       "panel_online"):
            self.assertIn(needle, script)
