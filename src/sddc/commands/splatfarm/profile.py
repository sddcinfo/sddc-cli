"""sddc splatfarm profile - list the deploy profiles and their posture."""

from __future__ import annotations

import click

from sddc.commands.splatfarm._core import PROFILE_VALUES
from sddc.commands.splatfarm._group import splatfarm

_POSTURE: dict[str, str] = {
    "local": "CPU base values, fake stages: any node, off-GPU control-plane test",
    "home": "GPU + LAN-direct, cloudflared OFF: amd-gaming on the home LAN (M1 bi-dir sync)",
    "cloud": "GPU + cloudflared: amd-gaming / single-box cloud GPU VM (remote rehearsal)",
    "gb10": "GPU + LAN-direct, cloudflared OFF: offline aarch64 GB10 (headline)",
}


@splatfarm.command()
def profile() -> None:
    """List the deploy profiles, their values overlay, and posture."""
    click.echo("splatfarm deploy profiles:\n")
    for name in sorted(PROFILE_VALUES):
        overlay = PROFILE_VALUES[name] or "values.yaml (base)"
        click.echo(f"  {name:7s} {overlay:20s} {_POSTURE.get(name, '')}")
    click.echo("\nUse: sddc splatfarm up --profile <name>")
