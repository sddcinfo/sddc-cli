"""sddc k3s bootstrap - full sequence: preflight → install → import-images → deploy."""

from __future__ import annotations

import click

from sddc.commands.k3s._core import _run_step
from sddc.commands.k3s._group import k3s


@k3s.command()
@click.option(
    "--from-docker",
    is_flag=True,
    help="Export locally-built images from the Docker daemon before pulling from the registry.",
)
def bootstrap(from_docker: bool) -> None:
    """Run the full k3s setup sequence.

    \b
    This is the one-shot command that runs the entire k3s deployment:
      1. sddc k3s preflight
      2. sddc k3s install
      3. sddc k3s import-images [--from-docker]
      4. sddc k3s deploy

    Safe to re-run: each step is idempotent.
    """
    click.echo("=== k3s bootstrap: full deployment sequence ===")
    click.echo("This will install k3s, import images, and deploy meeting-scribe.")
    click.echo("Each step is idempotent and safe to re-run.\n")

    _run_step("Preflight check", ["k3s", "preflight"], timeout=300)
    _run_step("Install k3s + NVIDIA plugin", ["k3s", "install"], timeout=1800)
    args = ["k3s", "import-images"]
    if from_docker:
        args.append("--from-docker")
    _run_step("Import images into containerd", args, timeout=1800)
    _run_step("Deploy Helm chart", ["k3s", "deploy"], timeout=600)

    click.echo("\n=== k3s bootstrap complete ===")
    click.echo("Production is now running on k3s.")
    click.echo("To cutover from docker-compose: sddc k3s enable")
    click.echo("To check status: sddc k3s status")
