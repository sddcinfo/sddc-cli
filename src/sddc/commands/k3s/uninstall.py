"""sddc k3s uninstall - remove k3s from the system."""

from __future__ import annotations

import click

from sddc.commands.k3s._core import _uninstall_k3s
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@k3s.command()
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def uninstall(yes: bool) -> None:
    """Remove k3s from the system.

    Runs the bundled k3s-uninstall.sh script which stops k3s, removes the
    binary, kubeconfig, manifests, and all cluster state (etcd, CNI config,
    iptables rules). Docker images and containerd state are NOT removed.

    WARNING: This destroys all cluster state. Use with caution.
    """
    if not yes:
        click.confirm(
            "This will destroy the k3s cluster and all state. Continue?",
            abort=True,
        )

    ok, detail = _uninstall_k3s()
    if not ok:
        raise SddcError(detail)
    click.echo(detail)
