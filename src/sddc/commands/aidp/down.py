"""sddc aidp down - pause the GPU tier + scale everything to 0 (maintenance only)."""

from __future__ import annotations

import click

from sddc.commands.aidp import _core
from sddc.commands.aidp._group import aidp
from sddc.commands.aidp.gpu import pause_flow


@aidp.command("down")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def down(yes: bool) -> None:
    """Take aidp fully down: pause the GPU tier, then scale every Deployment to 0.

    Maintenance only. Production capture (ingestion + indexing) STOPS on this box
    until `sddc aidp up`. The GPU tier is paused first (drains the GPU and
    releases the box broker lease), then the CPU services scale to 0 too.
    """
    click.secho("WARNING: this stops aidp PRODUCTION capture on this box (maintenance only).", fg="red", bold=True)
    click.secho("  Both tiers scale to 0; ingestion + indexing halt until `sddc aidp up`.", fg="red")
    if not yes:
        click.confirm("Take aidp fully down?", abort=True)

    # GPU pause first (suspends cron, drains the GPU, releases the lease + marker).
    pause_flow()

    click.secho("Scaling remaining aidp Deployments to 0 ...", bold=True)
    for d in _core.all_deployment_names():
        ok, detail = _core.scale_deployment(d, 0)
        if ok:
            click.secho(f"  scale deploy/{d} -> 0: OK", fg="green")
        else:
            click.secho(f"  scale deploy/{d} -> 0: FAIL {detail}", fg="yellow")
    click.secho("\naidp down.", fg="green")
