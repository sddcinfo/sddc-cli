"""``sddc imagegen up`` - idempotent reconciler that converges to RUNNING.

``--flavor`` selects which image the imagegen Deployment runs (comfyui base or
the photo upscale/detail flavor). Bringing up a flavor that differs from the
deployed one, or whose expected build identity does not match the running pod,
swaps the image transactionally: capture the helm revision, scale to 0, upgrade,
scale back, verify, and roll back on any failure.
"""

from __future__ import annotations

import click

from sddc.commands.imagegen import _core as c
from sddc.commands.imagegen._group import imagegen


def _ensure_deployed() -> None:
    """Deploy the chart at replicas 0 only if the Deployment is absent.

    Never re-run helm when it already exists: the install pins replicas=0 via
    --set, which would scale a running SwarmUI pod back down mid-reconcile."""
    if c.deployment_exists():
        return
    from sddc.commands.k3s.deploy import _deploy_imagegen

    _deploy_imagegen(wait_timeout=120)


def _rollback(reason: str) -> None:
    """Restore shared mode after a failed bring-up (scale pod down + release GPU
    before restoring vLLM, so a Recreate vLLM never overlaps a live SwarmUI pod)."""
    click.secho(f"Rolling back to shared mode: {reason}", fg="yellow")
    if c.deployment_exists():
        c.scale(0)
        c.wait_pod_deleted()
    c.autosre("down", "--yes")


def _swap_needed(target: c.FlavorTarget) -> bool:
    """True when the Deployment must be swapped onto ``target``.

    A swap is due when the deployed image differs from the requested flavor, or a
    running pod's imageID does not match the flavor's expected build identity (the
    second-build case: same repository, new source tag). Nothing deployed yet is
    not a swap: the initial deploy sets the image."""
    repo, tag = c.deployed_image()
    if repo is None:
        return False
    if (repo, tag) != (target.repository, target.tag):
        return True
    if target.expected_image_id is not None:
        pod_id = c.pod_image_id()
        if pod_id is not None and not c.image_ids_match(pod_id, target.expected_image_id):
            return True
    return False


def _verify_pod_image(target: c.FlavorTarget) -> None:
    """Raise when the running pod's imageID does not match the flavor expectation.

    No-op when the flavor carries no expected id (comfyui, or photo with IDENTITY
    absent)."""
    if target.expected_image_id is None:
        return
    pod_id = c.pod_image_id()
    if not c.image_ids_match(pod_id, target.expected_image_id):
        raise click.ClickException(f"pod imageID {pod_id} does not match expected {target.expected_image_id}")


def _swap_flavor(target: c.FlavorTarget) -> None:
    """Transactionally swap the Deployment onto ``target`` (GPU already vacated).

    Capture the helm revision + replica count, scale to 0 and wait for the pod to
    release the GPU, helm-upgrade the image, scale back, wait Ready, verify the
    pod imageID. On ANY failure, roll the release back to the captured revision,
    restore the prior replica count, and raise."""
    prior_rev = c.helm_revision()
    prior_replicas = c._deploy_replicas() or 0
    click.echo(f"Swapping imagegen image -> {target.repository}:{target.tag} ...")
    try:
        if c.deployment_exists():
            c.scale(0)
            c.wait_pod_deleted()
        ok, detail = c.helm_set_flavor_image(target.repository, target.tag)
        if not ok:
            raise click.ClickException(f"helm upgrade to {target.repository}:{target.tag} failed: {detail[:300]}")
        c.scale(1)
        click.echo("Waiting for the swapped SwarmUI pod to become Ready ...")
        if not c.wait_ready():
            raise click.ClickException("swapped SwarmUI pod never became Ready")
        _verify_pod_image(target)
    except Exception as e:
        click.secho(f"Swap failed ({e}); rolling the imagegen release back.", fg="yellow")
        if prior_rev is not None:
            c.helm_rollback(prior_rev)
        try:
            c.scale(prior_replicas)
        except click.ClickException:
            pass
        raise


