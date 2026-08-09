"""Idempotent step-orchestration helper (Click-free, reusable).

Extracted from ``sddc.commands.dapo._core`` so any orchestrator command
(``sddc dapo cluster-up``, ``sddc monitoring deploy``, …) delegates to
self-idempotent ``sddc …`` subcommands through one shared primitive.
Each delegated subcommand is itself idempotent, so an orchestrator is
safe to re-run after a partial failure - it simply re-converges.
"""

from __future__ import annotations

import shutil
import subprocess

import click

from sddc.output import SddcError


def _sddc_bin() -> str:
    return shutil.which("sddc") or "sddc"


def _run_step(label: str, args: list[str], timeout: int = 1800) -> None:
    """Run an ``sddc …`` step, streaming output; raise on failure."""
    click.echo(f"\n=== {label} ===")
    click.echo(f"    $ {' '.join(args)}")
    try:
        result = subprocess.run([_sddc_bin(), *args], timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise SddcError(f"{label}: timed out after {timeout}s") from e
    if result.returncode != 0:
        raise SddcError(f"{label}: failed (exit {result.returncode}) - see output above.")
