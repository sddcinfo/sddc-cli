"""Append-only audit trail for the remote-support engine (stdlib only).

One line per event: ISO-8601 UTC timestamp | event | detail. Records the
session lifecycle (enable, verify-pin success/failure with attempt counts,
disable, expiry cleanup, permission fixes) so every support box keeps an
inspectable who-did-what-when history. The PIN value and the tunnel token are
NEVER written here; callers pass only counts, reasons, and durations.

Best-effort by design: an audit write must never break the control flow, so
every OSError is swallowed (``record`` just reports whether a line landed).
The primary file lives in /var/log (the ctl runs as root); when that is not
writable the trail falls back beside the durable remote config dir. Files are
created 0o640: root and its group may read, the world may not.

This module is copied to /usr/local/lib/sddc with the ctl/gate engine, so it
must stay stdlib-only and parse under the box's system python (3.12 floor).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

from . import paths

AUDIT_MODE = 0o640


def _candidates():
    """Audit file locations, preferred first (computed per call so tests can
    repoint paths.CONFIG_DIR / paths.AUDIT_LOG)."""
    return (paths.AUDIT_LOG, paths.CONFIG_DIR / "audit.log")


def _ts() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def record(event: str, detail: str = "") -> bool:
    """Append one audit line. Returns True when a line was written somewhere."""
    line = f"{_ts()} | {event} | {detail}".rstrip() + "\n"
    for target in _candidates():
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(target), os.O_WRONLY | os.O_APPEND | os.O_CREAT, AUDIT_MODE)
            try:
                os.fchmod(fd, AUDIT_MODE)  # umask-proof: keep the file 0o640
                os.write(fd, line.encode())
            finally:
                os.close(fd)
            return True
        except OSError:
            continue
    return False


def tail(n: int = 50) -> list[str]:
    """The last ``n`` lines from the first readable audit file."""
    for target in _candidates():
        try:
            lines = target.read_text().splitlines()
        except OSError:
            continue
        if lines:
            return lines[-n:]
    return []
