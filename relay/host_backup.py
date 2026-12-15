"""Daily private host snapshots and offline restore drills."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from datetime import date
from pathlib import Path

from relay import storage
from relay.config import DEFAULT_STATE_FILE

REPO = DEFAULT_STATE_FILE.parent
STATE = "relay-state.json"
CONFIG = "windows-host.json"
CERT = "tls-cert.pem"
KEY = "tls-key.pem"
MANIFEST = "manifest.json"
KEEP_DAYS = 14

WINDOWS_PRIVATE_ROOT = r"""
$ErrorActionPreference = 'Stop'
$Path = $env:MUSE_BACKUP_ACL_PATH
$Sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$Inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
if ($env:MUSE_BACKUP_ACL_CREATE -eq '1' -and -not [System.IO.Directory]::Exists($Path)) {
    $Security = New-Object System.Security.AccessControl.DirectorySecurity
    $Security.SetOwner($Sid)
    $Security.SetAccessRuleProtection($true, $false)
    $Rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
        $Sid, 'FullControl', $Inherit, 'None', 'Allow')
    $Security.AddAccessRule($Rule)
    [System.IO.Directory]::CreateDirectory($Path, $Security) | Out-Null
}
$Acl = Get-Acl -LiteralPath $Path
$Rules = @($Acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
if (-not $Acl.AreAccessRulesProtected -or $Acl.GetOwner([System.Security.Principal.SecurityIdentifier]) -ne $Sid -or
    $Rules.Count -ne 1 -or $Rules[0].IdentityReference -ne $Sid -or
    $Rules[0].AccessControlType -ne 'Allow' -or $Rules[0].FileSystemRights -ne 'FullControl' -or
    $Rules[0].InheritanceFlags -ne $Inherit -or $Rules[0].PropagationFlags -ne 'None') {
    exit 1
}
exit 0
"""


class BackupError(Exception):
    pass


def default_root() -> Path:
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "Muse-UM-Backups"
    return Path.home() / ".muse-um-backups"


def file_kind(path: Path, kind) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def private_root(path: Path, *, create: bool) -> Path:
    if path.resolve().is_relative_to(REPO) or path == path.parent:
        raise BackupError("The backup directory must be outside the checkout and not a volume root.")
    if (path.exists() or path.is_symlink()) and not file_kind(path, stat.S_ISDIR):
        raise BackupError("The backup directory must not be a link or reparse point.")
    if os.name == "nt":
        env = {**os.environ, "MUSE_BACKUP_ACL_PATH": str(path),
               "MUSE_BACKUP_ACL_CREATE": "1" if create else "0"}
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", WINDOWS_PRIVATE_ROOT],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False,
        )
        if result.returncode or not file_kind(path, stat.S_ISDIR):
            raise BackupError("The backup directory must have a private, inheritable Windows ACL.")
    else:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        if not file_kind(path, stat.S_ISDIR):
            raise BackupError("The private backup directory does not exist.")
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BackupError("The backup directory must be owned by this account and private (0700).")
    return path


def read_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError
    return value


def read_host_config(path: Path) -> dict:
    config = read_object(path)
    normalized = {name.upper(): value for name, value in config.items()}
    if len(normalized) != len(config):
        raise ValueError
    return normalized


@contextmanager
def open_backup_input(source: Path, *, live_state: bool):
    capture = live_state and os.name == "nt"
    with storage.state_file_access(source) if capture else nullcontext(), source.open("rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise BackupError("Backup inputs must be regular files.")
        if not capture:
            yield src
            return
        data = src.read()
    # Release the live file and its lock before writing or syncing the backup.
    with io.BytesIO(data) as src:
        yield src


def copy_private(source: Path, target: Path, *, live_state: bool = False) -> str:
    digest = hashlib.sha256()
    with open_backup_input(source, live_state=live_state) as src:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as dst:
            while chunk := src.read(1024 * 1024):
                digest.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
    return digest.hexdigest()


def tls_configured(config: dict) -> bool:
    return bool(config.get("RELAY_TLS_CERT") or config.get("RELAY_TLS_KEY")
                or str(config.get("RELAY_WEB_ORIGIN", "")).startswith("https://"))


def verify_snapshot(snapshot: Path, root: Path) -> None:
    if not file_kind(snapshot, stat.S_ISDIR) or not file_kind(snapshot / MANIFEST, stat.S_ISREG):
        raise BackupError("Snapshot or manifest is missing or not a regular backup.")
    try:
        manifest = read_object(snapshot / MANIFEST)
        files = manifest["files"]
        expected = {STATE, CONFIG}
        if not isinstance(files, dict) or manifest["version"] != 1 or set(files) not in (
            expected, expected | {CERT, KEY}
        ):
            raise ValueError
    except (KeyError, ValueError, OSError):
        raise BackupError("Invalid or unreadable snapshot manifest.") from None

    with tempfile.TemporaryDirectory(dir=root, prefix=".verify-") as scratch:
        restored = Path(scratch)
        for name, digest in files.items():
            source = snapshot / name
            if not file_kind(source, stat.S_ISREG) or copy_private(source, restored / name) != digest:
                raise BackupError(f"Snapshot file missing or failed its checksum: {name}.")
        try:
            storage.load(restored / STATE, sys.maxsize)
        except (ValueError, OSError):
            raise BackupError("The restored state could not be loaded by Relay.") from None
        try:
            config = read_host_config(restored / CONFIG)
        except (ValueError, OSError):
            raise BackupError("The restored Windows host configuration is invalid.") from None
        if tls_configured(config) and CERT not in files:
            raise BackupError("The snapshot is missing TLS material required by its host config.")
        if CERT in files:
            try:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(restored / CERT, restored / KEY, password=lambda: "")
            except (ValueError, OSError):
                raise BackupError("The restored TLS certificate and private key could not be loaded together.") from None


def snapshot_name(day: date) -> str:
    return f"daily-{day.isoformat()}"


def prune(root: Path) -> None:
    daily = []
    for path in root.glob("daily-*"):
        try:
            day = date.fromisoformat(path.name.removeprefix("daily-"))
        except ValueError:
            continue
        if (path.name == snapshot_name(day) and file_kind(path, stat.S_ISDIR)
                and file_kind(path / MANIFEST, stat.S_ISREG)):
            daily.append(path)
    for path in sorted(daily, reverse=True)[KEEP_DAYS:]:
        shutil.rmtree(path)


def create_snapshot(root: Path, config_path: Path, day: date) -> None:
    snapshot = root / snapshot_name(day)
    if snapshot.exists() or snapshot.is_symlink():
        verify_snapshot(snapshot, root)
    else:
        with tempfile.TemporaryDirectory(dir=root, prefix=".pending-") as pending:
            stage = Path(pending) / "snapshot"
            stage.mkdir(mode=0o700)
            try:
                files = {CONFIG: copy_private(config_path, stage / CONFIG)}
                config = read_host_config(stage / CONFIG)
            except (ValueError, OSError):
                raise BackupError("Windows host configuration is missing, unreadable or invalid.") from None
            keys = ("RELAY_STATE_FILE", "RELAY_WEB_ORIGIN", "RELAY_TLS_CERT", "RELAY_TLS_KEY")
            effective = {name: config.get(name) or os.environ.get(name) for name in keys}
            state = effective["RELAY_STATE_FILE"] or DEFAULT_STATE_FILE
            sources = {STATE: REPO / Path(state).expanduser()}
            if tls_configured(effective):
                for name, setting in ((CERT, "RELAY_TLS_CERT"), (KEY, "RELAY_TLS_KEY")):
                    value = effective[setting]
                    if not isinstance(value, str) or not value:
                        raise BackupError("TLS requires both a certificate and a private key.")
                    sources[name] = REPO / Path(value)
            for name, source in sources.items():
                try:
                    files[name] = copy_private(source, stage / name, live_state=name == STATE)
                except OSError:
                    raise BackupError(f"Required backup input missing or unreadable: {name}.") from None
            fd = os.open(stage / MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"version": 1, "files": files}, file)
                file.flush()
                os.fsync(file.fileno())
            verify_snapshot(stage, root)
            stage.rename(snapshot)
    prune(root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Private backup directory outside the checkout")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create and verify today's snapshot")
    create.add_argument("--host-config", type=Path, default=REPO / CONFIG)
    verify = commands.add_parser("verify", help="Restore a dated snapshot into scratch space and check it")
    verify.add_argument("date", type=date.fromisoformat, metavar="YYYY-MM-DD")
    args = parser.parse_args()
    try:
        root = private_root((args.root or default_root()).expanduser().absolute(),
                            create=args.command == "create")
        if args.command == "create":
            day = date.today()
            create_snapshot(root, args.host_config, day)
        else:
            day = args.date
            verify_snapshot(root / snapshot_name(day), root)
    except BackupError as exc:
        print(f"Host backup failed: {exc}", file=sys.stderr)
        return 1
    except (KeyError, OSError, TypeError, ValueError):
        print("Host backup failed: invalid settings or a filesystem error.", file=sys.stderr)
        return 1
    print(f"Host backup restore verified: {day.isoformat()}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
