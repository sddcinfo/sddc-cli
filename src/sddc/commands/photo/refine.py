"""``sddc photo refine`` - rewrite item prompts against the project style bible."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--force", is_flag=True, help="Re-run even when the refine fingerprint is unchanged.")
@click.argument("slugs", nargs=-1)
def refine(project: str | None, force: bool, slugs: tuple[str, ...]) -> None:
    """Refine one or more item prompts (default: all items). Any GPU mode."""
    args = list(slugs)
    if force:
        args.append("--force")
    c.passthrough("refine", project, args)
