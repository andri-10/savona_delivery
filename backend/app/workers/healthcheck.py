"""Container healthcheck for the worker: `python -m app.workers.healthcheck`.

The worker touches HEARTBEAT_FILE every HEARTBEAT_S while its event loop runs (active or
standby). Exit 0 if that happened within MAX_AGE_S, else 1. Reads a local file only."""

import sys
import tempfile
import time
from pathlib import Path

HEARTBEAT_FILE = Path(tempfile.gettempdir()) / "savona-worker-heartbeat"
HEARTBEAT_S = 10
MAX_AGE_S = 60


def beat() -> None:
    HEARTBEAT_FILE.touch()


def healthy(now: float | None = None) -> bool:
    try:
        age = (now if now is not None else time.time()) - HEARTBEAT_FILE.stat().st_mtime
    except OSError:
        return False
    return age <= MAX_AGE_S


if __name__ == "__main__":
    sys.exit(0 if healthy() else 1)
