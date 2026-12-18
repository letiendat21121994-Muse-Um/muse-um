import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.muse_client import diagnose
from tools.muse_client.daemon import client_version_status, daemon_status, evaluate_liveness


class DaemonLivenessTest(unittest.TestCase):
    def test_live_pid_and_fresh_legacy_timestamp(self):
        self.assertEqual(evaluate_liveness({"pid": os.getpid(), "updated_at": 90}, 100, 10),
                         {"alive": True, "stale": False, "liveness_reason": None,
                          "heartbeat_age_s": 10})

    def test_invalid_pids_and_heartbeats_do_not_look_alive(self):
        for pid in (None, True, 0, -1, 2**63):
            with self.subTest(pid=pid):
                status = evaluate_liveness({"pid": pid, "heartbeat_at": 100}, 100, 10)
                self.assertEqual(status["liveness_reason"], "pid_dead")
        for timestamp in (None, "99", True, 101, 89, float("nan")):
            with self.subTest(timestamp=timestamp):
                status = evaluate_liveness({"pid": os.getpid(), "heartbeat_at": timestamp},
                                           100, 10)
                self.assertEqual(status["liveness_reason"], "heartbeat_stale")

    def test_stale_socket_reply_is_not_connected_or_ready(self):
        stale = {"ok": True, "daemon": "running", "connected": True, "room_joined": True,
                 "catchup_complete": True, "pid": os.getpid(), "heartbeat_at": 0}
        with patch("tools.muse_client.daemon.daemon_call", return_value=stale):
            status = daemon_status(Path("."))
        self.assertFalse(status["connected"])
        self.assertFalse(status["room_joined"])
        self.assertFalse(status["catchup_complete"])
        self.assertFalse(status["alive"])
        self.assertEqual(status["liveness_reason"], "heartbeat_stale")

    def test_disk_fallback_requires_socket_even_with_fresh_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            path = state_dir / "daemon-status.json"
            with patch("tools.muse_client.daemon.daemon_call", return_value=None):
                self.assertEqual(daemon_status(state_dir)["liveness_reason"], "pid_dead")
                path.write_text(json.dumps({"connected": True, "room_joined": True,
                                            "pid": os.getpid(), "heartbeat_at": 100}))
                with patch("tools.muse_client.daemon.time.time", return_value=100):
                    status = daemon_status(state_dir)
        self.assertEqual(status["daemon"], "stopped")
        self.assertFalse(status["alive"])
        self.assertFalse(status["connected"])
        self.assertFalse(status["room_joined"])
        self.assertTrue(status["stale"])
        self.assertEqual(status["liveness_reason"], "socket_unreachable")

    def test_diagnose_rejects_expired_heartbeat_from_live_socket(self):
        report = diagnose.Report()
        stale = {"ok": True, "connected": True, "room_joined": True,
                 "pid": os.getpid(), "heartbeat_at": 0}
        with tempfile.TemporaryDirectory() as directory:
            with patch("tools.muse_client.diagnose.daemon_call", return_value=stale):
                diagnose.check_daemon(report, None, Path(directory), 1)
        self.assertEqual(report.hops[0].status, diagnose.FAIL)
        self.assertEqual(report.hops[0].cause, "heartbeat_stale")

    def test_version_without_git(self):
        with patch("tools.muse_client.daemon.subprocess.check_output",
                   side_effect=FileNotFoundError):
            self.assertEqual(client_version_status(), {
                "client_commit": None, "origin_main_commit": None,
                "commits_behind": None, "client_behind_main": False,
            })
