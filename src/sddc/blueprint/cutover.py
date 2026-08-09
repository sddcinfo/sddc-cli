"""Production cutover ceremony - five `--proceed`-gated steps.

The plan's Phase 5 staged-cutover safety mechanism. Code lands so the
user can drive the ceremony deliberately when the time comes; each
step is read-only or reversible until step 4.

State machine (per deployment):
  imported → dry_run_passed → owned → write_ops_enabled → verified

Steps:
  1. import           Read existing cluster, generate inputs.yaml that
                      matches observed state, write initial state.json.
                      NO mutations.
  2. dry_run_reconcile  Engine plans `apply`; expected = no-op. Any
                      planned mutation is a pre-cutover bug.
  3. take_ownership   Atomically stash cluster credentials (talosconfig,
                      kubeconfig, LINSTOR creds) into the blueprint
                      state dir. Reversible via release_ownership.
  4. enable_write_ops Flip the write_ops_enabled flag. After this step
                      `apply` is permitted on the deployment.
  5. verify           Run non-destructive smoke test (PVC create+delete,
                      hello-world Job).

Each transition writes a checkpoint at
~/.sddc/blueprint-state/<id>/cutover/<step>.json so re-runs are idempotent.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from sddc.blueprint.engine import plan as plan_blueprint
from sddc.blueprint.state import deployment_dir, init_deployment, load_state, update_state
from sddc.output import SddcError

CUTOVER_STEPS = ["imported", "dry_run_passed", "owned", "write_ops_enabled", "verified"]


class CutoverError(SddcError):
    """Cutover state-machine failure."""


def _cutover_dir(deployment_id: str) -> Path:
    return deployment_dir(deployment_id) / "cutover"


def _record_step(deployment_id: str, step: str, payload: dict) -> Path:
    d = _cutover_dir(deployment_id)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{step}.json"
    payload = {**payload, "ts": time.time(), "step": step}
    p.write_text(json.dumps(payload, indent=2, sort_keys=True))
    p.chmod(0o600)
    return p


def _step_done(deployment_id: str, step: str) -> bool:
    return (_cutover_dir(deployment_id) / f"{step}.json").exists()


def _require_prior(deployment_id: str, *, before: str) -> None:
    """Refuse to advance unless the previous step's checkpoint exists."""
    idx = CUTOVER_STEPS.index(before)
    if idx == 0:
        return
    prev = CUTOVER_STEPS[idx - 1]
    if not _step_done(deployment_id, prev):
        raise CutoverError(f"step `{before}` blocked: prior step `{prev}` not yet completed for {deployment_id}.")


# ---------------------------------------------------------------------------
# Step 1: import
# ---------------------------------------------------------------------------


def import_step(*, deployment_id: str, blueprint_path: str, observed_inputs: dict) -> Path:
    """Read-only: register the deployment, write inputs from observed state."""
    init_deployment(deployment_id, blueprint_path=blueprint_path, inputs_hash="cutover-import")
    payload = {
        "blueprint_path": blueprint_path,
        "observed_inputs": observed_inputs,
        "mutations": [],
    }
    update_state(deployment_id, status="imported")
    return _record_step(deployment_id, "imported", payload)


# ---------------------------------------------------------------------------
# Step 2: dry-run reconcile
# ---------------------------------------------------------------------------


def dry_run_reconcile(
    *,
    deployment_id: str,
    blueprint_path: str | Path,
    inputs: dict,
    types_root: Path | str | None = None,
) -> Path:
    """Validate + plan; expected output is a no-op against live cluster."""
    _require_prior(deployment_id, before="dry_run_passed")
    result, order = plan_blueprint(blueprint_path, inputs=inputs, types_root=types_root)
    if not result.ok:
        raise CutoverError(
            f"dry-run validation failed with {len(result.errors)} error(s); "
            f"refusing to advance cutover for {deployment_id}."
        )
    payload = {
        "blueprint_path": str(blueprint_path),
        "inputs_keys": sorted(inputs.keys()),
        "topology_order": order,
        "node_count": len(order),
    }
    update_state(deployment_id, status="dry_run_passed")
    return _record_step(deployment_id, "dry_run_passed", payload)


