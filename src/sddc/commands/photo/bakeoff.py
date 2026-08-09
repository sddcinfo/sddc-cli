"""``sddc photo bakeoff`` - generate a slug x model matrix on the photo flavor.

Brings imagegen up on the photo image flavor, points the engine at the live
SwarmUI ClusterIP, and runs the bake-off. The mode is LEFT UP by default: a
bake-off usually precedes more GPU work (a full `run`, or another bake-off), so
tearing the GPU back down each time would just pay the vacate/restore cost twice.
Pass ``--down`` to restore shared mode when the bake-off is the last GPU task."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--models", required=True, help="Comma-separated recipe keys to compare.")
@click.option("--slugs", "slugs", required=True, help="Comma-separated item slugs to generate.")
@click.option("--judge", is_flag=True, help="Score every image with the QA judge.")
@click.option("--down", is_flag=True, help="Restore shared mode after (default: leave imagegen up).")
def bakeoff(project: str | None, models: str, slugs: str, judge: bool, down: bool) -> None:
    """Run a model bake-off matrix on the photo image flavor."""
    proj = c.resolve_project(project)
    c.imagegen_up(flavor="photo")
    env = c.engine_gpu_env()

    args = ["--models", models, "--slugs", slugs]
    if judge:
        args.append("--judge")

    rc = 1
    try:
        rc = c.run_engine("bakeoff", proj, args, env)
    finally:
        if down:
            c.imagegen_down()
    if rc != 0:
        raise SystemExit(rc)
