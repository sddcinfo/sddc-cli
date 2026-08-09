"""sddc splatfarm down - uninstall the splatfarm pod (helm uninstall)."""

from __future__ import annotations

import click

from sddc.commands.splatfarm._core import (
    SPLATFARM_NAMESPACE,
    SPLATFARM_RELEASE,
    _kubectl,
)
from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError


@splatfarm.command()
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def down(yes: bool) -> None:
    """Uninstall the splatfarm chart.

    Helm uninstall only - the hostPath data (working /scratch + durable NAS) is
    NOT touched, so a later `sddc splatfarm up` resumes against the same storage.
    """
    if not yes:
        click.confirm(f"Uninstall splatfarm from namespace {SPLATFARM_NAMESPACE}?", abort=True)

    click.echo("=== splatfarm down: helm uninstall ===")
    res = _kubectl(["get", "ns", SPLATFARM_NAMESPACE], timeout=15)
    if res.returncode != 0:
        click.secho(f"namespace {SPLATFARM_NAMESPACE} not present - nothing to do.", fg="yellow")
        return

    import subprocess

    from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    out = subprocess.run(
        _sudo_if_needed(["helm", "uninstall", SPLATFARM_RELEASE, "-n", SPLATFARM_NAMESPACE]),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=_env_for_kubeconfig(),
    )
    if out.returncode != 0:
        raise SddcError(f"helm uninstall failed: {(out.stderr or out.stdout)[:300]}")
    click.secho("splatfarm uninstalled (data preserved on hostPath).", fg="green")
