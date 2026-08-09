"""`sddc repo stats` - local "nerd stats" across the project's repositories.

Everything is computed from the working tree + ``git`` metadata; nothing is
uploaded. With no arguments it reports every repo under ``repos/`` plus the
``sddc-cli/`` subtree of this monorepo; positional names narrow the set.
"""

from __future__ import annotations

import json

import click

from sddc.creds import find_repo_root
from sddc.output import SddcError, get_json_mode
from sddc.tools import repo_stats as rs

# ── table helper (same shape as commands/claude_usage.py) ────────────────────


def _render_table(columns: list[tuple[str, str]], rows: list[list[str]], footer: list[str] | None = None) -> None:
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


def _sort_key(sort: str):
    if sort == "commits":
        return lambda r: -r.get("commits", 0)
    if sort == "name":
        return lambda r: r.get("name", "")
    if sort == "age":
        return lambda r: -r.get("age_days", 0)
    return lambda r: -r.get("total_lines", 0)  # loc (default)


def _fmt_churn(churn: dict) -> str:
    return f"+{rs.fmt_lines(churn.get('added', 0))}/-{rs.fmt_lines(churn.get('deleted', 0))}"


# ── group + command ──────────────────────────────────────────────────────────


@click.group("repo")
def repo() -> None:
    """Repository analytics (purely local).

    \b
    stats  git + line-count nerd stats across all repos (or named ones)
    """


@repo.command("stats")
@click.argument("names", nargs=-1)
@click.option("--churn", is_flag=True, help="Also sum added/deleted lines over full history (slow).")
@click.option("--languages", "-L", is_flag=True, help="Show a per-repo language breakdown.")
@click.option("--top", type=int, default=6, show_default=True, help="Max languages per repo in --languages view.")
@click.option(
    "--sort",
    type=click.Choice(["loc", "commits", "name", "age"]),
    default="loc",
    show_default=True,
    help="Sort order for the comparison table.",
)
@click.option("--strict", is_flag=True, help="Abort on the first repo that can't be inspected (default: skip + warn).")
@click.pass_context
def stats_cmd(ctx, names: tuple[str, ...], churn: bool, languages: bool, top: int, sort: str, strict: bool) -> None:
    """Per-repo commits, authors, files, lines-of-code, tests, age, and more."""
    jm = get_json_mode(ctx)

    try:
        repo_root = find_repo_root()
        targets = rs.discover_targets(repo_root)
        if not targets:
            raise rs.RepoStatsError(f"no repositories found under {repo_root}")
        targets = rs.resolve_targets(targets, names)
        report = rs.build_report(targets, churn=churn, strict=strict)
    except rs.RepoStatsError as e:
        raise SddcError(str(e), json_mode=jm) from e

    totals = report.totals()

    if jm:
        click.echo(json.dumps({"repos": report.repos, "totals": totals}, indent=2))
        return

    _emit_human(report, totals, churn=churn, languages=languages, top=top, sort=sort)


def _emit_human(report: rs.Report, totals: dict, *, churn: bool, languages: bool, top: int, sort: str) -> None:
    ok = sorted(report.ok_repos(), key=_sort_key(sort))
    skipped = [r for r in report.repos if r.get("skipped")]

    if ok:
        columns = [
            ("Repo", "l"),
            ("Commits", "r"),
            ("Authors", "r"),
            ("Files", "r"),
            ("LOC", "r"),
            ("Code", "r"),
            ("Tests", "r"),
            ("Age", "r"),
            ("Last commit", "l"),
            ("Branch", "l"),
        ]
        if churn:
            columns.insert(7, ("Churn", "r"))

        table = []
        for r in ok:
            row = [
                r["name"],
                rs.fmt_int(r["commits"]),
                rs.fmt_int(r["authors"]),
                rs.fmt_int(r["files"]),
                rs.fmt_lines(r["total_lines"]),
                rs.fmt_lines(r["code_lines"]),
                rs.fmt_int(r["tests"]),
                rs.fmt_age(r["age_days"]),
                r.get("last_commit") or "-",
                r.get("branch") or "-",
            ]
            if churn:
                row.insert(7, _fmt_churn(r.get("churn", {})))
            table.append(row)

        footer = [
            f"Total ({totals['repos']})",
            rs.fmt_int(totals["commits"]),
            "",
            rs.fmt_int(totals["files"]),
            rs.fmt_lines(totals["total_lines"]),
            rs.fmt_lines(totals["code_lines"]),
            rs.fmt_int(totals["tests"]),
            "",
            "",
            "",
        ]
        if churn:
            footer.insert(7, _fmt_churn(totals.get("churn", {})))

        _render_table(columns, table, footer)
    else:
        click.echo("No repositories to report.")

    for r in skipped:
        click.echo(f"  skipped: {r['name']} ({r.get('error', 'unknown error')})", err=True)

    if languages:
        for r in ok:
            click.echo()
            note = (
                f"{rs.fmt_int(r['files'])} files "
                f"({rs.fmt_int(r['text_files'])} text, {rs.fmt_int(r['binary_files'])} binary, "
                f"{rs.fmt_int(r['symlinks'])} symlink) · {rs.fmt_lines(r['total_lines'])} LOC"
            )
            click.echo(f"{r['name']} - {note}")
            langs = r["languages"][: top if top > 0 else None]
            if not langs:
                click.echo("  (no counted lines)")
                continue
            lang_cols = [("Language", "l"), ("Files", "r"), ("Lines", "r")]
            lang_rows = [[ln["language"], rs.fmt_int(ln["files"]), rs.fmt_int(ln["lines"])] for ln in langs]
            _render_table(lang_cols, lang_rows)
            remaining = len(r["languages"]) - len(langs)
            if remaining > 0:
                click.echo(f"  (+{remaining} more - use --top 0 for all)")
