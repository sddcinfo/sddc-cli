"""sddc aidp gpu pause|resume - park/restore the aidp GPU tier behind the broker.

The amd-gaming box shares one RTX 3080 Ti between the aidp GPU tenants (Milvus,
the embedding vLLM, GPU CronWorkflows) and splatfarm. `pause` yields the GPU
(suspend GPU cron, stop their running workflows, scale the GPU deployments to 0,
wait for the pods + CUDA contexts to drain, drop the marker, release the lease).
`resume` reclaims it (acquire the lease, VRAM-gate, set the marker, restore the
recorded replicas, unsuspend cron), rolling back to the paused state on any
partial failure so the box is never left half-up. Both are idempotent.
"""

from __future__ import annotations

import time

import click

from sddc.commands.aidp import _core
from sddc.commands.aidp._group import aidp
from sddc.output import SddcError

_DRAIN_TIMEOUT_S = 180
_DRAIN_POLL_S = 5


def _echo_step(label: str, ok: bool, detail: str = "") -> None:
    if ok:
        click.secho(f"  {label}: OK", fg="green")
    else:
        click.secho(f"  {label}: FAIL {detail}".rstrip(), fg="yellow")


def _all_gpu_deploys_zero(gpu: list[str]) -> bool:
    return all(_core.deployment_spec_replicas(d) == 0 for d in gpu)


def _wait_gpu_drained(soft: bool) -> None:
    """Wait until the GPU pods are gone AND nvidia-smi shows no compute contexts.

    Raises on timeout (non-soft) so pause never claims success with the GPU still
    busy; a soft caller (boot) logs a warning and proceeds.
    """
    deadline = time.monotonic() + _DRAIN_TIMEOUT_S
    while True:
        pods = _core.gpu_pod_names()
        pids = _core.gpu_compute_pids()
        if not pods and not pids:
            click.secho("  GPU drained (no pods, no compute contexts).", fg="green")
            return
        if time.monotonic() >= deadline:
            msg = (
                f"GPU did not drain within {_DRAIN_TIMEOUT_S}s "
                f"({len(pods)} pod(s), {len(pids)} compute context(s) left)"
            )
            if soft:
                click.secho(f"  {msg}; proceeding (soft).", fg="yellow")
                return
            raise SddcError(msg + ". Investigate stuck pods / CUDA processes, then retry.")
        click.echo(f"  waiting for GPU drain ({len(pods)} pod(s), {len(pids)} compute context(s)) ...")
        time.sleep(_DRAIN_POLL_S)


def pause_flow(soft: bool = False) -> None:
    """Park the aidp GPU tier. Idempotent when already paused."""
    gpu = _core.gpu_deployment_names()
    if not _core.marker_present() and _all_gpu_deploys_zero(gpu):
        click.echo("aidp GPU tier already paused.")
        # Ensure the lease is not left held from a crashed resume.
        _core.broker_release()
        return

    click.secho("Pausing aidp GPU tier ...", bold=True)
    # (a) suspend GPU CronWorkflows + stop any Running Workflows they spawned.
    for cron in _core.gpu_cronworkflow_names():
        ok, detail = _core.set_cronworkflow_suspend(cron, True)
        _echo_step(f"suspend cronworkflow/{cron}", ok, detail)
    for wf in _core.running_gpu_workflow_names():
        ok, detail = _core.stop_workflow(wf)
        _echo_step(f"stop workflow/{wf}", ok, detail)

    # (b) record current replicas (never overwrite a good value with 0) + scale to 0.
    for d in gpu:
        cur = _core.deployment_spec_replicas(d)
        if cur > 0:
            _core.annotate_pre_pause_replicas(d, cur)
        ok, detail = _core.scale_deployment(d, 0)
        _echo_step(f"scale deploy/{d} -> 0", ok, detail)

    # (c) wait for pods gone + GPU compute drained.
    _wait_gpu_drained(soft)

    # (d) drop the marker, then (e) release the broker lease.
    mok, mdetail = _core.clear_marker()
    _echo_step("clear /run/aidp/active marker", mok, mdetail)
    _core.broker_release()
    _echo_step("release GPU broker lease", True)
    click.secho("aidp GPU tier paused (production capture stopped).", fg="green")


def resume_flow() -> None:
    """Reclaim the aidp GPU tier. Idempotent when already resumed; rolls back on failure."""
    gpu = _core.gpu_deployment_names()
    if _core.marker_present() and gpu and all(_core.deployment_spec_replicas(d) > 0 for d in gpu):
        click.echo("aidp GPU tier already resumed.")
        return

    click.secho("Resuming aidp GPU tier ...", bold=True)
    # (a) refuse to preempt splat, then acquire the box GPU lease (lease FIRST).
    if _core.splat_trainer_running():
        raise SddcError(
            "splatfarm trainer pods are Running (splat owns the GPU); refusing to start the aidp GPU tier. "
            "Stop splat first, then retry `sddc aidp gpu resume`."
        )
    ok, holder = _core.broker_acquire()
    if not ok:
        raise SddcError(
            f"GPU broker lease is held by {holder}; aidp will not preempt it. "
            "Release it (or stop that workload) before resuming."
        )

    try:
        # (b) VRAM gate.
        free = _core.vram_free_mib()
        if free is not None and free < _core.VRAM_FLOOR_MIB:
            raise SddcError(
                f"only {free} MiB VRAM free (need >= {_core.VRAM_FLOOR_MIB} MiB); "
                "the embedding model would OOM. Free the GPU, then retry."
            )
        # (c) set the marker (marker AFTER lease).
        mok, mdetail = _core.set_marker()
        if not mok:
            raise SddcError(f"could not set the /run/aidp/active marker: {mdetail}")
        _echo_step("set /run/aidp/active marker", True)
        # (d) restore each GPU Deployment to its recorded replicas (default 1) (scale AFTER marker).
        for d in gpu:
            want = _core.read_pre_pause_replicas(d)
            want = want if (want and want > 0) else 1
            ok2, detail = _core.scale_deployment(d, want)
            if not ok2:
                raise SddcError(f"scale deploy/{d} -> {want} failed: {detail}")
            _echo_step(f"scale deploy/{d} -> {want}", True, detail)
        # (e) unsuspend the GPU CronWorkflows.
        for cron in _core.gpu_cronworkflow_names():
            ok3, detail = _core.set_cronworkflow_suspend(cron, False)
            _echo_step(f"unsuspend cronworkflow/{cron}", ok3, detail)
    except Exception as exc:
        # Roll back to the paused state rather than leaving the tier half-up.
        click.secho(f"resume failed ({exc}); rolling back to paused ...", fg="red")
        for d in gpu:
            _core.scale_deployment(d, 0)
        _core.clear_marker()
        _core.broker_release()
        raise
    click.secho("aidp GPU tier resumed.", fg="green")


@aidp.group("gpu")
def gpu() -> None:
    """Pause/resume the aidp GPU tier (box GPU broker gated)."""


@gpu.command("pause")
def gpu_pause() -> None:
    """Park the GPU tier: suspend cron, scale GPU deployments to 0, drain, release the lease."""
    pause_flow()


@gpu.command("resume")
def gpu_resume() -> None:
    """Reclaim the GPU tier: acquire the lease, VRAM-gate, set the marker, restore replicas."""
    resume_flow()
