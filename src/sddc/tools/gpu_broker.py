"""Host-level GPU lease broker: a flock behind a systemd transient unit.

The box-wide GPU mutex on amd-gaming is the flock on ``/run/lock/amd-gpu.lock``,
held for as long as a transient systemd unit runs ``gpu-lock-run``. An flock
dies with its holder process, so a unit (not a CLI call) must own it. aidp and
meeting-scribe are mutually exclusive by holding the SAME lock file under
DIFFERENT unit names, so whichever wins the flock owns the GPU. Where
``gpu-lock-run`` is absent, a cooperative flock on a world-writable lease file
keeps the verb meaningful.

ACQUIRE-side drain fence (review iter-3 P1): winning the raw flock does NOT by
itself prove the GPU is free, because a prior holder that was SIGKILLed / OOM-ed
drops its flock instantly with CUDA contexts still resident. So
``acquire(drain_fence=True)`` additionally waits for nvidia-smi to report no
compute procs before returning success, and FAILS CLOSED (releasing the lease it
just took) if the card will not drain. That makes correctness independent of a
graceful release by the previous tenant.

The subprocess seams (``sudo``, ``compute_pids``, ``sleep``) are injectable so
the state machine is unit-tested without real systemd or a real GPU.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

_DEFAULT_GPU_LOCK_RUN = "/usr/local/bin/gpu-lock-run"


def _default_sudo(*args: str, stdin: str | None = None, timeout: int = 60) -> tuple[int, str]:
    p = subprocess.run(["sudo", *args], input=stdin, capture_output=True, text=True, check=False, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def _default_unit_state(unit: str) -> str:
    r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, check=False)
    return r.stdout.strip() or "unknown"


def _default_compute_pids() -> list[str]:
    """PIDs holding a GPU compute context (empty = GPU idle). The drain signal."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return []
    if r.returncode != 0:
        return []
    return [p.strip() for p in r.stdout.strip().splitlines() if p.strip()]


class GpuBroker:
    """Holder-aware GPU lease keyed on one lock file + one transient unit name."""

    def __init__(
        self,
        *,
        lock_file: str,
        lease_unit: str,
        holder: str,
        gpu_lock_run: str = _DEFAULT_GPU_LOCK_RUN,
        lease_file: str | os.PathLike[str] | None = None,
        sudo: Callable[..., tuple[int, str]] = _default_sudo,
        compute_pids: Callable[[], list[str]] = _default_compute_pids,
        unit_state: Callable[[str], str] = _default_unit_state,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.lock_file = lock_file
        self.lease_unit = lease_unit
        self.holder = holder
        self.gpu_lock_run = gpu_lock_run
        self.lease_file = Path(lease_file) if lease_file else None
        self._sudo = sudo
        self._compute_pids = compute_pids
        self._unit_state_fn = unit_state
        self._sleep = sleep
        self._monotonic = monotonic

    # --- public API --------------------------------------------------------

    def acquire(self, *, drain_fence: bool = False, drain_wait: int = 60) -> tuple[bool, str]:
        """Take the lease. Returns (ok, holder-or-reason). With drain_fence, the
        card must be idle (no foreign compute procs) before success; if it will
        not drain, the lease just taken is released and (False, reason) returned,
        so a caller never starts GPU work on a card with a dead tenant's contexts.
        """
        ok, desc = self._acquire_lock()
        if not ok:
            return ok, desc
        if drain_fence and not self._wait_drain(drain_wait):
            pids = self._compute_pids()
            self.release()
            return False, f"GPU did not drain within {drain_wait}s (foreign compute pids: {','.join(pids) or '?'})"
        return True, desc

    def release(self) -> None:
        if not self._lock_run_present():
            self._flock_release()
            return
        self._sudo("systemctl", "stop", self.lease_unit)
        self._sudo("systemctl", "reset-failed", self.lease_unit)

    def current_holder(self) -> str | None:
        if not self._lock_run_present():
            return self._flock_holder()
        return self.holder if self._unit_active() else None

    # --- transient-unit path ----------------------------------------------

    def _lock_run_present(self) -> bool:
        return Path(self.gpu_lock_run).exists()

    def _unit_state(self) -> str:
        return self._unit_state_fn(self.lease_unit)

    def _unit_active(self) -> bool:
        return self._unit_state() == "active"

    def _acquire_lock(self) -> tuple[bool, str]:
        if not self._lock_run_present():
            return self._flock_acquire()
        if self._unit_active():
            return True, self.holder
        rc, out = self._sudo(
            "systemd-run",
            "--unit",
            self.lease_unit,
            "--collect",
            "--service-type=exec",
            self.gpu_lock_run,
            "5",
            self.lock_file,
            "exec sleep infinity",
        )
        if rc != 0:
            return False, f"lease unit failed to start: {out[:120]}"
        # flock -w 5 inside the unit needs a moment to win or lose; poll briefly.
        for _ in range(12):
            self._sleep(0.5)
            state = self._unit_state()
            if state == "active":
                return True, self.holder
            if state in ("failed", "inactive"):
                self._sudo("systemctl", "reset-failed", self.lease_unit)
                return False, "the box GPU flock (another CUDA tenant holds it)"
        self._sudo("systemctl", "stop", self.lease_unit)
        return False, "lease unit did not settle"

    def _wait_drain(self, wait_seconds: int) -> bool:
        """True once no GPU compute procs remain, False if still busy at the
        deadline. Fail-closed: the caller aborts rather than share the card."""
        deadline = self._monotonic() + wait_seconds
        while True:
            if not self._compute_pids():
                return True
            if self._monotonic() >= deadline:
                return False
            self._sleep(5)

    # --- cooperative flock fallback (boxes without gpu-lock-run) -----------

    def _ensure_lease_file(self) -> None:
        if self.lease_file is None or self.lease_file.exists():
            return
        # /run is tmpfs and often root-owned; a world-writable lease file lets the
        # cooperative flock work per-call without sudo, re-created after boot.
        self._sudo("install", "-D", "-m", "0666", "/dev/null", str(self.lease_file))

    def _flock_acquire(self) -> tuple[bool, str]:
        import fcntl

        if self.lease_file is None:
            return True, self.holder  # no lock mechanism at all: best-effort free
        self._ensure_lease_file()
        try:
            fd = os.open(str(self.lease_file), os.O_RDWR)
        except OSError:
            return True, self.holder
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = os.read(fd, 256).decode(errors="replace").strip()
            if current and current != self.holder:
                return False, current
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, 0)
            os.write(fd, self.holder.encode())
            return True, self.holder
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _flock_release(self) -> None:
        import fcntl

        if self.lease_file is None or not self.lease_file.exists():
            return
        try:
            fd = os.open(str(self.lease_file), os.O_RDWR)
        except OSError:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = os.read(fd, 256).decode(errors="replace").strip()
            if current == self.holder:
                os.ftruncate(fd, 0)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _flock_holder(self) -> str | None:
        if self.lease_file is None or not self.lease_file.exists():
            return None
        try:
            val = self.lease_file.read_text().strip()
        except OSError:
            return None
        return val or None
