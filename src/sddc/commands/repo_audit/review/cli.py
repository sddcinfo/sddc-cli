"""``sddc repo audit review`` Click sub-group (deep-review findings store)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import click

from sddc.output import SddcError, get_json_mode

from .. import walk
from . import baseline as baseline_mod
from . import report as report_mod
from . import schema as schema_mod
from . import store as store_mod
from . import worklist as worklist_mod
from .model import MIN_CONFIDENCE_DEFAULT, ReviewFinding, ReviewRun, anchor_of


def _resolve(path: Path | None, jm: bool) -> tuple[Path, str]:
    try:
        return walk.resolve_repo(path or Path.cwd())
    except ValueError as e:
        raise SddcError(str(e), json_mode=jm) from e


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_findings(name: str) -> tuple[dict | None, list[ReviewFinding]]:
    doc = store_mod.load(name)
    return doc, store_mod.findings_of(doc)


@click.group("review")
def review_group() -> None:
    """Deep-review findings store (agent-detected, adversarially verified).

    Persists workflow-produced code-review findings next to the language and
    security tiers: committed enumerated records, gitignored full prose, and a
    regression-only accepted baseline. Informational by default; the ``gate``
    here is NOT wired into the r2r publish gates.
    """


@review_group.command("ingest")
@click.argument("findings_json", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--name", "name_override", default=None, help="Canonical repo name override.")
@click.option("--accept-baseline", is_flag=True, help="Snapshot the merged open findings as the accepted baseline.")
@click.pass_context
def ingest_cmd(ctx, findings_json, path, name_override, accept_baseline) -> None:
    """Validate + merge a workflow findings payload into the review store."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    name = name_override or name
    try:
        payload = json.loads(findings_json.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SddcError(f"invalid JSON in {findings_json}: {e}", json_mode=jm) from e

    errors = schema_mod.validate_run(payload)
    if not errors:
        tracked = set(walk.tracked_files(root))
        errors = schema_mod.validate_paths_tracked(payload, root, tracked)
    if errors:
        if jm:
            click.echo(json.dumps({"ok": False, "errors": errors}, indent=2))
        else:
            click.secho(f"ingest: refusing payload ({len(errors)} error(s))", fg="red")
            for e in errors[:30]:
                click.echo(f"  {e}")
        ctx.exit(1)

    findings = []
    for d in payload["findings"]:
        f = ReviewFinding.from_dict(d)
        f.anchor = f.anchor or anchor_of(f.excerpt)
        f.reviewed_at = f.reviewed_at or payload["reviewed_at"]
        f.model = f.model or payload["model"]
        findings.append(f)
    run = ReviewRun(
        repo=name,
        run_id=str(payload["run_id"]),
        reviewed_at=payload["reviewed_at"],
        model=payload["model"],
        finalized_paths=list(payload["finalized_paths"]),
        metrics=payload["metrics"],
        findings=findings,
    )
    committed_doc, full_doc, stats = store_mod.merge_run(store_mod.load(name), run)
    store_mod.save(name, committed_doc, full_doc)

    if accept_baseline:
        merged = store_mod.findings_of(full_doc)
        stale = report_mod.derive_stale(merged, root)
        live = [f for f in merged if f.identity() not in stale]
        ids = baseline_mod.save_baseline(name, live, run.reviewed_at)
        stats["baseline_accepted"] = len(ids)

    if jm:
        click.echo(json.dumps({"ok": True, "repo": name, **stats}, indent=2))
        return
    click.secho(f"ingest: {name}", fg="green")
    click.echo(
        f"  added={stats['added']} updated={stats['updated']} resolved={stats['resolved']}"
        f" kept={stats['kept']} total={stats['total']}"
    )
    for ident in stats["possible_renames"]:
        click.secho(f"  possible rename of a resolved finding: {ident}", fg="yellow")
    if accept_baseline:
        click.secho(f"  accepted {stats['baseline_accepted']} findings as the baseline", fg="yellow")


@review_group.command("report")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--min-confidence", type=click.IntRange(1, 10), default=None, help="Only findings at/above this score.")
@click.option("--severity", type=click.Choice(["critical", "high", "medium", "low"]), default=None)
@click.option("--category", default=None, help="Only this finding category.")
@click.pass_context
def report_cmd(ctx, path, min_confidence, severity, category) -> None:
    """Render the review findings (staleness derived from the live tree)."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    doc, findings = _load_findings(name)
    if doc is None:
        raise SddcError(f"no review store for {name}; run the deep-review workflow first", json_mode=jm)
    if min_confidence:
        findings = [f for f in findings if f.confidence >= min_confidence]
    if severity:
        findings = [f for f in findings if f.severity == severity]
    if category:
        findings = [f for f in findings if f.category == category]
    stale = report_mod.derive_stale(findings, root)
    base = baseline_mod.load_baseline(name)
    if jm:
        click.echo(json.dumps(report_mod.build(doc, findings, base, stale), indent=2))
    else:
        report_mod.render_human(doc, findings, base, stale)


@review_group.command("status")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.pass_context
def status_cmd(ctx, path) -> None:
    """Counts, last run, baseline size, and new-vs-baseline summary."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    doc, findings = _load_findings(name)
    stale = report_mod.derive_stale(findings, root)
    base = baseline_mod.load_baseline(name)
    built = report_mod.build(doc, findings, base, stale)
    new = [f for f in baseline_mod.new_findings(findings, base) if f.identity() not in stale]
    out = {
        "repo": name,
        "store_exists": doc is not None,
        "runs": len((doc or {}).get("runs", [])),
        "baseline_identities": len(base),
        "new_vs_baseline": len(new),
        "summary": built["summary"],
    }
    if jm:
        click.echo(json.dumps(out, indent=2))
        return
    click.echo(f"review status: {name}")
    click.echo(f"  runs: {out['runs']}  baseline: {out['baseline_identities']}  new vs baseline: {len(new)}")
    click.echo(f"  {built['summary']['by_severity'] or 'no open findings'}  stale: {built['summary']['stale']}")


@review_group.command("accept-baseline")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--name", "name_override", default=None, help="Canonical repo name override.")
@click.option(
    "--include-stale",
    is_flag=True,
    help="Accept EVERY store finding's identity, including stale ones, so the "
    "baseline is a self-sufficient identity ledger that gates without needing "
    "the source tree (e.g. a dependency-free CI check).",
)
@click.pass_context
def accept_baseline_cmd(ctx, path, name_override, include_stale) -> None:
    """Snapshot the current findings as the accepted baseline.

    By default stale findings (evidence no longer in the source) are skipped,
    so they resolve naturally on the next dive. With --include-stale every
    finding identity is recorded, which makes the baseline a complete ledger
    that an excerpt-free identity gate can evaluate anywhere.
    """
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    name = name_override or name
    doc, findings = _load_findings(name)
    if doc is None:
        raise SddcError(f"refusing accept-baseline: no review store for {name}", json_mode=jm)
    stale = report_mod.derive_stale(findings, root)
    accepted = findings if include_stale else [f for f in findings if f.identity() not in stale]
    ids = baseline_mod.save_baseline(name, accepted, _now())
    skipped = 0 if include_stale else len(stale)
    if jm:
        click.echo(json.dumps({"repo": name, "accepted": len(ids), "stale_skipped": skipped}, indent=2))
    else:
        click.secho(f"  accepted {len(ids)} findings as the baseline for {name} ({skipped} stale skipped)", fg="yellow")


@review_group.command("gate")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--threshold", type=click.Choice(["critical", "high", "medium", "low"]), default="high", show_default=True
)
@click.option("--min-confidence", type=click.IntRange(1, 10), default=MIN_CONFIDENCE_DEFAULT, show_default=True)
@click.pass_context
def gate_cmd(ctx, path, threshold, min_confidence) -> None:
    """Informational regression gate: exit 1 on NEW findings >= threshold.

    Deliberately NOT wired into the r2r publish gates; run it manually or from
    the deep-review workflow.
    """
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    doc, findings = _load_findings(name)
    # The store/baseline files are keyed on the canonical slug (auto-sre ->
    # autosre, ppt-craft -> pptcraft), and load() canonicalizes internally, so
    # the gate evaluates the right files. Display that canonical name too (from
    # the loaded doc) so a CI log never reads as if it gated a missing slug.
    display = (doc or {}).get("repo", name)
    stale = report_mod.derive_stale(findings, root)
    base = baseline_mod.load_baseline(name)
    g = report_mod.gate(findings, base, threshold, min_confidence=min_confidence, stale=stale)
    if jm:
        click.echo(
            json.dumps({"repo": display, "passed": g.passed, "blocking": [f.committed() for f in g.blocking]}, indent=2)
        )
    elif g.passed:
        click.secho(
            f"review gate: {display} passed (no NEW >={threshold} at confidence >={min_confidence})", fg="green"
        )
    else:
        click.secho(f"review gate: {display} BLOCKED by {len(g.blocking)} new finding(s):", fg="red")
        for f in g.blocking[:20]:
            click.echo(f"  [{f.severity}] {f.path}:{f.line}  {f.finding_id}  (conf {f.confidence}/10)")
    if not g.passed:
        ctx.exit(1)


@review_group.command("worklist")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option("--max", "max_modules", type=int, default=worklist_mod.DEFAULT_MAX_MODULES, show_default=True)
@click.pass_context
def worklist_cmd(ctx, path, max_modules) -> None:
    """Deterministic churn x criticality x density ranking for dive budgeting."""
    jm = get_json_mode(ctx)
    root, name = _resolve(path, jm)
    wl = worklist_mod.build_worklist(root, name, max_modules=max_modules)
    if jm:
        click.echo(json.dumps(wl, indent=2))
        return
    click.echo(f"worklist: {name}  (deep modules: {len(wl['deep'])}, summary: {len(wl['summary'])})")
    for m in wl["deep"]:
        click.echo(f"  {m['score']:>9.2f}  {m['module']}  ({len(m['files'])} files)")
