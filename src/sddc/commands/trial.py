"""``sddc trial`` -- clean-slate testing for public-track repos.

Codifies the clone + venv + CI-gate + isolated-HOME dance an
operator does when validating a public-track CLI from scratch
(before the orphan publish flips it live for everyone).

Each known repo lives in :data:`TRIAL_REPOS`. Adding a second
public-track CLI is a one-line entry there.

Surface::

    sddc trial setup <repo>     # clone + venv + CI gate; idempotent
    sddc trial shell <repo>     # subshell with isolated $HOME pre-set
    sddc trial reset <repo>     # wipe everything + re-setup
    sddc trial clean <repo>     # wipe trial dir + isolated HOME, no re-setup
    sddc trial status           # what trials are set up + sizes

Layout::

    /tmp/sddc-trial/<repo>/         # clone + .venv
    /tmp/sddc-trial/<repo>-home/    # isolated $HOME for the trial CLI's
                                     # ~/.config/<repo>/ state. The real
                                     # ~/.config is never touched.

The trial dir lives under ``$TMPDIR`` (or ``/tmp``), NOT under the
sddcinfo monorepo. That way the user's primary checkout stays
clean and the trial state can be wiped with one ``rm -rf``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import click

from sddc.output import SddcError

# Per-repo configuration. Add a new public-track CLI by adding one
# entry here. Required keys:
# private_slug GitHub <owner>/<repo>-private (what gh repo clone targets)
# venv_extra pip install -e '.[<extra>]' to install dev/test deps.
# Set to None to skip the extra and just install '.'
# ci_command argv that the local CI-gate runs (relative to clone).
# None to skip the gate.
# binary the CLI script name (used in next-steps hint).
TRIAL_REPOS: dict[str, dict] = {
    "dapcli": {
        "private_slug": "sddcinfo/dapcli-private",
        "venv_extra": "test",
        "ci_command": ["scripts/ci_local.py"],
        "binary": "dap",
        "post_setup_hint": (
            "  .venv/bin/dap config init --portal https://dap-portal.example.com\n"
            "  .venv/bin/dap auth login\n"
            "  .venv/bin/dap blueprint upload examples/hello --id trial-hello\n"
            "  .venv/bin/dap blueprint deploy trial-hello-1 --blueprint trial-hello\n"
        ),
    },
}


def _trial_root() -> Path:
    """Base dir for all trials. Honours ``$TMPDIR``; defaults to /tmp."""
    return Path(tempfile.gettempdir()) / "sddc-trial"


def _repo_paths(repo: str) -> tuple[Path, Path]:
    """Return ``(clone_dir, isolated_home_dir)`` for *repo*."""
    base = _trial_root()
    return base / repo, base / f"{repo}-home"


def _resolve_repo(repo: str) -> dict:
    if repo not in TRIAL_REPOS:
        raise SddcError(
            f"unknown trial repo {repo!r}. Known: {sorted(TRIAL_REPOS)}. "
            "Add an entry to TRIAL_REPOS in sddc/commands/trial.py."
        )
    return TRIAL_REPOS[repo]


def _run(argv: list[str], *, cwd: Path | None = None, env: dict | None = None) -> None:
    """Subprocess.run with check=True; raise SddcError on non-zero."""
    result = subprocess.run(argv, cwd=cwd, env=env, text=True)
    if result.returncode != 0:
        raise SddcError(f"command failed: {' '.join(argv)} (exit {result.returncode}) in {cwd or '<cwd>'}")


def _setup(repo: str) -> tuple[Path, Path]:
    """Idempotent setup: clone if missing, venv if missing, install."""
    spec = _resolve_repo(repo)
    clone_dir, home_dir = _repo_paths(repo)
    home_dir.mkdir(parents=True, exist_ok=True)

    if not (clone_dir / ".git").exists():
        clone_dir.parent.mkdir(parents=True, exist_ok=True)
        click.echo(f"[setup] cloning {spec['private_slug']} -> {clone_dir}")
        _run(["gh", "repo", "clone", spec["private_slug"], str(clone_dir)])
    else:
        click.echo(f"[setup] {clone_dir} exists; pulling latest")
        _run(["git", "-C", str(clone_dir), "pull", "--ff-only"])

    venv = clone_dir / ".venv"
    if not (venv / "bin" / "python").exists():
        click.echo(f"[setup] creating venv at {venv}")
        _run(["python3", "-m", "venv", str(venv)])

    extra = spec.get("venv_extra")
    target = f".[{extra}]" if extra else "."
    click.echo(f"[setup] pip install -e {target!r}")
    _run([str(venv / "bin" / "pip"), "install", "-q", "-e", target], cwd=clone_dir)

    ci = spec.get("ci_command")
    if ci:
        click.echo(f"[setup] running local CI gate: {' '.join(ci)}")
        # The repo's ci_local.py shells out to `pytest`/`ruff` via
        # shutil.which(), which reads PATH. The trial's venv binaries
        # live under `.venv/bin`, so prepend that to PATH for the CI
        # gate subprocess. Without this, system pytest is picked and
        # cannot import the editable-installed package.
        ci_env = os.environ.copy()
        ci_env["PATH"] = f"{venv / 'bin'}{os.pathsep}{ci_env.get('PATH', '')}"
        ci_env["VIRTUAL_ENV"] = str(venv)
        _run([str(venv / "bin" / "python"), *ci], cwd=clone_dir, env=ci_env)
    else:
        click.echo("[setup] no CI gate configured; skipping")

    return clone_dir, home_dir


@click.group()
def trial() -> None:
    """Clean-slate testing for public-track CLI repos.

    Each trial gets its own clone + venv + isolated HOME under
    ``$TMPDIR/sddc-trial/<repo>/``. The real ``~/.config/<repo>/``
    is never touched.
    """


@trial.command("status")
def trial_status() -> None:
    """Show which trials are set up and how much space they use."""
    base = _trial_root()
    if not base.exists():
        click.echo("(no trials set up)")
        return
    rows = []
    for entry in sorted(base.iterdir()):
        if entry.is_dir():
            size = sum(p.stat().st_size for p in entry.rglob("*") if p.is_file())
            rows.append((entry.name, size, entry))
    if not rows:
        click.echo("(no trials set up)")
        return
    for name, size, path in rows:
        size_mb = size / (1024 * 1024)
        click.echo(f"  {name:30s}  {size_mb:7.1f} MB  {path}")


@trial.command("setup")
@click.argument("repo")
def trial_setup(repo: str) -> None:
    """Clone, build venv, run the repo's local CI gate."""
    clone_dir, home_dir = _setup(repo)
    spec = _resolve_repo(repo)
    binary = spec.get("binary") or repo
    click.echo("")
    click.echo("== trial ready ==")
    click.echo(f"  clone:        {clone_dir}")
    click.echo(f"  isolated $HOME: {home_dir}")
    click.echo("")
    click.echo("To use it interactively:")
    click.echo(f"  sddc trial shell {repo}")
    click.echo("")
    click.echo("Or set the env yourself (preserves the sddcinfo direnv vars):")
    click.echo(f'  export HOME="{home_dir}"')
    click.echo(f'  cd "{clone_dir}"')
    if spec.get("post_setup_hint"):
        click.echo("")
        click.echo("Suggested first commands:")
        for line in spec["post_setup_hint"].splitlines():
            click.echo(line)


