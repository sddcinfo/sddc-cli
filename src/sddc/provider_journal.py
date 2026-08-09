"""Durable, concurrency-safe journal for IncusOS provider flips.

Why this exists
---------------
``sddc incusos update`` and ``sddc incusos set-provider`` mutate a node's
``/os/1.0/system/provider`` config and then need to restore the previous
config (``update`` flips ``local`` → ``images`` for the download step,
``set-provider`` is just durable). A pure ``try/finally`` only works when
the Python process is alive: power loss, ``SIGKILL``, host reboot, or a
crash between the flip and the restore leaves the node permanently on
the wrong provider with no record of what to put back.

The journal makes that situation recoverable:

* Before any provider PUT we write a per-node journal file with the
  prior config (secrets redacted), the operation id, the holder ``pid``
  + ``hostname``, and a hash of the node's observed config at flip time.
* A ``flock``-based per-node lock prevents two concurrent ``set-provider``
  / ``update`` calls from racing on the same node.
* If the writer exits cleanly, it deletes the journal.
* If the writer dies, the next ``sddc incusos reconcile-provider`` (or
  ``status`` / ``verify``) detects the orphan journal and replays the
  restore (after validating the holder process is dead).

The module is intentionally pure (no Click, no IncusOS imports) so the
recovery state machine can be unit-tested in isolation.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import socket
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

# Field names that may carry credentials / cert material in a provider
# config and must never be persisted to disk in plaintext. Today's
# `images` and `local` configs have none of these, but the set is
# inherited by the future `operations-center` provider once it ships;
# defining the redaction surface up-front means we don't ship a plain
# token to disk on the day we add OC support.
SECRET_FIELDS = frozenset(
    {
        "token",
        "password",
        "secret",
        "client_cert",
        "client_key",
        "tls_key",
        "private_key",
        "api_key",
        "auth_token",
    }
)

JOURNAL_DIR_DEFAULT = Path.home() / ".config" / "sddc-cli" / "provider-journal"


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JournalEntry:
    operation_id: str
    hostname: str  # hostname of the *mgmt* host running sddc, not the IncusOS node
    pid: int
    created_at: float
    target: str  # the provider name we are flipping *to* (e.g. "images")
    prev_config_redacted: dict[str, Any]
    prev_config_hash: str  # sha256 over the unredacted prev_config JSON, canonical
    observed_node_config_hash: str  # sha256 of what the node reported just before flip

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> JournalEntry:
        data = json.loads(raw)
        return cls(**data)


# ---------------------------------------------------------------------------
# Hashing & redaction
# ---------------------------------------------------------------------------


def canonical_hash(obj: Any) -> str:
    """Stable sha256 of a JSON-serialisable object (sorted keys)."""
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def redact(config: dict[str, Any]) -> dict[str, Any]:
    """Strip known secret fields from a provider config payload.

    Recursive across nested dicts. List values are walked. Original
    object is *not* mutated.
    """

    def _walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: ("***REDACTED***" if k in SECRET_FIELDS else _walk(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [_walk(item) for item in value]
        return value

    walked = _walk(config)
    assert isinstance(walked, dict)
    return walked


# ---------------------------------------------------------------------------
# Filesystem helpers - atomic write, fixed permissions
# ---------------------------------------------------------------------------


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    # Idempotent re-chmod so a pre-existing dir created with the wrong
    # mode is fixed up. Only touches our own dir.
    try:
        os.chmod(path, 0o700)
    except OSError:
        # Best-effort; if we don't own the dir, tests will catch it.
        pass


def _atomic_write_0600(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` with mode 0600 via temp+rename."""
    _ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def journal_path(node_name: str, *, journal_dir: Path | None = None) -> Path:
    """Return the journal file path for a node hostname."""
    base = journal_dir or JOURNAL_DIR_DEFAULT
    # Sanitise: node names are well-controlled (config-defined) but
    # better safe than sorry against directory traversal.
    safe = node_name.replace("/", "_").replace("..", "_")
    return base / f"{safe}.json"


def lock_path(node_name: str, *, journal_dir: Path | None = None) -> Path:
    base = journal_dir or JOURNAL_DIR_DEFAULT
    safe = node_name.replace("/", "_").replace("..", "_")
    return base / f"{safe}.lock"


