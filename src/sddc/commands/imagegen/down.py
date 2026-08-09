"""``sddc imagegen down`` - idempotent reconciler that converges to SHARED."""

from __future__ import annotations

import click

from sddc.commands.imagegen import _core as c
from sddc.commands.imagegen._group import imagegen


@imagegen.command("down")
def down() -> None:
    """Stop image-gen mode: scale SwarmUI to 0, release the GPU, restore shared."""
    t = c.read_truth()

    if t.mode == "shared" and t.phase == "done" and not t.replicas:
        click.secho("Already in shared mode (no-op).", fg="green")
        return

    # Scale the pod down and WAIT for full deletion before restoring vLLM: the
    # vLLM Deployment uses strategy Recreate because overlapping GPU tenants crash
    # on the single GB10 GPU.
    if c.deployment_exists():
        click.echo("Scaling SwarmUI to 0 and waiting for the pod to release the GPU ...")
        c.scale(0)
        c.wait_pod_deleted()

    # Restore vLLM + meeting-scribe. Idempotent: no-ops if already shared. This
    # also repairs the down-limbo (pod already at 0 but autosre not yet restored).
    click.echo("Restoring shared mode (vLLM + meeting-scribe) ...")
    rc, out = c.autosre("down", "--yes")
    if rc != 0:
        raise click.ClickException(f"`autosre dedicated down` failed: {out[:300]}")
    click.secho("imagegen down. Shared mode restored.", fg="green")