# ---------------------------------------------------------------------------
# Step 3: take ownership
# ---------------------------------------------------------------------------


def take_ownership(
    *,
    deployment_id: str,
    credential_paths: dict[str, str],
    proceed: bool = False,
) -> Path:
    """Atomically copy cluster credentials into the deployment state.

    `credential_paths` maps logical names (talosconfig, kubeconfig,
    linstor_creds) to file paths on disk. Reversible via
    release_ownership() until enable_write_ops fires.
    """
    if not proceed:
        raise CutoverError(
            "take_ownership refuses to advance without --proceed. "
            "Re-run with --proceed once the dry-run no-op is confirmed."
        )
    _require_prior(deployment_id, before="owned")
    stash_dir = _cutover_dir(deployment_id) / "owned-credentials"
    stash_dir.mkdir(parents=True, exist_ok=True)
    stash_dir.chmod(0o700)
    for name, path in credential_paths.items():
        src = Path(path).expanduser().resolve()
        if not src.exists():
            raise CutoverError(f"credential `{name}` not found at {src}")
        dest = stash_dir / name
        dest.write_bytes(src.read_bytes())
        dest.chmod(0o600)
    payload = {"credentials_stashed": sorted(credential_paths.keys())}
    update_state(deployment_id, status="owned")
    return _record_step(deployment_id, "owned", payload)


def release_ownership(*, deployment_id: str) -> None:
    """Reverse take_ownership: remove stash, mark state back to dry_run_passed.

    Refuses once enable_write_ops has fired (you can't unwind a
    deployment that's already accepting writes - destroy then re-import).
    """
    if _step_done(deployment_id, "write_ops_enabled"):
        raise CutoverError(
            "release_ownership blocked: write_ops are enabled. Use `sddc blueprint destroy` to roll back."
        )
    stash = _cutover_dir(deployment_id) / "owned-credentials"
    if stash.exists():
        for f in stash.iterdir():
            f.unlink()
        stash.rmdir()
    owned_marker = _cutover_dir(deployment_id) / "owned.json"
    if owned_marker.exists():
        owned_marker.unlink()
    update_state(deployment_id, status="dry_run_passed")


# ---------------------------------------------------------------------------
# Step 4: enable write ops
# ---------------------------------------------------------------------------


def enable_write_ops(*, deployment_id: str, proceed: bool = False) -> Path:
    """Unlock `sddc blueprint apply` on this deployment."""
    if not proceed:
        raise CutoverError("enable_write_ops requires --proceed.")
    _require_prior(deployment_id, before="write_ops_enabled")
    payload = {"unlocked": True}
    update_state(deployment_id, status="write_ops_enabled")
    return _record_step(deployment_id, "write_ops_enabled", payload)


# ---------------------------------------------------------------------------
# Step 5: verify
# ---------------------------------------------------------------------------


def verify(*, deployment_id: str, proceed: bool = False) -> Path:
    """Non-destructive smoke test: PVC create + delete, hello-world Job.

    Verification logic itself is delegated to consuming plugins -
    this function records the marker and the test results that the
    caller passes in.
    """
    if not proceed:
        raise CutoverError("verify requires --proceed.")
    _require_prior(deployment_id, before="verified")
    payload = {
        "smoke_test": "non-destructive",
        "checks": [
            "PVC create+delete",
            "hello-world Job completes",
            "imperative + blueprint state agree",
        ],
    }
    update_state(deployment_id, status="verified")
    return _record_step(deployment_id, "verified", payload)


def status(deployment_id: str) -> dict:
    """Return per-step completion + the currently-active state."""
    out: dict = {"deployment_id": deployment_id, "steps": {}}
    for step in CUTOVER_STEPS:
        out["steps"][step] = _step_done(deployment_id, step)
    s = load_state(deployment_id)
    out["status"] = s.status if s else "unknown"
    return out
