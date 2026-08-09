"""Shared helpers for the ``sddc photo`` group.

``sddc photo`` is a thin front over the photo-forge engine (a separate private
repo). This module owns the two resolutions every verb needs (where the engine
lives, which project to run against), the single subprocess seam that runs an
engine entry point through the engine repo's own interpreter, and the small
imagegen-lifecycle bridge that `run`/`bakeoff` use to bring the photo image
flavor up and to restore the box afterwards.

Design notes worth not re-deriving:

  * The engine is run as ``python -m engine.<module>`` under ``mise exec`` from
    the engine dir, not via its console-script entry points. The console scripts
    are pinned at install time and drift from source (a stale editable install
    left them importing a module that no longer exists); ``python -m`` always
    runs live source. ``run_engine`` is the ONE seam the tests fake, so the whole
    composition is exercised without a cluster or the engine installed.
  * The imagegen bridge deliberately calls the ``sddc imagegen`` command
    callbacks (not a reimplementation): `up`/`down` are idempotent reconcilers
    over live truth, so a `photo run` that crashes mid-flight is repaired by the
    next `sddc imagegen up`/`down` exactly as a manual one would be.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import click

from sddc import creds

# Engine entry point -> the importable module its ``main`` lives in. The engine's
# console scripts share these names except ``build`` (module ``build_set``); we
# key on the entry-point name so this front never leaks the module layout.
_ENTRY_MODULE = {
    "refine": "engine.refine",
    "ground": "engine.ground",
    "status": "engine.status",
    "review": "engine.review",
    "export": "engine.export",
    "bakeoff": "engine.bakeoff",
    "build": "engine.build_set",
    "upscale": "engine.upscale",
    "qa": "engine.qa",
    "authspec": "engine.authspec",
}


def mint_run_ledger() -> str:
    """A fresh authenticity budget ledger path for one ``photo run``.

    Passed to build + upscale via ``PHOTO_RUN_LEDGER`` so both draw codex reservations
    from ONE run-scoped cap (``manifest.authenticity.budget`` bounds the whole run, not
    each subprocess). A new run mints a new path, so every run starts with the full
    budget. The engine creates the file on first reservation."""
    fd, path = tempfile.mkstemp(prefix="photo-run-ledger-", suffix=".json")
    os.close(fd)
    return path


def engine_dir() -> Path:
    """Resolve the photo-forge engine repo: ``PHOTO_FORGE_DIR`` env, else
    ``<state>/repos/photo-forge`` (the appliance + dev clone layout)."""
    env = os.environ.get("PHOTO_FORGE_DIR")
    if env:
        return Path(env).expanduser()
    return creds.state_root() / "repos" / "photo-forge"


def resolve_project(project: str | None) -> Path:
    """Resolve the project data dir: the ``--project`` value, else
    ``PHOTO_PROJECT_DIR``. Refuse (rather than guess) when neither is set."""
    if project:
        return Path(project).expanduser()
    env = os.environ.get("PHOTO_PROJECT_DIR")
    if env:
        return Path(env).expanduser()
    raise click.ClickException(
        "no project selected: pass --project <dir> or set PHOTO_PROJECT_DIR to the "
        "photo project's data repo (the one holding project.yaml + items.yaml)."
    )


def _engine_argv(entry: str, project: Path, extra_args: list[str]) -> list[str]:
    """Build the argv that runs one engine entry point against ``project``.

    Prefer the engine repo's mise-pinned interpreter when it declares one
    (``mise.toml`` present), so photo-forge runs on its own Python and deps
    regardless of the interpreter `sddc` itself runs under."""
    module = _ENTRY_MODULE[entry]
    argv = ["python", "-m", module, "--project", str(project), *extra_args]
    if (engine_dir() / "mise.toml").exists():
        return ["mise", "exec", "python", "--", *argv]
    return argv


def run_engine(entry: str, project: Path, extra_args: list[str], extra_env: dict[str, str] | None = None) -> int:
    """Run an engine entry point in the foreground (stdout/stderr stream live) and
    return its exit code. ``extra_env`` is overlaid on the current environment
    (this is how IMAGEGEN_BASE_URL + PHOTO_FLAVOR_ID reach build/upscale/bakeoff)."""
    ed = engine_dir()
    if not ed.is_dir():
        raise click.ClickException(f"photo-forge engine not found at {ed}. Clone it there or set PHOTO_FORGE_DIR.")
    argv = _engine_argv(entry, project, list(extra_args))
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    click.echo(f"$ {' '.join(argv)}")
    return subprocess.run(argv, cwd=str(ed), env=env).returncode


def passthrough(entry: str, project: str | None, extra_args: list[str]) -> None:
    """Resolve the project, run one engine entry point, propagate its exit code."""
    rc = run_engine(entry, resolve_project(project), extra_args)
    if rc != 0:
        raise SystemExit(rc)


def project_slugs(project: Path) -> list[str]:
    """Every item slug in the project, read from ``photo-forge-status --json``.

    Used only when `run` is invoked with no explicit slugs; the engine owns the
    items.yaml schema, so we ask it rather than parse the file here."""
    argv = _engine_argv("status", project, ["--json"])
    p = subprocess.run(argv, cwd=str(engine_dir()), capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise click.ClickException(f"could not list project items: {(p.stderr or p.stdout).strip()[:300]}")
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"could not parse the item list from photo-forge-status: {exc}")
    return [row["slug"] for row in data.get("items", []) if row.get("slug")]


def refined_path(project: Path, slug: str) -> Path:
    """Where refine writes a slug's prompt (the engine hardcodes this path)."""
    return project / "prompts" / "refined" / f"{slug}.yaml"


