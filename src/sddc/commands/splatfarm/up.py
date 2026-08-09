"""sddc splatfarm up - deploy the splatfarm pipeline pod via Helm."""

from __future__ import annotations

import click

from sddc.commands.splatfarm._core import (
    PROFILE_VALUES,
    SPLATFARM_NAMESPACE,
    deploy_splatfarm,
)
from sddc.commands.splatfarm._group import splatfarm


@splatfarm.command()
@click.option(
    "--profile",
    type=click.Choice(sorted(PROFILE_VALUES), case_sensitive=False),
    default="local",
    show_default=True,
    help="local = CPU/fake-stages (any node); cloud = amd-gaming / single-box "
    "cloud GPU (GPU + cloudflared); gb10 = offline aarch64 (GPU + LAN-direct).",
)
@click.option("--wait-timeout", default=300, show_default=True, type=int, help="Helm --wait timeout (s).")
@click.option(
    "--no-start",
    is_flag=True,
    default=False,
    help="Upgrade the release with replicas=0: pre-stages a template change (e.g. a "
    "hostPort move) while another mode owns the GPU and host ports; the next "
    "`sddc k3s mode splat` scales it up onto the new layout.",
)
def up(profile: str, wait_timeout: int, no_start: bool) -> None:
    """Deploy (or upgrade) the splatfarm pod.

    \b
    The profile selects the values overlay + GPU/LAN/cloudflared posture:
      --profile local  CPU base values, fake stages, deployable on any node to
                       exercise the control plane off-GPU (the Phase 0 path).
      --profile cloud  amd-gaming / single-box cloud GPU VM (the cloud rehearsal).
      --profile gb10   offline aarch64 GB10: GPU + LAN-direct, cloudflared OFF.

    Idempotent (helm upgrade --install). Run `sddc k3s preflight --profile <p>`
    and `sddc k3s install --profile <p>` first on a fresh node.
    """
    deploy_splatfarm(profile, wait_timeout, extra_args=["--set", "replicas=0"] if no_start else None)
    click.secho(
        f"\nsplatfarm up ({profile}). Check: sddc splatfarm status  (ns {SPLATFARM_NAMESPACE})",
        fg="green",
    )
