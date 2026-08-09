"""Reporting + the fail-closed, regression-vs-baseline gate decision."""

from __future__ import annotations

from dataclasses import dataclass, field

import click

from .model import SecurityReport, meets


@dataclass
class GateResult:
    passed: bool
    control_failures: list[str] = field(default_factory=list)  # engines that could not be evaluated
    blocking: list = field(default_factory=list)  # NEW findings >= threshold (SecurityFinding)
    stale: list[str] = field(default_factory=list)  # accepted identities no live finding matches

    @property
    def host_not_provisioned(self) -> bool:
        return bool(self.control_failures)


def derive_stale(report: SecurityReport, baseline: set[str]) -> list[str]:
    """Accepted-baseline identities that no current finding matches.

    The inverse of the NEW-finding check: a baseline entry whose identity is
    absent from the live scan suppresses nothing (the dep was bumped past the
    advisory, the SAST file/rule went away, the suppression was copy-pasted
    wrong). It is dead weight that should be pruned so the baseline keeps reading
    as the genuine accepted-risk set, not an ever-growing archive. Reported, not
    gate-failing: a stale entry is not a security regression, so it must never
    block a publish - it is surfaced for `--prune-stale` to drop.

    Skipped entirely when a required engine could not be evaluated: an
    unavailable engine yields zero findings for its category, which would make
    every baseline identity in that category look falsely stale.
    """
    if any(e.failed_control for e in report.engines):
        return []
    live = {f.identity() for f in report.findings}
    return sorted(i for i in baseline if i not in live)


def gate(report: SecurityReport, baseline: set[str], threshold: str) -> GateResult:
    """Fail-closed + regression-only.

    Fails if any engine in scope could not be evaluated (``unavailable``/``error``
    - a missing control is never a pass; ``not_applicable`` is exempt), OR if any
    NEW finding (identity absent from ``baseline``) is at/above ``threshold``.
    Stale accepted-baseline identities are computed and surfaced but never affect
    ``passed`` (a stale suppression is not a regression).
    """
    control_failures = [f"{e.engine}: {e.detail or e.status}" for e in report.engines if e.failed_control]
    new = [f for f in report.findings if f.identity() not in baseline]
    blocking = [f for f in new if meets(f.severity, threshold)]
    return GateResult(
        passed=not control_failures and not blocking,
        control_failures=control_failures,
        blocking=blocking,
        stale=derive_stale(report, baseline),
    )


def render_human(report: SecurityReport, baseline: set[str], threshold: str) -> None:
    click.secho(f"security: {report.repo}", bold=True)
    for e in report.engines:
        color = {"ran": "green", "not_applicable": "blue", "unavailable": "red", "error": "red"}.get(e.status, "yellow")
        n = len(e.findings)
        suffix = (
            f" ({n} finding{'s' if n != 1 else ''})" if e.status == "ran" else (f" - {e.detail}" if e.detail else "")
        )
        click.secho(f"  {e.engine:<10} {e.status}{suffix}", fg=color)
    findings = report.findings
    if not findings:
        click.secho("  no findings", fg="green")
        return
    by_sev: dict[str, int] = {}
    for f in findings:
        by_sev[f.severity] = by_sev.get(f.severity, 0) + 1
    click.echo("  severity: " + "  ".join(f"{k}={v}" for k, v in sorted(by_sev.items())))
    g = gate(report, baseline, threshold)
    if g.blocking:
        click.secho(f"  NEW ≥{threshold} (would block publish): {len(g.blocking)}", fg="red", bold=True)
        for f in g.blocking[:20]:
            loc = f"{f.package} {f.version}" if f.category == "dep" else f"{f.path}:{f.line}"
            click.echo(f"    [{f.severity}] {f.engine} {f.identifier}  {loc}")
    else:
        accepted = len(findings)
        click.secho(f"  no NEW ≥{threshold} findings ({accepted} known/accepted)", fg="green")
    if g.stale:
        click.secho(
            f"  {len(g.stale)} stale accepted identit{'ies' if len(g.stale) != 1 else 'y'}"
            " (no live finding matches; run --prune-stale to drop):",
            fg="yellow",
        )
        for identity in g.stale[:20]:
            click.echo(f"    {identity}")
        if len(g.stale) > 20:
            click.echo(f"    ... and {len(g.stale) - 20} more")
