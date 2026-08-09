"""sddc gb10 versions / remediate - thin operator + dashboard surface.

The detection and remediation LOGIC lives in meetingscribe (it owns the stack,
the models, the preflight checks, and reads autosre's chart). These commands
shell to ``meeting-scribe k3s versions`` / ``remediate`` so there is one source
of truth and one remediation mapping. The :4443 dashboard "Versions &
Requirements" card calls these.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import click

from sddc.commands.gb10 import gb10


def _meeting_scribe_bin() -> str:
    """Resolve the meeting-scribe console (PATH, then the appliance install spots).
    Falls back to the bare name so a not-found error is meeting-scribe's, not ours."""
    found = shutil.which("meeting-scribe")
    if found:
        return found
    for candidate in (
        "/usr/local/bin/meeting-scribe",
        "/data/repos/meetingscribe/.venv/bin/meeting-scribe",
    ):
        if os.path.exists(candidate):
            return candidate
    return "meeting-scribe"


@gb10.command("versions")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def versions(as_json: bool) -> None:
    """Report this appliance's minimum-version + readiness posture.

    Required-vs-actual for driver, cuda, k3s, helm, python, disk, ram, the vLLM
    image, the required model snapshots, and stack rollout. Exits nonzero if any
    required component is not met. Delegates to ``meeting-scribe k3s versions``."""
    argv = [_meeting_scribe_bin(), "k3s", "versions"] + (["--json"] if as_json else [])
    sys.exit(subprocess.run(argv, check=False).returncode)


@gb10.command("remediate")
@click.option("--component", help="Component slug to fix (see `sddc gb10 versions`).")
@click.option("--all", "all_", is_flag=True, help="Fix every failing component, in order.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option("--dry-run", is_flag=True, help="Show the fix that would run, do not execute.")
def remediate(component: str | None, all_: bool, as_json: bool, dry_run: bool) -> None:
    """Run the idempotent fix for a failing component (or --all in dependency order).

    A driver fix can require a reboot and returns a terminal 'reboot_required'
    result (exit 2) rather than chaining into a deploy that would fail. Delegates
    to ``meeting-scribe k3s remediate``."""
    argv = [_meeting_scribe_bin(), "k3s", "remediate"]
    if all_:
        argv.append("--all")
    if component:
        argv += ["--component", component]
    if as_json:
        argv.append("--json")
    if dry_run:
        argv.append("--dry-run")
    sys.exit(subprocess.run(argv, check=False).returncode)
