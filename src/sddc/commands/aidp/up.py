"""sddc aidp up - scale the aidp CPU tier to 1, then resume the GPU tier."""

from __future__ import annotations

import click

from sddc.commands.aidp import _core
from sddc.commands.aidp._group import aidp
from sddc.commands.aidp.gpu import resume_flow
from sddc.output import SddcError


@aidp.command("up")
@click.option("--no-gpu", is_flag=True, help="Bring up only the CPU tier; leave the GPU tier parked.")
@click.option(
    "--boot",
    is_flag=True,
    help="Boot-unit entry: like --no-gpu, but softer logging while the cluster is still settling.",
)
def up(no_gpu: bool, boot: bool) -> None:
    """Bring aidp up: scale every non-GPU Deployment to 1, then (unless parked) resume the GPU tier.

    \b
    --no-gpu  CPU services only (MinIO, Postgres, ES, Trino, Lakekeeper, Argo, UI,
              MCP); the GPU tier stays parked until `sddc aidp gpu resume`.
    --boot    The sddc-aidp-boot.service entry: same as --no-gpu, but a missing
              chart or a not-yet-ready Deployment logs a warning instead of
              failing (the boot unit runs while k3s is still converging).
    """
    soft = boot
    click.secho("Scaling aidp CPU tier to 1 ...", bold=True)
    names = _core.nongpu_deployment_names()
    if not names:
        msg = "no aidp Deployments found - deploy the chart first (`sddc k3s deploy --stack aidp --profile amd`)."
        if soft:
            click.secho(f"  {msg}", fg="yellow")
        else:
            raise SddcError(msg)

    failures: list[str] = []
    for d in names:
        ok, detail = _core.scale_deployment(d, 1)
        if ok:
            click.secho(f"  scale deploy/{d} -> 1: OK", fg="green")
        else:
            click.secho(f"  scale deploy/{d} -> 1: FAIL {detail}", fg="yellow")
            failures.append(d)
    if failures and not soft:
        raise SddcError(f"could not scale {len(failures)} CPU deployment(s): {', '.join(failures)}")

    if no_gpu or boot:
        click.secho("GPU tier left parked (--no-gpu/--boot). Run `sddc aidp gpu resume` when ready.", fg="yellow")
        return

    resume_flow()
    click.secho("\naidp up. Check: sddc aidp doctor", fg="green")
