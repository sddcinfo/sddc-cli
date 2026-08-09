"""``sddc aigw down`` - remove the LiteLLM gateway."""

from __future__ import annotations

import click

from sddc.commands.aigw import _core as c
from sddc.commands.aigw._group import aigw


@aigw.command("down")
@click.option("--yes", is_flag=True, help="Do not prompt for confirmation.")
def down(yes: bool) -> None:
    """Tear down the AI gateway (deletes the ai-gateway namespace)."""
    if not yes:
        click.confirm(f"Delete the '{c.NS}' namespace and the LiteLLM gateway?", abort=True)
    rc, out = c.kubectl("delete", "namespace", c.NS, "--ignore-not-found", timeout=120)
    if rc != 0:
        raise click.ClickException(f"failed to delete namespace {c.NS}: {out[:300]}")
    click.secho(
        "AI gateway removed. Connectors must point back at vLLM directly (ClusterIP) until it is brought back up.",
        fg="yellow",
    )
