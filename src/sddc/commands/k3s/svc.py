"""sddc k3s svc - manage individual k3s Helm releases as named services."""

from __future__ import annotations

import subprocess

import click

from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError

# Maps friendly service name → (Helm release name, namespace)
_SVC_MAP: dict[str, tuple[str, str]] = {
    "meeting-scribe": ("meeting-scribe", "meeting-scribe"),
    "autosre": ("autosre", "autosre"),
    "gb10-provision": ("gb10-provision", "gb10-provision"),
    "imagegen": ("imagegen", "imagegen"),
    "splatfarm": ("splatfarm", "splatfarm"),
}

_SVC_NAMES = sorted(_SVC_MAP)


def _kubectl(*args: str, check: bool = False, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=_env_for_kubeconfig(),
    )


def _helm(*args: str, check: bool = False, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _sudo_if_needed(["helm", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=_env_for_kubeconfig(),
    )


@k3s.group("svc")
def svc() -> None:
    """Manage individual k3s services (Helm releases + pods)."""


@svc.command("list")
def svc_list() -> None:
    """List all deployed Helm releases and their pod status."""
    result = _helm("list", "--all-namespaces", "--output", "table")
    if result.returncode != 0:
        raise SddcError(f"helm list failed: {result.stderr[:200]}")
    click.echo(result.stdout)

    click.echo("\nPod summary:")
    pods = _kubectl("get", "pods", "--all-namespaces", "-l", "app.kubernetes.io/managed-by=Helm", "--no-headers")
    if pods.stdout.strip():
        click.echo(pods.stdout)
    else:
        click.echo("  (no Helm-managed pods running)")


@svc.command("start")
@click.argument("name", type=click.Choice(_SVC_NAMES))
def svc_start(name: str) -> None:
    """Scale a service back to its configured replica count."""
    release, namespace = _SVC_MAP[name]
    result = _kubectl(
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
    )
    if result.returncode != 0:
        raise SddcError(f"Could not list deployments for {name}: {result.stderr[:200]}")
    deployments = [d for d in result.stdout.strip().splitlines() if d]
    if not deployments:
        raise SddcError(f"No deployments found for {name} - is it deployed? Run `sddc k3s deploy`.")
    for dep in deployments:
        r = _kubectl("scale", "deployment", dep, "-n", namespace, "--replicas=1")
        status = "OK" if r.returncode == 0 else f"FAIL ({r.stderr[:100]})"
        click.echo(f"  scale {dep}: {status}")
    click.echo(f"\n{name}: started (replicas=1). Use `sddc k3s svc status {name}` to confirm.")


@svc.command("stop")
@click.argument("name", type=click.Choice(_SVC_NAMES))
def svc_stop(name: str) -> None:
    """Scale a service to 0 replicas (preserves PVCs and config)."""
    release, namespace = _SVC_MAP[name]
    result = _kubectl(
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
    )
    if result.returncode != 0:
        raise SddcError(f"Could not list deployments for {name}: {result.stderr[:200]}")
    deployments = [d for d in result.stdout.strip().splitlines() if d]
    if not deployments:
        click.secho(f"  No deployments found for {name} - already stopped or not deployed.", fg="yellow")
        return
    for dep in deployments:
        r = _kubectl("scale", "deployment", dep, "-n", namespace, "--replicas=0")
        status = "OK" if r.returncode == 0 else f"FAIL ({r.stderr[:100]})"
        click.echo(f"  scale {dep} → 0: {status}")
    click.echo(f"\n{name}: stopped. Run `sddc k3s svc start {name}` to restart.")


@svc.command("restart")
@click.argument("name", type=click.Choice(_SVC_NAMES))
def svc_restart(name: str) -> None:
    """Rollout-restart all deployments for a named service."""
    release, namespace = _SVC_MAP[name]
    result = _kubectl(
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
    )
    if result.returncode != 0:
        raise SddcError(f"Could not list deployments for {name}: {result.stderr[:200]}")
    deployments = [d for d in result.stdout.strip().splitlines() if d]
    if not deployments:
        raise SddcError(f"No deployments found for {name}.")
    for dep in deployments:
        r = _kubectl("rollout", "restart", f"deployment/{dep}", "-n", namespace)
        status = "OK" if r.returncode == 0 else f"FAIL ({r.stderr[:100]})"
        click.echo(f"  restart {dep}: {status}")


@svc.command("status")
@click.argument("name", type=click.Choice(_SVC_NAMES))
def svc_status(name: str) -> None:
    """Show pod status and readiness for a named service."""
    release, namespace = _SVC_MAP[name]
    result = _kubectl(
        "get",
        "pods",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        "-o",
        "wide",
    )
    if result.returncode != 0:
        raise SddcError(f"kubectl get pods failed: {result.stderr[:200]}")
    if not result.stdout.strip():
        click.secho(f"  No pods found for {name}.", fg="yellow")
        return
    click.echo(result.stdout)


@svc.command("logs")
@click.argument("name", type=click.Choice(_SVC_NAMES))
@click.option("-f", "--follow", is_flag=True, help="Follow log output.")
@click.option("--tail", default=50, show_default=True, help="Number of recent lines.")
@click.option("--container", default=None, help="Container name (if pod has multiple).")
def svc_logs(name: str, follow: bool, tail: int, container: str | None) -> None:
    """Stream logs from a named service's pods."""
    release, namespace = _SVC_MAP[name]
    args = [
        "kubectl",
        "logs",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        f"--tail={tail}",
    ]
    if follow:
        args.append("--follow")
    if container:
        args.extend(["--container", container])
    # Run without capture so that output streams to the terminal.
    subprocess.run(_sudo_if_needed(args), check=False, timeout=3600 if follow else 60, env=_env_for_kubeconfig())
