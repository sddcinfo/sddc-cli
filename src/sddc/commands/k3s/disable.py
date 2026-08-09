"""sddc k3s disable - uninstall the k8s chart (take backends offline)."""

from __future__ import annotations

import subprocess

import click

from sddc.commands.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _env_for_kubeconfig,
    _set_compose_watchdog,
    _sudo_if_needed,
    _systemd_restart_unit,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@k3s.command()
def disable() -> None:
    """Uninstall the k8s chart and restart meeting-scribe.

    \b
    Steps:
      1. Helm uninstall meeting-scribe chart
      2. Restart meeting-scribe.service

    The app dials the static ClusterIP pins (see registry.py), so there is no
    config to rewrite: after the uninstall those endpoints are simply offline.
    Use this for maintenance; re-enable with `sddc k3s deploy` + `sddc k3s enable`.
    """
    click.echo("=== k3s disable: uninstall backends ===")

    # Step 1: Helm uninstall.
    click.echo("\n[1/2] Helm uninstall meeting-scribe ...")
    result = subprocess.run(
        _sudo_if_needed(["helm", "uninstall", K3S_RELEASE, "-n", K3S_NAMESPACE]),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=_env_for_kubeconfig(),
    )
    if result.returncode != 0:
        click.echo(f"  WARNING: helm uninstall failed: {result.stderr[:200]}")
    else:
        click.echo("  Uninstalled.")

    # Step 2: Restart meeting-scribe (it keeps pointing at the pinned ClusterIPs,
    # which are now dark until the next deploy).
    click.echo("\n[2/2] Restarting meeting-scribe.service ...")
    ok, detail = _systemd_restart_unit("meeting-scribe.service")
    if not ok:
        raise SddcError(f"meeting-scribe restart failed: {detail[:200]}")
    click.echo("  Restarted.")

    # Step 2.5: Re-enable compose watchdog so Docker containers restart on boot.
    click.echo("\n[2.5/2] Re-enabling compose watchdog timer ...")
    ok, detail = _set_compose_watchdog(enabled=True)
    if ok:
        click.echo("  Watchdog timer enabled.")
    else:
        click.echo(f"  WARNING: watchdog enable returned: {detail.strip()[:200]}")

    click.echo(
        "\nk3s disable complete. The pinned backend ClusterIPs are now offline. "
        "Run `sddc k3s deploy` + `sddc k3s enable` to restore."
    )
