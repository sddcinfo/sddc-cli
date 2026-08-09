"""`sddc claude` - local Claude Code / multi-agent usage analytics.

Two purely-local views (nothing is uploaded anywhere):

* ``sddc claude usage`` - per-day token/cost from ``ccusage``. ccusage aggregates
  *all* agents on the machine (Claude + codex + gemini + local Qwen), so the
  totals are cross-agent; narrow with ``--agent``.
* ``sddc claude sessions`` - per-session detail parsed from the local
  ``~/.claude/projects`` JSONL. Those files only hold Claude Code conversations,
  so this view is Claude-only and needs no ccusage.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import click

from sddc.output import SddcError, get_json_mode
from sddc.tools import claude_usage as cu

# ── Shared helpers ──────────────────────────────────────────────────────────


def _parse_yyyymmdd(value: str, jm: bool) -> date:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        raise SddcError(f"invalid date {value!r}: expected YYYYMMDD", json_mode=jm)


def _window(days: int, since: str | None, until: str | None, jm: bool) -> tuple[str, str, str, str]:
    """Return (since_yyyymmdd, until_yyyymmdd, since_iso, until_iso)."""
    today = datetime.now().date()
    until_d = _parse_yyyymmdd(until, jm) if until else today
    since_d = _parse_yyyymmdd(since, jm) if since else until_d - timedelta(days=max(days, 1) - 1)
    if since_d > until_d:
        raise SddcError(f"--since ({since_d}) is after --until ({until_d})", json_mode=jm)
    return since_d.strftime("%Y%m%d"), until_d.strftime("%Y%m%d"), since_d.isoformat(), until_d.isoformat()


def _render_table(columns: list[tuple[str, str]], rows: list[list[str]], footer: list[str] | None = None) -> None:
    """Print an aligned table. columns = [(header, 'l'|'r'), ...]."""
    headers = [c[0] for c in columns]
    aligns = [c[1] for c in columns]
    all_rows = [*rows, footer] if footer else rows
    widths = [len(h) for h in headers]
    for row in all_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def line(cells: list[str]) -> str:
        out = []
        for cell, w, a in zip(cells, widths, aligns, strict=False):
            out.append(cell.rjust(w) if a == "r" else cell.ljust(w))
        return "  ".join(out).rstrip()

    click.echo(line(headers))
    click.echo("  ".join("-" * w for w in widths))
    for row in rows:
        click.echo(line(row))
    if footer:
        click.echo("  ".join("-" * w for w in widths))
        click.echo(line(footer))


def _agents_label(models: list[str]) -> str:
    return "+".join(sorted({cu.agent_of(m) for m in models})) or "-"


def _cache(row: dict) -> int:
    return row.get("cacheCreationTokens", 0) + row.get("cacheReadTokens", 0)


# ── Group ───────────────────────────────────────────────────────────────────


@click.group("claude")
def claude() -> None:
    """Local Claude Code / multi-agent usage analytics (no upload).

    \b
    usage     cross-agent daily token + cost (via ccusage: Claude/codex/gemini/Qwen)
    sessions  per-session detail from local ~/.claude/projects JSONL (Claude Code only)
    """


@claude.command("usage")
@click.option(
    "--days", "-d", type=int, default=7, show_default=True, help="Days back from today (ignored if --since given)."
)
@click.option("--since", "-s", default=None, help="Start date YYYYMMDD.")
@click.option("--until", "-u", default=None, help="End date YYYYMMDD (default: today).")
@click.option(
    "--agent",
    type=click.Choice(["all", "claude", "codex", "gemini", "qwen"]),
    default="all",
    show_default=True,
    help="Filter to one agent's models.",
)
@click.option("--by-model", "by_model", is_flag=True, help="One row per model instead of per day.")
@click.pass_context
def usage_cmd(ctx, days: int, since: str | None, until: str | None, agent: str, by_model: bool) -> None:
    """Per-day token + cost summary (cross-agent via ccusage)."""
    jm = get_json_mode(ctx)
    since_ymd, until_ymd, since_iso, until_iso = _window(days, since, until, jm)

    try:
        prefix = cu.resolve_ccusage()
        data = cu.run_ccusage_daily(prefix, since_ymd, until_ymd)
        cu.validate_daily_schema(data)
    except RuntimeError as e:
        raise SddcError(str(e), json_mode=jm)

    rng = {"since": since_iso, "until": until_iso}

    if by_model:
        rows, totals = cu.summarize_by_model(data, agent)
        if jm:
            click.echo(
                json.dumps({"range": rng, "agent": agent, "by": "model", "models": rows, "totals": totals}, indent=2)
            )
            return
        _emit_usage_human(rng, agent, totals, by_model=True, rows=rows)
        return

    rows, totals = cu.summarize_daily(data, agent)
    if jm:
        click.echo(json.dumps({"range": rng, "agent": agent, "by": "day", "days": rows, "totals": totals}, indent=2))
        return
    _emit_usage_human(rng, agent, totals, by_model=False, rows=rows)


def _emit_usage_human(rng: dict, agent: str, totals: dict, by_model: bool, rows: list[dict]) -> None:
    scope = "all agents" if agent == "all" else agent
    click.echo(f"Claude usage - {rng['since']} to {rng['until']} ({scope})")
    click.echo()
    if not rows:
        click.echo("No usage in this range.")
        return

    if by_model:
        columns = [
            ("Model", "l"),
            ("Agent", "l"),
            ("In", "r"),
            ("Out", "r"),
            ("Cache", "r"),
            ("Total", "r"),
            ("Cost", "r"),
        ]
        table = [
            [
                r["model"],
                r["agent"],
                cu.fmt_tokens(r["inputTokens"]),
                cu.fmt_tokens(r["outputTokens"]),
                cu.fmt_tokens(_cache(r)),
                cu.fmt_tokens(r["totalTokens"]),
                cu.fmt_cost(r["cost"]),
            ]
            for r in rows
        ]
        footer = [
            "Total",
            "",
            cu.fmt_tokens(totals["inputTokens"]),
            cu.fmt_tokens(totals["outputTokens"]),
            cu.fmt_tokens(_cache(totals)),
            cu.fmt_tokens(totals["totalTokens"]),
            cu.fmt_cost(totals["cost"]),
        ]
    else:
        columns = [
            ("Date", "l"),
            ("In", "r"),
            ("Out", "r"),
            ("Cache", "r"),
            ("Total", "r"),
            ("Cost", "r"),
            ("Agents", "l"),
        ]
        table = [
            [
                r["date"],
                cu.fmt_tokens(r["inputTokens"]),
                cu.fmt_tokens(r["outputTokens"]),
                cu.fmt_tokens(_cache(r)),
                cu.fmt_tokens(r["totalTokens"]),
                cu.fmt_cost(r["cost"]),
                _agents_label(r["models"]),
            ]
            for r in rows
        ]
        footer = [
            "Total",
            cu.fmt_tokens(totals["inputTokens"]),
            cu.fmt_tokens(totals["outputTokens"]),
            cu.fmt_tokens(_cache(totals)),
            cu.fmt_tokens(totals["totalTokens"]),
            cu.fmt_cost(totals["cost"]),
            "",
        ]

    _render_table(columns, table, footer)


@claude.command("sessions")
@click.option(
    "--days", "-d", type=int, default=7, show_default=True, help="Days back from today (ignored if --since given)."
)
@click.option("--since", "-s", default=None, help="Start date YYYYMMDD.")
@click.option("--until", "-u", default=None, help="End date YYYYMMDD (default: today).")
@click.option("--project", "-p", default=None, help="Filter to project name (substring).")
@click.option(
    "--idle-minutes", type=int, default=5, show_default=True, help="Gaps longer than this count as idle, not active."
)
@click.option("--limit", type=int, default=30, show_default=True, help="Max rows to show (0 = all).")
@click.pass_context
def sessions_cmd(
    ctx, days: int, since: str | None, until: str | None, project: str | None, idle_minutes: int, limit: int
) -> None:
    """Per-session duration, active time, messages, tools, tokens (local Claude Code)."""
    jm = get_json_mode(ctx)
    _, _, since_iso, until_iso = _window(days, since, until, jm)

    sessions = cu.scan_sessions(cu.CLAUDE_PROJECTS_DIR, since_iso, until_iso, project, idle_minutes)
    sessions.sort(key=lambda s: (s.last_active, s.started), reverse=True)
    shown = sessions if limit <= 0 else sessions[:limit]

    rng = {"since": since_iso, "until": until_iso}
    totals = {
        "sessions": len(sessions),
        "durationMins": sum(s.duration_mins for s in sessions),
        "activeMins": sum(s.active_mins for s in sessions),
        "messages": sum(s.messages for s in sessions),
        "tokens": sum(s.tokens for s in sessions),
    }

    if jm:
        from dataclasses import asdict

        click.echo(
            json.dumps(
                {"range": rng, "idleMinutes": idle_minutes, "sessions": [asdict(s) for s in shown], "totals": totals},
                indent=2,
            )
        )
        return

    click.echo(f"Claude Code sessions - {since_iso} to {until_iso}  (active = gaps ≤ {idle_minutes}m)")
    click.echo()
    if not sessions:
        click.echo("No sessions in this range.")
        return

    columns = [
        ("Project", "l"),
        ("Started", "l"),
        ("Duration", "r"),
        ("Active", "r"),
        ("Msgs", "r"),
        ("Tools", "r"),
        ("Tokens", "r"),
        ("Model", "l"),
    ]
    table = [
        [
            s.project,
            s.started,
            cu.fmt_duration(s.duration_mins),
            cu.fmt_duration(s.active_mins),
            str(s.messages),
            str(s.tool_calls),
            cu.fmt_tokens(s.tokens),
            s.top_model or "-",
        ]
        for s in shown
    ]
    footer = [
        f"Total ({totals['sessions']})",
        "",
        cu.fmt_duration(totals["durationMins"]),
        cu.fmt_duration(totals["activeMins"]),
        str(totals["messages"]),
        "",
        cu.fmt_tokens(totals["tokens"]),
        "",
    ]
    _render_table(columns, table, footer)
    if limit > 0 and len(sessions) > limit:
        click.echo()
        click.echo(f"(showing {limit} of {len(sessions)} - use --limit 0 for all)")