def missing_refined(project: Path, slugs: list[str]) -> list[str]:
    """Slugs with no refined prompt yet. A cheap existence check: the engine's own
    per-item ledger is authoritative about staleness at build time, so this only
    catches the never-refined case the build cannot recover from."""
    return [s for s in slugs if not refined_path(project, s).exists()]


def spec_preflight(project: Path, slugs: list[str]) -> str | None:
    """The engine's authenticity preflight for the selected slugs, or None when all
    have an approved spec. Returns the engine's error message otherwise.

    Authenticity is always on: an approved spec is a required per-item input, so the
    build refuses without one. The approval check (content sha == approved_sha256) is
    engine logic, so this delegates to ``photo-forge-authspec preflight`` rather than
    reimplementing it here."""
    argv = _engine_argv("authspec", project, ["preflight", *slugs])
    p = subprocess.run(argv, cwd=str(engine_dir()), capture_output=True, text=True, check=False)
    if p.returncode == 0:
        return None
    return (p.stderr or p.stdout).strip() or "authenticity preflight failed"


# --- imagegen lifecycle bridge ----------------------------------------------
#
# `run`/`bakeoff` need the photo image flavor up (GPU vacated, SwarmUI serving
# the SUPIR/DyPE upscale image) and a ClusterIP to point the engine at. These
# thin wrappers are the seam the tests fake; each drives the real `sddc imagegen`
# reconciler in production.


def imagegen_truth():
    """The live imagegen/autosre truth (mode, phase, replicas, ready) on entry."""
    from sddc.commands.imagegen import _core as ic

    return ic.read_truth()


def imagegen_up(flavor: str = "photo", expect_image_id: str | None = None) -> None:
    """Bring imagegen mode up on the given flavor via the `sddc imagegen up`
    reconciler (transactional flavor swap included)."""
    from sddc.commands.imagegen.up import up as up_cmd

    up_cmd.callback(restart=False, flavor=flavor, expect_image_id=expect_image_id)


def imagegen_down() -> None:
    """Restore shared mode via the `sddc imagegen down` reconciler."""
    from sddc.commands.imagegen.down import down as down_cmd

    down_cmd.callback()


def photo_base_url() -> str:
    """The SwarmUI base URL (ClusterIP:port) to hand the engine as IMAGEGEN_BASE_URL."""
    from sddc.commands.imagegen import _core as ic

    ip = ic.cluster_ip()
    if not ip:
        raise click.ClickException("imagegen SwarmUI ClusterIP not found; is the pod up?")
    return f"http://{ip}:{ic.SWARMUI_PORT}"


def photo_flavor_tag(expect_image_id: str | None = None) -> str:
    """The resolved photo flavor source tag to stamp as PHOTO_FLAVOR_ID."""
    from sddc.commands.imagegen import _core as ic

    return ic.resolve_flavor("photo", expect_image_id).tag


def engine_gpu_env(expect_image_id: str | None = None) -> dict[str, str]:
    """The env the GPU stages read: the live SwarmUI URL + the deployed flavor id."""
    return {
        "IMAGEGEN_BASE_URL": photo_base_url(),
        "PHOTO_FLAVOR_ID": photo_flavor_tag(expect_image_id),
    }


def restore_entry_mode(entry_mode: str) -> bool:
    """Return the box to the mode it was in before a `photo run` took the GPU.

    Returns True when a manual dedicated re-activation is still owed (so the caller
    exits nonzero to flag it). The three entry cases:

      * imagegen already up: leave it (the operator was already in image mode).
      * shared: `sddc imagegen down` restores the shared baseline.
      * dedicated: restore shared, then print the one command to re-enter
        dedicated. Re-activating dedicated is a heavy, cross-cutting switch
        (autosre re-profile + autoswe orchestrator + radio handoff), so it is the
        operator's explicit call, not a silent side effect of a photo run.
    """
    if entry_mode == "imagegen":
        click.secho("imagegen was already up on entry; leaving it up.", fg="cyan")
        return False
    if entry_mode == "dedicated":
        click.echo("Restoring shared mode (dedicated was active on entry) ...")
        imagegen_down()
        click.secho(
            "Coding (dedicated) mode was active before this run and is NOT auto-restored.",
            fg="yellow",
        )
        click.echo("Re-activate it with: sddc k3s mode dedicated")
        return True
    imagegen_down()
    return False
