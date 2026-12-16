"""Secret-free status shared by the host watchdog and the Relay health API."""

import json
import os
import time
from pathlib import Path


def write_status(path, status):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"updated_at": time.time(), **status}), encoding="utf-8")
    os.replace(temp, path)


def read_status():
    path = os.environ.get("MUSE_UM_HOST_STATUS_FILE")
    if not path:
        return None
    try:
        status = json.loads(Path(path).read_text(encoding="utf-8"))
        if not 0 <= time.time() - status["updated_at"] <= 30:
            return None
        return {
            name: {
                "online": status[name]["online"] is True,
                "alert": status[name]["alert"] is True,
                "down_seconds": int(status[name]["down_seconds"]),
            }
            for name in ("relay", "panel")
        }
    except (OSError, ValueError, OverflowError, KeyError, TypeError):
        return None
