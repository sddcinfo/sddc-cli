"""Render the audit findings into human / JSON reports.

Reads from the richest available cache tier (full cache, which carries prose, is
preferred for human output; the committed tier still renders, just without
rationale text).
"""

from __future__ import annotations

import click

from . import store


def oversized(records: list[store.FileRecord]) -> list[tuple[str, int]]:
    """``(path, line_count)`` for every file over the house line ceiling,
    largest first - the break-down plan's work-list."""
    out = []
    for r in records:
        for f in r.findings:
            if f.kind == "oversized-file":
                out.append((r.path, f.line))
                break
    return sorted(out, key=lambda t: t[1], reverse=True)


def summarize(records: list[store.FileRecord], sweep: dict | None = None) -> dict:
    by_action: dict[str, int] = {}
    by_class: dict[str, int] = {}
    pending = 0
    for r in records:
        by_action[r.recommendation.action] = by_action.get(r.recommendation.action, 0) + 1
        by_class[r.classification] = by_class.get(r.classification, 0) + 1
        if r.ai_state == "pending":
            pending += 1
    return {
        "files": len(records),
        "ai_pending": pending,
        "by_action": by_action,
        "by_classification": by_class,
        "oversized": len(oversized(records)),
        "stale_versions": sum(1 for r in records for f in r.findings if f.kind == "software-version"),
        "doc_issues": sum(1 for r in records for f in r.findings if f.kind == "doc-accuracy"),
        "sweep": sweep or {},
    }


def build(records: list[store.FileRecord], *, action: str | None = None, sweep: dict | None = None) -> dict:
    rows = []
    for r in sorted(records, key=lambda x: x.path):
        if action and r.recommendation.action != action:
            continue
        if not action and r.recommendation.action == "keep" and not r.findings:
            continue
        rows.append(
            {
                "path": r.path,
                "classification": r.classification,
                "action": r.recommendation.action,
                "confidence": r.recommendation.confidence,
                "reason_code": r.recommendation.reason_code,
                "rationale": r.recommendation.rationale,
                "ai_state": r.ai_state,
                "entrypoint_signals": sorted(r.entrypoint_signals),
                "codex": {"agree": r.codex_verdict.agree, "reason": r.codex_verdict.reason},
                "findings": [
                    {"kind": f.kind, "line": f.line, "rule_id": f.rule_id, "source": f.source, "text": f.text}
                    for f in r.findings
                ],
            }
        )
    return {"summary": summarize(records, sweep), "rows": rows}


def render_human(report: dict) -> None:
    s = report["summary"]
    click.echo(f"audit report -{s['files']} files, {s['ai_pending']} AI-pending")
    click.echo(f"  actions: {s['by_action']}")
    click.echo(f"  classes: {s['by_classification']}")
    sweep = s.get("sweep") or {}
    if sweep.get("false_delete"):
        click.secho(f"  codex false-delete: {sweep['false_delete']}", fg="red")
    if sweep.get("missed"):
        click.secho(f"  codex missed-cleanup: {sweep['missed']}", fg="yellow")
    for row in report["rows"]:
        agree = row["codex"]["agree"]
        mark = {True: "✓", False: "✗", None: "·"}[agree]
        color = {"delete": "red", "clean": "yellow", "keep": "white"}.get(row["action"], "white")
        click.secho(
            f"  [{mark}] {row['action']:6} {row['path']}  ({row['classification']}, conf={row['confidence']:.2f})",
            fg=color,
        )
        if row["entrypoint_signals"]:
            click.echo(f"        signals: {', '.join(row['entrypoint_signals'])}")
        if row["rationale"]:
            click.echo(f"        why: {row['rationale']}")
        for f in row["findings"][:6]:
            txt = f"  «{f['text']}»" if f["text"] else ""
            click.echo(f"        - {f['kind']} L{f['line']} [{f['rule_id']}]{txt}")
