"""``sddc comic publish`` - build a webcomic's Astro site and deploy it to its
Cloudflare Pages project on the sddcinfo account (the ``--project`` name maps to
``<project>.pages.dev``).

Auth is resolved from the repo's encrypted credential store via
``creds.load_credentials_to_env`` (no stateful ``wrangler login``): wrangler
reads ``CLOUDFLARE_API_TOKEN`` when present, else the global
``CLOUDFLARE_EMAIL`` + ``CLOUDFLARE_API_KEY`` pair, plus
``CLOUDFLARE_ACCOUNT_ID`` to pin the account."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import click

from sddc import creds
from sddc.commands.comic._group import comic

#: Cloudflare auth env vars, in preference order: a scoped token, else the
#: global key + email. Account id pins the target account either way.
_TOKEN_VARS = ("CLOUDFLARE_API_TOKEN",)
_GLOBAL_KEY_VARS = ("CLOUDFLARE_EMAIL", "CLOUDFLARE_API_KEY")
_ACCOUNT_VAR = "CLOUDFLARE_ACCOUNT_ID"


def _comic_dir() -> Path:
    """Resolve the comic repo: ``MUNTED_MAN_DIR`` env, else ``<state>/munted-man``."""
    env = os.environ.get("MUNTED_MAN_DIR")
    if env:
        return Path(env).expanduser()
    return creds.state_root() / "munted-man"


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> int:
    click.echo(f"$ {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=str(cwd), env=env).returncode


def _wrangler_env() -> dict[str, str]:
    """Build the deploy environment with only the Cloudflare auth vars set,
    preferring token auth and dropping the global key when a token is present."""
    creds.load_credentials_to_env()
    env = dict(os.environ)
    if not env.get(_ACCOUNT_VAR):
        raise click.ClickException(f"{_ACCOUNT_VAR} not found in credentials")
    if all(env.get(v) for v in _TOKEN_VARS):
        env.pop("CLOUDFLARE_EMAIL", None)
        env.pop("CLOUDFLARE_API_KEY", None)
        auth = "scoped API token"
    elif all(env.get(v) for v in _GLOBAL_KEY_VARS):
        auth = "global key + email"
    else:
        raise click.ClickException(
            "No usable Cloudflare auth in credentials (need CLOUDFLARE_API_TOKEN, "
            "or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY)."
        )
    env["CI"] = "1"  # keep wrangler non-interactive
    click.secho(f"Cloudflare account {env[_ACCOUNT_VAR][:6]}... ({auth})", fg="cyan")
    return env


@comic.command()
@click.option("--project", default="munted-man", show_default=True, help="Cloudflare Pages project name.")
@click.option(
    "--branch", default="main", show_default=True, help="Deploy branch (the production branch maps to the live apex)."
)
@click.option("--skip-build", is_flag=True, help="Deploy the existing dist/ without rebuilding.")
@click.option(
    "--wrangler", "wrangler_spec", default="wrangler@latest", show_default=True, help="npx wrangler version spec."
)
def publish(project: str, branch: str, skip_build: bool, wrangler_spec: str) -> None:
    """Build the Astro site and deploy it to Cloudflare Pages."""
    repo = _comic_dir()
    astro = repo / "astro"
    dist = astro / "dist"
    if not astro.is_dir():
        raise click.ClickException(f"Astro site not found at {astro}")

    if not skip_build:
        click.secho("Building the Astro site...", fg="green")
        if _run(["mise", "exec", "--", "npm", "run", "build"], cwd=astro) != 0:
            raise click.ClickException("Astro build failed.")
    if not dist.is_dir():
        raise click.ClickException(f"No dist/ to deploy at {dist} (build first, or drop --skip-build).")

    env = _wrangler_env()
    click.secho(f"Deploying to Pages project '{project}' (branch {branch})...", fg="green")
    cmd = [
        "mise",
        "exec",
        "--",
        "npx",
        "--yes",
        wrangler_spec,
        "pages",
        "deploy",
        str(dist),
        "--project-name",
        project,
        "--branch",
        branch,
        "--commit-dirty=true",
    ]
    if _run(cmd, cwd=astro, env=env) != 0:
        raise click.ClickException("wrangler deploy failed.")
    click.secho(f"Published: https://{project}.pages.dev", fg="green", bold=True)
