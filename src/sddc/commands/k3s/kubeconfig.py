"""sddc k3s kubeconfig - install a private operator kubeconfig (~/.kube/config)."""

from __future__ import annotations

import click

from sddc.commands.k3s._core import _setup_operator_kubeconfig
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@k3s.command()
@click.option(
    "--operator",
    default=None,
    help="Target user (default: the invoking user). The kubeconfig lands at "
    "~<operator>/.kube/config, owned by that user, mode 0600.",
)
def kubeconfig(operator: str | None) -> None:
    """Install a private kubeconfig so the operator runs kubectl/helm without sudo.

    \b
    Copies the root-owned /etc/rancher/k3s/k3s.yaml into the operator's standard
    ~/.kube/config (0600, operator-owned) - kubectl reads that location with no
    KUBECONFIG env and no sudo, and it doesn't expose cluster-admin to other
    local users the way chmod 0644 on k3s.yaml would. Idempotent: re-run after a
    k3s reinstall to refresh the embedded admin cert. Runs automatically as part
    of `sddc k3s install` / `sddc gb10 onboard`.
    """
    ok, detail = _setup_operator_kubeconfig(operator)
    if not ok:
        raise SddcError(f"operator kubeconfig setup failed: {detail}")
    click.echo(detail)
