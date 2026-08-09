"""sddc aidp probe - reach the amd-gaming box (ssh + UI) from any machine."""

from __future__ import annotations

import socket

import click

from sddc.commands.aidp._group import aidp

# Runbook the operator opens when the box is unreachable. UniFi controller
# re-provisioning is the recurring cause: it clobbers manually-added gateway
# port-forwards / firewall rules, so a box that was reachable goes dark after a
# controller push until the rules are re-applied.
_RUNBOOK = "docs/network/unifi-amd-gaming.md"


def _tcp_ok(host: str, port: int, timeout: float = 4.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@aidp.command("probe")
@click.option("--host", "host", required=True, help="The amd-gaming box IP/hostname to probe.")
@click.option("--ssh-port", default=22, show_default=True, type=int, help="SSH port.")
@click.option("--ui-port", default=9443, show_default=True, type=int, help="aidp UI hostPort.")
def probe(host: str, ssh_port: int, ui_port: int) -> None:
    """TCP-probe ssh (22) and the aidp UI (9443) on the box from wherever this runs.

    On any failure, print the network runbook path and the reminder that a UniFi
    controller re-provision clobbers manual gateway rules (the usual reason a box
    that was reachable goes dark)."""
    checks = [("ssh", ssh_port), ("UI", ui_port)]
    failed: list[str] = []
    click.secho(f"Probing {host} ...", bold=True)
    for label, port in checks:
        ok = _tcp_ok(host, port)
        click.secho(f"  {label} {host}:{port}: {'OPEN' if ok else 'CLOSED'}", fg="green" if ok else "red")
        if not ok:
            failed.append(f"{label} ({port})")

    if failed:
        click.secho(f"\nunreachable: {', '.join(failed)}", fg="red", bold=True)
        click.echo(f"  runbook: {_RUNBOOK}")
        click.echo("  reminder: a UniFi controller re-provision clobbers manual gateway rules; re-apply them there.")
        raise SystemExit(1)
    click.secho("\naidp box reachable.", fg="green")
