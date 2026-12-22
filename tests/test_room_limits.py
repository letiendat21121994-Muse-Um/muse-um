"""Room message/history limits and Panel composer placement (2026-12-22).

A long report (Gibson, seq 125-129) had to be split into five messages
under the old 8192-character cap, and room history trimmed at 500.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from relay import auth
from relay.config import load_config
from relay.main import (
    MAX_HTTP_BODY, PAGE_BYTE_BUDGET, RelayState, _cursor, _handle_http, _post)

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


class _Headers:
    def __init__(self, values):
        self.values = values

    def get_all(self, name):
        return [self.values[name]] if name in self.values else []


class _Request:
    def __init__(self, path, headers=None):
        self.path = path
        self.method = "GET"
        self.headers = _Headers(headers or {})


class _Connection:
    http_body = b""
    remote_address = ("127.0.0.1", 12345)


class PageBudgetAndExportTest(unittest.IsolatedAsyncioTestCase):
    def make_state(self, tmp):
        config = load_config({"RELAY_STATE_FILE": str(Path(tmp) / "s.json")})
        state = RelayState(config)
        for account_id, name in (("acc_owner", "Owner"), ("acc_out", "Out")):
            state.accounts[account_id] = {
                "name": name, "role": "owner" if account_id == "acc_owner" else "member",
                "token_hashes": [auth.digest(account_id + "-token-" + "x" * 32)],
                "revoked": False, "created_at": None}
        messages = [{
            "id": f"msg_{i}", "room_id": "room_1",
            "author_account_id": "acc_owner", "author_name": "Owner",
            "text": "ế" * 32768, "reply_to": None, "ts": 0, "seq": i + 1,
        } for i in range(10)]
        state.rooms["room_1"] = {
            "name": "Room", "members": {"acc_owner"}, "messages": messages,
            "last_seq": 10, "acks": {}, "idempotency": {}}
        return state

    def test_page_of_long_messages_fits_frame_budget(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            state = self.make_state(tmp)
            page = _cursor(state.rooms["room_1"], "acc_owner", 0, 10)
            self.assertGreaterEqual(len(page["messages"]), 1)
            self.assertLessEqual(len(json.dumps(page["messages"])),
                                 PAGE_BYTE_BUDGET)
            self.assertEqual(page["messages"][0]["seq"], 1)
            newest = _cursor(state.rooms["room_1"], "acc_owner", None, 10)
            self.assertEqual(newest["messages"][-1]["seq"], 10)
            self.assertLessEqual(len(json.dumps(newest["messages"])),
                                 PAGE_BYTE_BUDGET)

    def test_fit_page_large_history_is_fast(self):
        import time
        from relay.main import _fit_page
        messages = [{"seq": i, "text": "x" * 500} for i in range(5000)]
        start = time.monotonic()
        page = _fit_page(messages, keep_newest=False)
        self.assertLess(time.monotonic() - start, 2)
        self.assertLess(len(page), 5000)
        self.assertEqual(page[0]["seq"], 0)

    def test_http_body_cap_covers_vietnamese_message(self):
        import json
        body = json.dumps({"text": "ế" * 32768},
                          ensure_ascii=False).encode("utf-8")
        self.assertGreater(len(body), 65536)
        self.assertLessEqual(len(body), MAX_HTTP_BODY)

    async def test_export_member_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = self.make_state(tmp)
            path = "/api/rooms/room_1/export"
            member = await _handle_http(state, _Connection(), _Request(
                path, {"Authorization": "Bearer acc_owner-token-" + "x" * 32}))
            self.assertEqual(member.status_code, 200)
            self.assertEqual(member.body.count(b"\n"), 10)
            self.assertNotIn(b"token", member.body)
            outsider = await _handle_http(state, _Connection(), _Request(
                path, {"Authorization": "Bearer acc_out-token-" + "x" * 32}))
            self.assertEqual(outsider.status_code, 404)
            anonymous = await _handle_http(
                state, _Connection(), _Request(path))
            self.assertEqual(anonymous.status_code, 401)


if __name__ == "__main__":
    unittest.main()
