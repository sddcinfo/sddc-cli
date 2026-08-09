"""``sddc photo review`` - the accept/reject gallery (served or headless)."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--serve", is_flag=True, help="Serve the review gallery on 127.0.0.1 (foreground).")
@click.option("--port", type=int, default=None, help="Port for --serve (engine default when unset).")
@click.option("--accept", metavar="SLUG", default=None, help="Record acceptance for one slug (headless).")
@click.option("--reject", metavar="SLUG", default=None, help="Record rejection for one slug (headless).")
@click.argument("slugs", nargs=-1)
def review(
    project: str | None,
    serve: bool,
    port: int | None,
    accept: str | None,
    reject: str | None,
    slugs: tuple[str, ...],
) -> None:
    """Review candidates: serve the gallery, or accept/reject a slug. Any GPU mode."""
    args = list(slugs)
    if serve:
        args.append("--serve")
    if port is not None:
        args += ["--port", str(port)]
    if accept:
        args += ["--accept", accept]
    if reject:
        args += ["--reject", reject]
    c.passthrough("review", project, args)
