"""sddc splatfarm status - pod + /health summary."""

from __future__ import annotations

import json

import click

from sddc.commands.splatfarm._core import (
    SPLATFARM_NAMESPACE,
    SPLATFARM_RELEASE,
    _kubectl,
    _pod_name,
)
from sddc.commands.splatfarm._group import splatfarm


@splatfarm.command()
def status() -> None:
    """Show the splatfarm pod phase and its in-pod /health (jobs total/running).

    The pod's HTTP /health is ClusterIP-only, so this reaches it via `kubectl
    exec ... curl 127.0.0.1` rather than assuming host reachability.
    """
    click.echo(f"=== splatfarm status (ns {SPLATFARM_NAMESPACE}) ===")
    pods = _kubectl(
        [
            "get",
            "pods",
            "-n",
            SPLATFARM_NAMESPACE,
            "-l",
            f"app.kubernetes.io/name={SPLATFARM_RELEASE}",
            "-o",
            "wide",
        ]
    )
    if pods.returncode != 0 or not pods.stdout.strip():
        click.secho("no splatfarm pods (run `sddc splatfarm up`).", fg="yellow")
        return
    click.echo(pods.stdout.rstrip())

    pod = _pod_name()
    if not pod:
        return
    # /health is unauthenticated and on the in-pod http port (8088); curl it from
    # inside the pod so we don't depend on host-side reachability.
    health = _kubectl(
        [
            "exec",
            "-n",
            SPLATFARM_NAMESPACE,
            pod,
            "--",
            "curl",
            "-fsS",
            "--max-time",
            "5",
            "http://127.0.0.1:8088/health",
        ],
        timeout=20,
    )
    click.echo("\n--- /health ---")
    if health.returncode != 0:
        click.secho(f"  unreachable: {(health.stderr or health.stdout).strip()[:200]}", fg="yellow")
        return
    try:
        click.echo(json.dumps(json.loads(health.stdout), indent=2))
    except ValueError, json.JSONDecodeError:
        click.echo(health.stdout.strip())
