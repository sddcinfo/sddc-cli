"""``sddc photo run`` - the ownership-aware build + upscale composition.

One command that takes the box from refined prompts to a staged, upscaled set and
puts the GPU back the way it found it:

  1. Preflight: refuse if any selected slug has no refined prompt yet, or no
     approved authenticity spec (authenticity is always on).
  2. Capture the entry mode (shared / imagegen / dedicated).
  3. Bring imagegen up on the photo flavor (transactional swap handled by
     `sddc imagegen up`).
  4. Run photo-forge-build then photo-forge-upscale, streaming live, with
     IMAGEGEN_BASE_URL + PHOTO_FLAVOR_ID in the engine env.
  5. Restore the entry mode in a finally block (``--keep-up`` skips this).
  6. Print the staging summary with photo-forge-export (dry, no --apply).

The engine's exit code is propagated; on a build/upscale failure the restore
still runs (finally) and the run exits nonzero."""

from __future__ import annotations

import click

from sddc.commands.photo import _core as c
from sddc.commands.photo._group import photo


@photo.command()
@click.option("--project", default=None, help="Project dir or project.yaml (else $PHOTO_PROJECT_DIR).")
@click.option("--keep-up", is_flag=True, help="Leave imagegen mode up after the run (skip the restore).")
@click.option(
    "--stage",
    type=click.Choice(["all", "generate", "qa"]),
    default="all",
    show_default=True,
    help="How much of the build stage to run (passed through to photo-forge-build).",
)
@click.argument("slugs", nargs=-1)
def run(project: str | None, keep_up: bool, stage: str, slugs: tuple[str, ...]) -> None:
    """Build then upscale a set (default: all items), restoring the GPU mode after."""
    proj = c.resolve_project(project)
    selected = list(slugs) or c.project_slugs(proj)

    missing = c.missing_refined(proj, selected)
    if missing:
        cmd = f"sddc photo refine --project {proj} {' '.join(missing)}"
        raise click.ClickException(
            "these slugs have no refined prompt yet: " + ", ".join(missing) + f"\nrefine them first:\n  {cmd}"
        )

    # Authenticity is always on: every selected slug must have an approved spec before
    # the build takes the GPU. The engine owns the approval check (delegated here).
    spec_problem = c.spec_preflight(proj, selected)
    if spec_problem:
        raise click.ClickException(spec_problem)

    entry_mode = c.imagegen_truth().mode
    build_args = [*selected, "--stage", stage]
    needs_manual = False
    try:
        c.imagegen_up(flavor="photo")
        env = c.engine_gpu_env()
        # One run id + one shared codex budget ledger, drawn by BOTH build and upscale
        # so the authenticity budget bounds the whole run, not each subprocess.
        env["PHOTO_RUN_LEDGER"] = c.mint_run_ledger()

        rc = c.run_engine("build", proj, build_args, env)
        if rc != 0:
            click.secho(f"photo-forge-build failed (exit {rc}).", fg="red")
            raise SystemExit(rc)

        rc = c.run_engine("upscale", proj, list(selected), env)
        if rc != 0:
            click.secho(f"photo-forge-upscale failed (exit {rc}).", fg="red")
            raise SystemExit(rc)
    finally:
        if keep_up:
            click.secho("Leaving imagegen up (--keep-up); restore with `sddc imagegen down`.", fg="cyan")
        else:
            needs_manual = c.restore_entry_mode(entry_mode)

    c.run_engine("export", proj, list(selected))
    if needs_manual:
        raise SystemExit(2)
