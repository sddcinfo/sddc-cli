"""Failure-atomic scribe-mode transaction (linux-server GPU arbitration).

`on` records the pre-transition tenant state to a durable journal BEFORE the
first mutation, then pauses aidp (only if it was live), takes the box GPU lease
with an acquire-side drain fence, brings the scribe backends up, and functionally
probes them. Any failure rolls back to the recorded state by default. `off`
restores ONLY the tenants that were active before `on` (per the journal), never
an unconditional aidp resume. `ensure` reconciles from the journal at boot.

Every side effect is an injected callable (see ModeOps), so the ordering and
rollback are unit-tested against fakes (the GPU, kubectl, and systemd calls are
all stubbed). The real implementations are built by default_ops().
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

NAMESPACE = "meeting-scribe"
SCRIBE_DEPLOYS = ("scribe-asr", "scribe-translate")
# /v1/models liveness for the pinned linux-server ClusterIPs (deploy/linux-server
# manifest); keep in sync with gpu.py's _LINUX_SERVER_ENGINES.
MODEL_URLS = {
    "scribe-asr": "http://10.43.200.3:8003/v1/models",
    "scribe-translate": "http://10.43.200.11:8011/v1/models",
}
# scribe holds the SAME flock file as aidp under its own unit name, so whichever
# wins owns the GPU (mutual exclusion). See tools.gpu_broker.
LEASE_UNIT = "sddc-scribe-gpu-lease"
LOCK_FILE = "/run/lock/amd-gpu.lock"
HOLDER = "scribe"

_JOURNAL_DIR = Path(os.environ.get("SDDC_SCRIBE_MODE_DIR", "/var/lib/sddc/scribe-mode"))
_JOURNAL = _JOURNAL_DIR / "txn.json"

PHASE_STARTING = "starting"
PHASE_SCRIBE = "scribe"
PHASE_OFF = "off"
PHASE_ROLLED_BACK = "rolled-back"


class ScribeModeError(RuntimeError):
    """A scribe-mode transition failed (after rollback, unless --keep-failed)."""


@dataclass
class ModeOps:
    """Injected side effects. Real defaults from default_ops(); tests pass fakes."""

    acquire_lease: Callable[[], tuple[bool, str]]
    release_lease: Callable[[], None]
    lease_holder: Callable[[], str | None]
    aidp_active: Callable[[], bool]
    aidp_pause: Callable[[], None]
    aidp_resume: Callable[[], None]
    scale_scribe: Callable[[int], tuple[bool, str]]
    scribe_replicas: Callable[[], dict[str, int]]
    probe_models: Callable[[], tuple[bool, str]]
    now: Callable[[], float] = time.time
    log: Callable[[str], None] = lambda _m: None


class Journal:
    """Durable transition record. Written phase-first so a crash mid-switch is
    recoverable (never a silent disagreement between marker and reality)."""

    def __init__(self, path: Path = _JOURNAL) -> None:
        self.path = path

    def read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return {}

    def write(self, phase: str, *, aidp_was_active: bool, now: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"phase": phase, "aidp_was_active": aidp_was_active, "ts": now}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, self.path)

    def set_phase(self, phase: str) -> None:
        cur = self.read()
        self.write(phase, aidp_was_active=bool(cur.get("aidp_was_active")), now=cur.get("ts", 0.0))


def _rollback(ops: ModeOps, aidp_was_active: bool, journal: Journal) -> None:
    ops.log("rolling back to pre-transition state")
    ops.scale_scribe(0)
    ops.release_lease()
    if aidp_was_active:
        ops.aidp_resume()
    journal.set_phase(PHASE_ROLLED_BACK)


def turn_on(ops: ModeOps, journal: Journal, *, keep_failed: bool = False) -> None:
    """Make scribe the sole GPU tenant, failure-atomic. Idempotent when already
    on. The drain-fence wait is bound into ops.acquire_lease (see default_ops)."""
    aidp_was_active = ops.aidp_active()
    # Journal FIRST, before any mutation, so a crash is recoverable.
    journal.write(PHASE_STARTING, aidp_was_active=aidp_was_active, now=ops.now())

    if aidp_was_active:
        ops.log("pausing aidp GPU tier")
        ops.aidp_pause()

    ops.log("acquiring GPU lease (drain-fenced)")
    ok, holder = ops.acquire_lease()
    if not ok:
        if not keep_failed:
            _rollback(ops, aidp_was_active, journal)
        raise ScribeModeError(f"could not take the GPU lease: {holder}")

    ops.log("scaling scribe backends up")
    ok, detail = ops.scale_scribe(1)
    if not ok:
        if not keep_failed:
            _rollback(ops, aidp_was_active, journal)
        raise ScribeModeError(f"scaling scribe backends failed: {detail}")

    ops.log("probing scribe /v1/models")
    ok, detail = ops.probe_models()
    if not ok:
        if not keep_failed:
            _rollback(ops, aidp_was_active, journal)
        raise ScribeModeError(f"scribe backends did not come up: {detail}")

    # Mode marker LAST: journal-first, services, then the committed marker.
    journal.write(PHASE_SCRIBE, aidp_was_active=aidp_was_active, now=ops.now())
    ops.log("scribe mode active")


def turn_off(ops: ModeOps, journal: Journal) -> None:
    """Release scribe's GPU ownership, restoring ONLY tenants active before `on`."""
    snap = journal.read()
    ops.log("scaling scribe backends down")
    ops.scale_scribe(0)
    ops.release_lease()
    if snap.get("aidp_was_active"):
        ops.log("restoring aidp (it was active before scribe mode)")
        ops.aidp_resume()
    journal.write(PHASE_OFF, aidp_was_active=False, now=ops.now())
    ops.log("scribe mode off")


