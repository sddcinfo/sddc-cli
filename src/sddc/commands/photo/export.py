"""``sddc photo export`` - view or cut the release of accepted artifacts."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--apply", "apply_", is_flag=True, help="Cut the release (default: dry view, touches nothing).")
@click.option("--allow", multiple=True, metavar="SLUG", help="Waive one ineligible slug (repeatable, --apply only).")
@click.argument("slugs", nargs=-1)
def export(project: str | None, apply_: bool, allow: tuple[str, ...], slugs: tuple[str, ...]) -> None:
    """Export accepted artifacts to the project out dir (default: dry view). Any GPU mode."""
    args = list(slugs)
    if apply_:
        args.append("--apply")
    for slug in allow:
        args += ["--allow", slug]
    c.passthrough("export", project, args)
