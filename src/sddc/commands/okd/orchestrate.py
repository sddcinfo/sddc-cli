"""Orchestrator - `sddc okd up` (P0 → P12, true cold start)."""

from __future__ import annotations

import subprocess

import click

from sddc.commands.okd._core import _sddc_bin
from sddc.commands.okd._group import okd
from sddc.output import SddcError

# (phase label, sddc-okd args, timeout seconds). etcd relocation is
# deliberately NOT here - it is the hard-gated day-2 `sddc okd
# etcd-optane` command.
_UP_PHASES: list[tuple[str, list[str], int]] = [
    ("P0 bootstrap-tools", ["bootstrap-tools"], 1800),
    ("P1 config-init", ["config-init"], 60),
    ("P0 preflight", ["preflight"], 300),
    ("P2 gen-iso", ["gen-iso"], 1800),
    ("P3 boot", ["boot"], 300),
    ("P4 wait-bootstrap", ["wait-bootstrap"], 3600),
    ("P5 approve-csrs", ["approve-csrs"], 1800),
    ("P6 wait-install", ["wait-install"], 5400),
    ("P7 post-install", ["post-install"], 600),
    ("P8 capacity-policy", ["capacity-policy"], 2700),
    ("P9 deploy-ceph", ["deploy-ceph"], 1800),
    ("P10 deploy-metallb", ["deploy-metallb"], 600),
    ("P11 deploy-kubevirt", ["deploy-kubevirt"], 1200),
    ("P12 verify", ["verify"], 1800),
]


@okd.command()
@click.option("--from-phase", default=None, help="Resume at this phase label substring (e.g. 'P7').")
def up(from_phase: str | None) -> None:
    """Orchestrate the whole cold-start build P0→P12 (idempotent).

    \b
    Every phase delegates to its own idempotent `sddc okd` subcommand,
    so `up` is safe to re-run after a partial failure - it re-converges.
    Ends with a fully working cluster (etcd on M.2); the Optane etcd
    move is the separate hard-gated day-2 `sddc okd etcd-optane`.
    """
    started = False
    for label, args, timeout in _UP_PHASES:
        if from_phase and not started and from_phase not in label:
            click.echo(f"--- skip {label} (resuming at {from_phase}) ---")
            continue
        started = True
        click.echo(f"\n=== {label} ===\n    $ sddc okd {' '.join(args)}")
        try:
            rc = subprocess.run([_sddc_bin(), "okd", *args], timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise SddcError(f"{label}: timed out after {timeout}s") from e
        if rc.returncode != 0:
            raise SddcError(f"{label}: failed (exit {rc.returncode}) - fix, then re-run `sddc okd up`.")
    click.echo("\nokd up complete. Cluster is up with etcd on M.2.")
    click.echo("Day-2 (after 24h + first cert-rotation): `sddc okd etcd-optane`.")
