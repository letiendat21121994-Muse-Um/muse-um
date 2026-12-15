"""JSON snapshot for durable Relay state. Use one Relay per state file."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

if os.name == "nt":
    import msvcrt

log = logging.getLogger(__name__)
VERSION = 2
ROLES = {"owner", "admin", "member"}


class StateWriteError(OSError):
    pass


@contextmanager
def state_file_access(path: Path):
    if os.name != "nt":
        yield
        return
    # Windows os.replace cannot replace an open destination, even with delete sharing.
    lock_path = path.with_name(f".{path.name}.access.lock")
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def load(path: Path, history_limit: int) -> tuple[dict, dict, list]:
    try:
        with path.open(encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}, {}, []
    except ValueError as exc:
        raise ValueError(f"Invalid Relay state JSON: {path}. Restore a known-good backup "
                         "or move the file aside to start empty.") from exc

    try:
        version = data["version"]
        if version not in (1, VERSION):
            raise ValueError
        accounts = data["accounts"]
        rooms = data["rooms"]
        audit = data["audit"] if version == VERSION else []
        if not isinstance(audit, list):
            raise ValueError
        for account in accounts.values():
            if version == 1:
                if set(account) != {"name", "token_hashes"}:
                    raise ValueError
                account.update(role="member", revoked=not account["token_hashes"], created_at=None)
            if (set(account) != {"name", "token_hashes", "role", "revoked", "created_at"}
                    or not isinstance(account["name"], str)
                    or account["role"] not in ROLES
                    or not isinstance(account["revoked"], bool)
                    or (account["created_at"] is not None
                        and type(account["created_at"]) not in (int, float))
                    or not isinstance(account["token_hashes"], list)
                    or not all(re.fullmatch(r"[0-9a-f]{64}", digest)
                               for digest in account["token_hashes"])):
                raise ValueError
        for room in rooms.values():
            if (not isinstance(room["name"], str)
                    or not isinstance(room["members"], list)
                    or not all(member in accounts for member in room["members"])
                    or not isinstance(room["messages"], list)
                    or not all(isinstance(message, dict) and isinstance(message.get("id"), str)
                               for message in room["messages"])):
                raise ValueError
            room["members"] = set(room["members"])
            if version == 1:
                for seq, message in enumerate(room["messages"], 1):
                    message["seq"] = seq
                room.update(last_seq=len(room["messages"]), acks={}, idempotency={})
            if (type(room["last_seq"]) is not int or room["last_seq"] < 0
                    or not isinstance(room["acks"], dict)
                    or not isinstance(room["idempotency"], dict)
                    or any(type(seq) is not int or not 0 <= seq <= room["last_seq"]
                           for seq in room["acks"].values())
                    or [m["seq"] for m in room["messages"]] != list(range(
                        room["last_seq"] - len(room["messages"]) + 1, room["last_seq"] + 1))):
                raise ValueError
            room["messages"] = room["messages"][-history_limit:]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid or unsupported Relay state format: {path}. Restore a known-good "
                         "backup or move the file aside to start empty.") from exc
    return accounts, rooms, audit


def _sync_parent(path: Path) -> None:
    if os.name == "posix":
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _backup_v1(path: Path) -> None:
    try:
        source = path.open("rb")
    except FileNotFoundError:
        return
    with source:
        if json.load(source)["version"] != 1:
            return
        source.seek(0)
        backup = path.with_name(f"{path.name}.v1.bak")
        if backup.exists():
            return
        temp_path = None
        try:
            with NamedTemporaryFile(mode="wb", dir=path.parent,
                                    prefix=f".{path.name}.backup.", suffix=".tmp",
                                    delete=False) as destination:
                temp_path = Path(destination.name)
                shutil.copyfileobj(source, destination)
                destination.flush()
                os.fsync(destination.fileno())
            if not backup.exists():
                os.replace(temp_path, backup)
                _sync_parent(backup)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


def save(path: Path, accounts: dict, rooms: dict, audit: list) -> None:
    data = {
        "version": VERSION,
        "accounts": accounts,
        "rooms": {room_id: {**room, "members": sorted(room["members"])}
                  for room_id, room in rooms.items()},
        "audit": audit,
    }
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=f".{path.name}.", suffix=".tmp",
                                delete=False) as file:
            temp_path = Path(file.name)
            json.dump(data, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        with state_file_access(path):
            _backup_v1(path)
            os.replace(temp_path, path)
        temp_path = None
    except OSError as exc:
        raise StateWriteError("Could not save Relay state") from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        _sync_parent(path)
    except OSError:
        # The replacement is already visible; keep in-memory state in sync.
        log.exception("Relay state was replaced but its directory could not be synced")