def ensure(ops: ModeOps, journal: Journal) -> None:
    """Boot reconciler: converge to the journalled target. With no journal a
    scribe-primary box defaults to scribe; an explicit `off` is the only way to
    hand the GPU back to another tenant."""
    snap = journal.read()
    if snap.get("phase") == PHASE_OFF:
        ops.log("journal says off; leaving the GPU to its current tenant")
        return
    turn_on(ops, journal)


def status(ops: ModeOps, journal: Journal) -> dict:
    holder = ops.lease_holder()
    replicas = ops.scribe_replicas()
    models_ok, models_detail = ops.probe_models()
    snap = journal.read()
    return {
        "lease_holder": holder,
        "scribe_owns_gpu": holder == HOLDER,
        "replicas": replicas,
        "models_ok": models_ok,
        "models_detail": models_detail,
        "journal_phase": snap.get("phase"),
        "aidp_was_active": snap.get("aidp_was_active"),
    }


def preflight(ops: ModeOps) -> list[str]:
    """Warn-only readiness notes (never a phantom nft/DNAT scan: the svclb port
    hijack is prevented at k3s config, not repaired here). Reports whether the
    GPU lease is free and whether the scribe backends already answer."""
    notes: list[str] = []
    holder = ops.lease_holder()
    if holder and holder != HOLDER:
        notes.append(f"GPU lease currently held by {holder}; `on` will pause it first")
    ok, detail = ops.probe_models()
    if not ok:
        notes.append(f"scribe backends not answering yet: {detail}")
    return notes


# --- real implementations --------------------------------------------------


def _probe_models_default() -> tuple[bool, str]:
    for name, url in MODEL_URLS.items():
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 (fixed ClusterIP)
                if resp.status != 200:
                    return False, f"{name} HTTP {resp.status}"
        except (urllib.error.URLError, OSError) as exc:
            return False, f"{name}: {str(exc)[:80]}"
    return True, "asr+translate /v1/models ok"


def _scale_scribe_default(replicas: int) -> tuple[bool, str]:
    from sddc.tools.kubectl import kubectl_cmd

    ok, _out, err = kubectl_cmd(["scale", "deploy", *SCRIBE_DEPLOYS, "-n", NAMESPACE, f"--replicas={replicas}"])
    return ok, ("" if ok else err.strip()[:160])


def _scribe_replicas_default() -> dict[str, int]:
    from sddc.tools.kubectl import kubectl_json

    ok, data, _err = kubectl_json(["get", "deploy", "-n", NAMESPACE])
    out: dict[str, int] = {}
    if not ok or not isinstance(data, dict):
        return out
    for item in data.get("items", []):
        name = item.get("metadata", {}).get("name", "")
        if name in SCRIBE_DEPLOYS:
            out[name] = int(item.get("status", {}).get("readyReplicas", 0) or 0)
    return out


def default_ops(*, drain_wait: int = 60, log: Callable[[str], None] = lambda _m: None) -> ModeOps:
    from sddc.commands.aidp import _core as aidp_core
    from sddc.tools.gpu_broker import GpuBroker

    broker = GpuBroker(lock_file=LOCK_FILE, lease_unit=LEASE_UNIT, holder=HOLDER)

    def _aidp_active() -> bool:
        try:
            return aidp_core.marker_present() or any(
                aidp_core.deployment_spec_replicas(d) > 0 for d in aidp_core.gpu_deployment_names()
            )
        except Exception:
            return False

    def _aidp_pause() -> None:
        from sddc.commands.aidp.gpu import pause_flow

        pause_flow()

    def _aidp_resume() -> None:
        from sddc.commands.aidp.gpu import resume_flow

        resume_flow()

    return ModeOps(
        acquire_lease=lambda: broker.acquire(drain_fence=True, drain_wait=drain_wait),
        release_lease=broker.release,
        lease_holder=broker.current_holder,
        aidp_active=_aidp_active,
        aidp_pause=_aidp_pause,
        aidp_resume=_aidp_resume,
        scale_scribe=_scale_scribe_default,
        scribe_replicas=_scribe_replicas_default,
        probe_models=_probe_models_default,
        log=log,
    )
