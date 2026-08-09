"""``sddc photo status`` - the per-item pipeline ledger for a project."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--json", "as_json", is_flag=True, help="Emit the machine-readable status object.")
@click.argument("slugs", nargs=-1)
def status(project: str | None, as_json: bool, slugs: tuple[str, ...]) -> None:
    """Show each item's stage state (default: all items). Any GPU mode."""
    args = list(slugs)
    if as_json:
        args.append("--json")
    c.passthrough("status", project, args)