def _start_pod(target: c.FlavorTarget) -> None:
    """GPU is vacated. Converge the Deployment onto ``target`` and reach Ready.

    Swap transactionally when the flavor / imageID differs; otherwise scale to 1
    and wait (the existing fast path, identical for comfyui)."""
    _ensure_deployed()
    if _swap_needed(target):
        _swap_flavor(target)
        return
    c.scale(1)
    click.echo("Waiting for SwarmUI to become Ready (first start installs ComfyUI; this can take minutes) ...")
    if not c.wait_ready():
        raise click.ClickException("SwarmUI pod never became Ready")
    _verify_pod_image(target)


def _bring_up_from_shared(target: c.FlavorTarget) -> None:
    """Precondition: latch is shared/done. Vacate the GPU, then start the target
    flavor, rolling back to shared on any failure."""
    _ensure_deployed()

    rc, out = c.autosre("imagegen-up", "--yes")
    if rc != 0:
        # up_imagegen may have scaled scribe/vLLM partway down; restore shared.
        _rollback(f"`autosre dedicated imagegen-up` failed: {out[:300]}")
        raise click.ClickException("GPU vacate failed; restored shared mode.")

    try:
        _start_pod(target)
    except click.ClickException as e:
        _rollback(f"SwarmUI start failed: {e.message}")
        raise click.ClickException("SwarmUI failed to start; restored shared mode.")
    c.print_access()


@imagegen.command("up")
@click.option(
    "--restart",
    is_flag=True,
    help="Tear the session down (scale to 0, release GPU) and reacquire from scratch.",
)
@click.option(
    "--flavor",
    type=click.Choice(list(c.FLAVORS)),
    default="comfyui",
    show_default=True,
    help="Which imagegen image to run: comfyui (base) or photo (upscale/detail).",
)
@click.option(
    "--expect-image-id",
    default=None,
    help="Override the expected pod imageID (config digest) the photo flavor "
    "verifies against; bypasses the IDENTITY file.",
)
def up(restart: bool, flavor: str, expect_image_id: str | None) -> None:
    """Bring up image-gen mode (vacate the GPU, start the chosen flavor). Idempotent."""
    target = c.resolve_flavor(flavor, expect_image_id)
    t = c.read_truth()

    if restart:
        click.echo("Restart requested: tearing down the current session first.")
        if c.deployment_exists():
            c.scale(0)
            c.wait_pod_deleted()
        c.autosre("down", "--yes")
        _bring_up_from_shared(target)
        return

    if t.healthy:
        if _swap_needed(target):
            click.echo(f"Running a different flavor than requested ({flavor}); swapping ...")
            _swap_flavor(target)
            c.print_access()
            return
        click.secho("imagegen already running and healthy (no-op).", fg="green")
        c.print_access()
        return

    # A crashed autosre vacate (ig-up:*): finish it, then re-read.
    if t.phase.startswith("ig-up:"):
        click.echo("Resuming an interrupted GPU vacate ...")
        c.autosre("reconcile")
        t = c.read_truth()

    # Limbo: GPU already vacated (mode=imagegen) but the pod is missing/not Ready.
    # Repair WITHOUT calling `autosre dedicated down` - the GPU is already free, so
    # there is no overlap and no need to restore vLLM. Just (re)start SwarmUI on the
    # requested flavor.
    if t.gpu_vacated and not t.healthy:
        click.echo("GPU already vacated; (re)starting the SwarmUI pod ...")
        try:
            _start_pod(target)
        except click.ClickException:
            raise click.ClickException(
                "SwarmUI failed to start. GPU stays vacated (latch=imagegen); "
                "rerun `sddc imagegen up` to retry, or `sddc imagegen down` to restore shared."
            )
        c.print_access()
        return

    # Coding mode: no imagegen pod exists, so reaching shared first is safe.
    if t.mode == "dedicated":
        click.echo("Currently in coding (dedicated) mode; restoring shared baseline first ...")
        c.autosre("down", "--yes")
        t = c.read_truth()

    if t.mode == "shared" and t.phase == "done":
        _bring_up_from_shared(target)
        return

    raise click.ClickException(
        f"Unexpected autosre state (mode={t.mode}, phase={t.phase}); "
        "run `autosre dedicated status` and resolve it before retrying."
    )
