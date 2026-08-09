"""``sddc photo authspec`` - author + approve the per-item authenticity spec.

``author`` runs gpt-5.6 (codex) to draft the expected authentic product for an item;
``approve`` promotes the reviewed draft to the authoritative spec. Both are cloud
calls, so they run in any GPU mode (no imagegen bring-up)."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.group()
def authspec() -> None:
    """Author (codex drafts) and approve (operator promotes) authenticity specs."""


@authspec.command("author")
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--force", is_flag=True, help="Re-author even when the author fingerprint is unchanged.")
@click.argument("slugs", nargs=-1)
def author(project: str | None, force: bool, slugs: tuple[str, ...]) -> None:
    """Draft the authentic-product spec for one or more items (default: all). Any GPU mode."""
    args = ["author", *slugs]
    if force:
        args.append("--force")
    c.passthrough("authspec", project, args)


@authspec.command("approve")
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.argument("slug")
def approve(project: str | None, slug: str) -> None:
    """Promote a reviewed draft spec to authoritative and stamp its approval. Any GPU mode."""
    c.passthrough("authspec", project, ["approve", slug])
