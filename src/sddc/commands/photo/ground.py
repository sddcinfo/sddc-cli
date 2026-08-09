"""``sddc photo ground`` - fetch operator-allowlisted reference material."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.argument("slugs", nargs=-1)
def ground(project: str | None, slugs: tuple[str, ...]) -> None:
    """Ground one or more items against the allowlisted preview base. Any GPU mode."""
    c.passthrough("ground", project, list(slugs))
