import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from relay import host_backup as backup
from relay import storage


class HostBackupTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = backup.private_root(self.work / "backups", create=True)
        self.config = self.work / backup.CONFIG
        self.state = self.work / "custom-state.json"
        self.day = date(2026, 12, 1)
        self.snapshot = self.root / backup.snapshot_name(self.day)
        self.env = dict.fromkeys(
            ("RELAY_STATE_FILE", "RELAY_WEB_ORIGIN", "RELAY_TLS_CERT", "RELAY_TLS_KEY"), ""
        )
        self.enterContext(patch.dict(os.environ, self.env))
        self.write_config()
        self.accounts = {"fixture-owner": {"name": "Fixture", "role": "owner", "revoked": False,
                                          "created_at": None, "token_hashes": [
                                              hashlib.sha256(b"fixture").hexdigest()]}}
        self.rooms = {"fixture-room": {"name": "Demo", "members": {"fixture-owner"},
                                       "messages": [{"id": "fixture-message", "seq": 1, "text": "Hello"}],
                                       "last_seq": 1, "acks": {"fixture-owner": 1}, "idempotency": {}}}
        self.audit = [{"action": "fixture"}]
        storage.save(self.state, self.accounts, self.rooms, self.audit)

    def write_config(self, **fields):
        self.config.write_text(json.dumps({"RELAY_STATE_FILE": str(self.state), **fields}),
                               encoding="utf-8-sig")

    def test_restores_room_and_host_config_without_live_files(self):
        backup.create_snapshot(self.root, self.config, self.day)
        saved_config = self.config.read_bytes()
        self.state.unlink()
        self.config.unlink()
        result = subprocess.run(
            [sys.executable, "-m", "relay.host_backup", "--root", str(self.root),
             "verify", self.day.isoformat()],
            cwd=backup.REPO, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "Host backup restore verified: 2026-12-01.")
        self.assertEqual(storage.load(self.snapshot / backup.STATE, 500),
                         (self.accounts, self.rooms, self.audit))
        self.assertEqual((self.snapshot / backup.CONFIG).read_bytes(), saved_config)
        self.assertEqual(list(self.root.iterdir()), [self.snapshot])
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.snapshot.stat().st_mode), 0o700)
            for path in self.snapshot.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_retains_last_fourteen_successful_days_and_keeps_first_daily_copy(self):
        backup.create_snapshot(self.root, self.config, self.day)
        original = (self.snapshot / backup.STATE).read_bytes()
        storage.save(self.state, self.accounts, {}, self.audit)
        backup.create_snapshot(self.root, self.config, self.day)
        self.assertEqual((self.snapshot / backup.STATE).read_bytes(), original)
        unrelated = self.root / "daily-2020-01-01"
        unrelated.mkdir()
        for offset in range(2, 16):
            backup.create_snapshot(self.root, self.config, self.day + timedelta(days=offset))
        self.assertEqual({path.name for path in self.root.iterdir()}, {unrelated.name} | {
            backup.snapshot_name(self.day + timedelta(days=offset)) for offset in range(2, 16)
        })

    def test_uses_mixed_case_windows_config_over_environment(self):
        self.config.write_text(json.dumps({"Relay_State_File": str(self.state)}), encoding="utf-8")
        with patch.dict(os.environ, {"RELAY_STATE_FILE": str(self.work / "missing-state.json")}):
            backup.create_snapshot(self.root, self.config, self.day)
        self.assertEqual((self.snapshot / backup.STATE).read_bytes(), self.state.read_bytes())
        self.assertEqual((self.snapshot / backup.CONFIG).read_bytes(), self.config.read_bytes())

    def test_refuses_incomplete_or_corrupt_snapshot_without_publishing(self):
        original = self.state.read_bytes()
        self.state.unlink()
        with self.assertRaisesRegex(backup.BackupError, "Required backup input"):
            backup.create_snapshot(self.root, self.config, self.day)
        self.state.write_bytes(b"{}")
        with self.assertRaisesRegex(backup.BackupError, "could not be loaded by Relay"):
            backup.create_snapshot(self.root, self.config, self.day)
        self.state.write_bytes(original)
        self.write_config(RELAY_TLS_CERT="fixture-cert.pem")
        with self.assertRaisesRegex(backup.BackupError, "both a certificate and a private key"):
            backup.create_snapshot(self.root, self.config, self.day)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_verify_detects_tampering(self):
        backup.create_snapshot(self.root, self.config, self.day)
        (self.snapshot / backup.STATE).write_bytes(b"{}")
        with self.assertRaisesRegex(backup.BackupError, "failed its checksum"):
            backup.verify_snapshot(self.snapshot, self.root)
        self.assertEqual(list(self.root.iterdir()), [self.snapshot])

    @unittest.skipUnless(os.name == "nt", "Windows live-state sharing regression")
    def test_windows_copy_releases_live_state_before_writing_backup(self):
        target = self.root / backup.STATE
        original = self.state.read_bytes()
        real_open = os.open

        def open_after_save(path, *args, **kwargs):
            if path == target:
                storage.save(self.state, self.accounts, {}, self.audit)
            return real_open(path, *args, **kwargs)

        with patch.object(backup.os, "open", side_effect=open_after_save):
            backup.copy_private(self.state, target, live_state=True)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(storage.load(self.state, 500)[1], {})

    @unittest.skipUnless(os.name == "posix", "POSIX permission check")
    def test_rejects_shared_backup_root(self):
        self.root.chmod(0o755)
        with self.assertRaisesRegex(backup.BackupError, "private"):
            backup.private_root(self.root, create=True)

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL CLI needed to generate ephemeral TLS fixtures")
    def test_restores_tls_pair_without_live_keys(self):
        cert = self.work / "fixture-cert.pem"
        key = self.work / "fixture-key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-out", str(cert), "-keyout", str(key)],
            capture_output=True, check=True,
        )
        self.write_config(Relay_TLS_Cert=str(cert), relay_tls_key=str(key),
                          Relay_Web_Origin="https://localhost")
        expected = (cert.read_bytes(), key.read_bytes())
        backup.create_snapshot(self.root, self.config, self.day)
        cert.unlink()
        key.unlink()
        backup.verify_snapshot(self.snapshot, self.root)
        self.assertEqual(((self.snapshot / backup.CERT).read_bytes(),
                          (self.snapshot / backup.KEY).read_bytes()), expected)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.snapshot / backup.KEY).stat().st_mode), 0o600)
