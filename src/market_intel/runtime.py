"""Things a scheduled run needs around it: a log file, and a PC that stays awake."""

from __future__ import annotations

import datetime as dt
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)

KEEP_LOGS = 60
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


@contextmanager
def log_to_file(folder: Path, command: str) -> Iterator[Path]:
    """Also write this run's log to ``folder``: Task Scheduler keeps none. INFO and up only,
    because the HTTP library's debug lines contain the Telegram bot token."""
    folder.mkdir(parents=True, exist_ok=True)
    for old in sorted(folder.glob("*.log"))[: -(KEEP_LOGS - 1)]:
        old.unlink(missing_ok=True)
    path = folder / f"{dt.datetime.now():%Y-%m-%d_%H%M%S}_{command}.log"
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield path
    finally:
        root.removeHandler(handler)
        handler.close()


def _set_execution_state(flags: int) -> bool:
    import ctypes

    return bool(ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags)))


@contextmanager
def keep_awake() -> Iterator[None]:
    """Ask Windows not to go to sleep from inactivity while the run lasts. It can't stop
    sleep from a closed lid or the power button, and on battery some laptops ignore it."""
    if sys.platform != "win32":
        yield
        return
    if not _set_execution_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
        log.warning("Windows didn't accept the request to stay awake during the run")
    try:
        yield
    finally:
        _set_execution_state(_ES_CONTINUOUS)
