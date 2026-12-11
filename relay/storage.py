"""JSON snapshot for durable Relay state. Use one Relay per state file."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

log = logging.getLogger(__name__)


class StateWriteError(OSError):
    pass


def load(path: Path, history_limit: int) -> tuple[dict, dict]:
    try:
        with path.open(encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}, {}
    except ValueError as exc:
        raise ValueError("Invalid Relay state JSON") from exc

    try:
        if data["version"] != 1:
            raise ValueError
        accounts = data["accounts"]
        rooms = data["rooms"]
        for account in accounts.values():
            if (set(account) != {"name", "token_hashes"}
                    or not isinstance(account["name"], str)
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
            room["messages"] = room["messages"][-history_limit:]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid or unsupported Relay state format") from exc
    return accounts, rooms


def save(path: Path, accounts: dict, rooms: dict) -> None:
    data = {
        "version": 1,
        "accounts": accounts,
        "rooms": {room_id: {**room, "members": sorted(room["members"])}
                  for room_id, room in rooms.items()},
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
    if os.name == "posix":
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            # The replacement is already visible; keep in-memory state in sync.
            log.exception("Relay state was replaced but its directory could not be synced")
