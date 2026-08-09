"""Shared GPU lease broker: transient-unit acquire, flock fallback, and the
ACQUIRE-side drain fence (review iter-3 P1) that keeps a new holder off a card
whose previous tenant died with CUDA contexts still resident.

Every subprocess seam is injected, so the state machine runs with no systemd
and no GPU. A fake monotonic clock makes the drain timeout deterministic.
"""

from __future__ import annotations

from sddc.tools.gpu_broker import GpuBroker

_PRESENT = "/dev/null"  # exists, so the transient-unit path is taken
_ABSENT = "/nonexistent/gpu-lock-run"  # forces the flock fallback


class _Sudo:
    def __init__(self):
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args, stdin=None, timeout=60):
        self.calls.append(args)
        return 0, ""


class _Clock:
    """Monotonic clock that advances a fixed step on each read."""

    def __init__(self, step=10.0):
        self.t = 0.0
        self.step = step

    def __call__(self):
        v = self.t
        self.t += self.step
        return v


def _states(*seq):
    """A unit_state callable that returns each state in turn, holding the last."""
    box = {"i": 0}

    def _get(_unit):
        v = seq[min(box["i"], len(seq) - 1)]
        box["i"] += 1
        return v

    return _get


def _broker(**kw):
    defaults = dict(
        lock_file="/run/lock/amd-gpu.lock",
        lease_unit="sddc-test-gpu-lease",
        holder="scribe",
        gpu_lock_run=_PRESENT,
        sleep=lambda _s: None,
    )
    defaults.update(kw)
    return GpuBroker(**defaults)


def test_transient_acquire_success():
    sudo = _Sudo()
    # inactive at the pre-check, active once the flock unit wins.
    b = _broker(sudo=sudo, unit_state=_states("inactive", "active"))
    ok, desc = b.acquire()
    assert ok is True and desc == "scribe"
    assert any(c[0] == "systemd-run" for c in sudo.calls)


def test_transient_acquire_contended_reports_holder():
    sudo = _Sudo()
    # inactive at the pre-check, then the flock unit loses and goes failed.
    b = _broker(sudo=sudo, unit_state=_states("inactive", "failed"))
    ok, desc = b.acquire()
    assert ok is False and "another CUDA tenant" in desc
    assert ("systemctl", "reset-failed", "sddc-test-gpu-lease") in sudo.calls


def test_drain_fence_passes_when_card_idle():
    # No foreign compute procs: the fence returns immediately.
    b = _broker(unit_state=lambda _u: "active", compute_pids=lambda: [])
    ok, _ = b.acquire(drain_fence=True, drain_wait=60)
    assert ok is True


def test_drain_fence_waits_then_succeeds():
    seq = [["111"], ["111"], []]  # busy, busy, then drained
    calls = {"n": 0}

    def pids():
        v = seq[min(calls["n"], len(seq) - 1)]
        calls["n"] += 1
        return v

    b = _broker(unit_state=lambda _u: "active", compute_pids=pids, monotonic=_Clock(step=1.0))
    ok, _ = b.acquire(drain_fence=True, drain_wait=60)
    assert ok is True
    assert calls["n"] >= 3


def test_drain_fence_fails_closed_and_releases_when_card_never_drains():
    sudo = _Sudo()
    b = _broker(
        sudo=sudo,
        unit_state=lambda _u: "active",
        compute_pids=lambda: ["666", "777"],  # never drains
        monotonic=_Clock(step=100.0),  # blows past drain_wait on the first check
    )
    ok, desc = b.acquire(drain_fence=True, drain_wait=30)
    assert ok is False
    assert "did not drain" in desc and "666" in desc
    # The lease just taken must be released, not left held on a card we cannot use.
    assert ("systemctl", "stop", "sddc-test-gpu-lease") in sudo.calls


def test_flock_fallback_acquire_release_holder(tmp_path):
    lease = tmp_path / "gpu.lease"
    lease.write_text("")  # pre-create so _ensure_lease_file skips sudo
    b = _broker(gpu_lock_run=_ABSENT, lease_file=str(lease))
    ok, desc = b.acquire()
    assert ok is True and desc == "scribe"
    assert b.current_holder() == "scribe"
    b.release()
    assert b.current_holder() is None


def test_flock_fallback_refuses_when_foreign_holder(tmp_path):
    lease = tmp_path / "gpu.lease"
    lease.write_text("aidp")  # someone else holds it
    b = _broker(gpu_lock_run=_ABSENT, lease_file=str(lease), holder="scribe")
    ok, desc = b.acquire()
    assert ok is False and desc == "aidp"
