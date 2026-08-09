"""Reporting, derived staleness, and the regression-vs-baseline review gate.

Staleness is never persisted: it is derived from the live tree on every read
so ``report``, ``status``, ``gate`` and ``accept-baseline`` always agree with
the current code rather than with the tree as it stood at ingest time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import click

from .model import MIN_CONFIDENCE_DEFAULT, SEVERITY_ORDER, ReviewFinding, meets, normalize_evidence


def derive_stale(findings: list[ReviewFinding], root: Path) -> set[str]:
    """Identities whose evidence no longer exists in the live tree.

    A finding is stale when its file is gone, or when the full-tier evidence
    excerpt (whitespace-normalized) no longer occurs in the file. Without an
    excerpt (committed-only load on a fresh clone) only the file-missing check
    applies: a finding we cannot probe stays active rather than silently
    dropping out of the gate.
    """
    stale: set[str] = set()
    file_cache: dict[str, str | None] = {}
    for f in findings:
        text = file_cache.get(f.path, "")
        if text == "":
            fp = root / f.path
            try:
                text = normalize_evidence(fp.read_text(encoding="utf-8"))
            except OSError, UnicodeDecodeError:
                text = None
            file_cache[f.path] = text
        if text is None:
            stale.add(f.identity())
            continue
        if f.excerpt and normalize_evidence(f.excerpt) not in text:
            stale.add(f.identity())
    return stale


@dataclass
class ReviewGate:
    passed: bool
    blocking: list[ReviewFinding] = field(default_factory=list)


def gate(
    findings: list[ReviewFinding],
    baseline: set[str],
    threshold: str,
    *,
    min_confidence: int = MIN_CONFIDENCE_DEFAULT,
    stale: set[str] | None = None,
) -> ReviewGate:
    """Regression-only: block NEW (non-baseline), non-stale, confident findings
    at or above ``threshold``."""
    stale = stale or set()
    blocking = [
        f
        for f in findings
        if f.identity() not in baseline
        and f.identity() not in stale
        and f.confidence >= min_confidence
        and meets(f.severity, threshold)
    ]
    return ReviewGate(passed=not blocking, blocking=blocking)


def build(doc: dict | None, findings: list[ReviewFinding], baseline: set[str], stale: set[str]) -> dict:
    """JSON projection for ``--json`` consumers (orchestrators, dashboards)."""
    by_sev: dict[str, int] = {}
    by_cat: dict[str, int] = {}
    for f in findings:
        if f.identity() in stale:
            continue
        by_sev[f.severity] = by_sev.get(f.severity, 0) + 1
        by_cat[f.category] = by_cat.get(f.category, 0) + 1
    rows = []
    for f in findings:
        d = f.full()
        d["identity"] = f.identity()
        d["stale"] = f.identity() in stale
        d["baseline"] = f.identity() in baseline
        rows.append(d)
    return {
        "repo": (doc or {}).get("repo", ""),
        "reviewed_at": (doc or {}).get("reviewed_at", ""),
        "runs": (doc or {}).get("runs", []),
        "summary": {
            "open": len(findings) - len(stale),
            "stale": len(stale),
            "baseline": len(baseline & {f.identity() for f in findings}),
            "by_severity": by_sev,
            "by_category": by_cat,
            "prior_contradicted": sum(1 for f in findings if f.prior_contradicted and f.identity() not in stale),
        },
        "findings": rows,
    }


def render_human(doc: dict | None, findings: list[ReviewFinding], baseline: set[str], stale: set[str]) -> None:
    repo = (doc or {}).get("repo", "?")
    click.secho(f"review: {repo}", bold=True)
    if doc:
        click.echo(f"  last run: {doc.get('reviewed_at', '?')}  model: {doc.get('model', '?')}")
    if not findings:
        click.secho("  no findings", fg="green")
        return
    order = sorted(SEVERITY_ORDER, key=lambda s: -SEVERITY_ORDER[s])
    for sev in order:
        group = [f for f in findings if f.severity == sev]
        if not group:
            continue
        click.secho(f"  {sev} ({len(group)})", bold=True)
        for f in sorted(group, key=lambda f: (f.path, f.finding_id)):
            marks = "".join(
                [
                    " [baseline]" if f.identity() in baseline else "",
                    " [stale]" if f.identity() in stale else "",
                    " [prior-contradicted]" if f.prior_contradicted else "",
                ]
            )
            title = f.title or f.finding_id
            click.echo(f"    {f.path}:{f.line}  {title}  (conf {f.confidence}/10){marks}")
            if f.excerpt:
                click.echo(f"      > {normalize_evidence(f.excerpt)[:140]}")