@trial.command("shell")
@click.argument("repo")
def trial_shell(repo: str) -> None:
    """Drop into a subshell with the trial dir as cwd and isolated $HOME.

    Inherits every env var from the current shell (so direnv-loaded
    GH_TOKEN, GIT_CONFIG_GLOBAL, etc. remain available inside the
    subshell). Only $HOME is overridden so the trial CLI writes its
    config to the isolated dir instead of the real ``~/.config/``.
    """
    spec = _resolve_repo(repo)
    clone_dir, home_dir = _repo_paths(repo)
    if not (clone_dir / ".git").exists():
        raise SddcError(f"trial {repo!r} is not set up. Run `sddc trial setup {repo}` first.")
    binary = spec.get("binary") or repo
    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    # PS1 hint so the operator knows the subshell is special.
    env["PS1"] = f"(trial:{repo}) \\w\\$ "
    click.echo(f"== entering trial subshell for {repo!r} ==")
    click.echo(f"  cwd:           {clone_dir}")
    click.echo(f"  isolated HOME: {home_dir}")
    click.echo(f"  exit/Ctrl-D to leave; the .venv is at .venv/bin/{binary}")
    click.echo("")
    shell = os.environ.get("SHELL", "/bin/bash")
    # Replace the current process so Ctrl-C / exit semantics are clean.
    os.chdir(clone_dir)
    os.execvpe(shell, [shell], env)


@trial.command("reset")
@click.argument("repo")
def trial_reset(repo: str) -> None:
    """Wipe the trial dir + isolated HOME, then re-run setup."""
    _resolve_repo(repo)  # validate
    clone_dir, home_dir = _repo_paths(repo)
    for path in (clone_dir, home_dir):
        if path.exists():
            click.echo(f"[reset] wiping {path}")
            shutil.rmtree(path)
    _setup(repo)


@trial.command("clean")
@click.argument("repo")
def trial_clean(repo: str) -> None:
    """Wipe the trial dir + isolated HOME (no re-setup)."""
    _resolve_repo(repo)
    clone_dir, home_dir = _repo_paths(repo)
    for path in (clone_dir, home_dir):
        if path.exists():
            click.echo(f"[clean] wiping {path}")
            shutil.rmtree(path)
        else:
            click.echo(f"[clean] (not present) {path}")