class ProviderLockBusy(RuntimeError):
    """Raised when a per-node provider lock is already held."""

    def __init__(self, node_name: str, holder: dict[str, Any] | None) -> None:
        self.node_name = node_name
        self.holder = holder
        if holder:
            super().__init__(
                f"provider operation already in progress on {node_name}: "
                f"holder pid={holder.get('pid')} on host={holder.get('hostname')} "
                f"(operation_id={holder.get('operation_id')}, "
                f"started {time.time() - holder.get('created_at', time.time()):.0f}s ago)"
            )
        else:
            super().__init__(f"provider operation already in progress on {node_name}")


def _process_alive(pid: int) -> bool:
    """Return True iff a process with ``pid`` is currently running.

    Note: cross-host liveness is not detectable; callers must additionally
    verify ``hostname`` matches before trusting the result.
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        return e.errno != errno.ESRCH
    return True


def _read_journal(path: Path) -> JournalEntry | None:
    if not path.exists():
        return None
    try:
        return JournalEntry.from_json(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError, TypeError, KeyError:
        # Corrupt journal - caller should treat as "broken, needs manual
        # cleanup" rather than silently overwriting.
        raise


def list_journals(*, journal_dir: Path | None = None) -> list[JournalEntry]:
    base = journal_dir or JOURNAL_DIR_DEFAULT
    if not base.exists():
        return []
    out = []
    for child in sorted(base.iterdir()):
        if child.suffix != ".json":
            continue
        try:
            entry = _read_journal(child)
            if entry is not None:
                out.append(entry)
        except Exception:
            # Corrupt entries surface in `reconcile-provider --strict`;
            # the listing path is best-effort.
            continue
    return out


@contextmanager
def acquire_provider_lock(
    node_name: str,
    *,
    journal_dir: Path | None = None,
    recover_stale: bool = False,
) -> Iterator[Path]:
    """Hold an exclusive per-node lock for a provider mutation.

    Raises :class:`ProviderLockBusy` if another live process holds the lock.
    With ``recover_stale=True`` the lock can be taken from an orphan
    journal whose holder pid is dead *and* whose recorded hostname matches
    the current host.
    """
    base = journal_dir or JOURNAL_DIR_DEFAULT
    _ensure_dir(base)
    lock_file = lock_path(node_name, journal_dir=journal_dir)

    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # Lock is held - read the journal to inform the caller.
            holder: dict[str, Any] | None = None
            try:
                entry = _read_journal(journal_path(node_name, journal_dir=journal_dir))
                if entry is not None:
                    holder = asdict(entry)
            except Exception:
                holder = None
            if recover_stale and holder is not None:
                same_host = holder.get("hostname") == socket.gethostname()
                pid_dead = not _process_alive(int(holder.get("pid") or 0))
                if same_host and pid_dead:
                    # Take it. The current flock holder is gone; flock'd
                    # FDs are released on process death so this should
                    # actually succeed on the next attempt - retry once.
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        raise ProviderLockBusy(node_name, holder) from exc
                else:
                    raise ProviderLockBusy(node_name, holder)
            else:
                raise ProviderLockBusy(node_name, holder)
        yield lock_file
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def write_entry(
    node_name: str,
    *,
    target: str,
    prev_config: dict[str, Any],
    observed_config: dict[str, Any],
    journal_dir: Path | None = None,
) -> JournalEntry:
    """Persist a journal entry for an in-progress flip.

    Caller must hold :func:`acquire_provider_lock` for ``node_name``.
    """
    entry = JournalEntry(
        operation_id=uuid.uuid4().hex,
        hostname=socket.gethostname(),
        pid=os.getpid(),
        created_at=time.time(),
        target=target,
        prev_config_redacted=redact(prev_config),
        prev_config_hash=canonical_hash(prev_config),
        observed_node_config_hash=canonical_hash(observed_config),
    )
    _atomic_write_0600(journal_path(node_name, journal_dir=journal_dir), entry.to_json())
    return entry


def clear_entry(node_name: str, *, journal_dir: Path | None = None) -> bool:
    """Remove the journal file for a node. Returns True if a file was removed."""
    p = journal_path(node_name, journal_dir=journal_dir)
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return False


def read_entry(node_name: str, *, journal_dir: Path | None = None) -> JournalEntry | None:
    return _read_journal(journal_path(node_name, journal_dir=journal_dir))
