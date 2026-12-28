"""Rotating log. One line per event: time, level, folder, message (tab separated)."""

import logging
import logging.handlers
from datetime import datetime

from . import config, gitops

MAX_BYTES = 1_000_000
BACKUPS = 5


def write(level: str, folder: str, message: str) -> None:
    fields = [datetime.now().astimezone().isoformat(timespec="seconds"), level, folder, gitops.clean(message)]
    line = "\t".join(f.replace("\t", " ").replace("\n", " ") for f in fields)
    # The lock keeps two processes from rotating the file at the same moment.
    with config.lock("log"):
        handler = logging.handlers.RotatingFileHandler(
            config.home() / "backer.log", maxBytes=MAX_BYTES, backupCount=BACKUPS,
            encoding="utf-8", errors="backslashreplace")
        try:
            handler.emit(logging.LogRecord("backer", logging.INFO, "", 0, line, None, None))
        finally:
            handler.close()


def read(folder: str | None = None) -> list[list[str]]:
    """All log lines as [time, level, folder, message], oldest first."""
    entries = []
    base = config.home() / "backer.log"
    for path in [base.with_name(f"backer.log.{n}") for n in range(BACKUPS, 0, -1)] + [base]:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            parts = line.split("\t", 3)
            if len(parts) == 4 and folder in (None, parts[2]):
                entries.append(parts)
    return entries
