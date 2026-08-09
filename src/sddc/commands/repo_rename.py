"""``sddc repo rename-check`` - detect GitHub repo renames and report the
local remote-URL drift to fix.

When a repo is renamed on GitHub the old URL keeps working via a 301
redirect, so a stale local ``origin`` fetches and pushes silently against
the new repo under the old name - nothing visibly breaks, which is exactly
why the drift is easy to miss. This command compares each clone's
configured remote(s) against the repo's *current canonical* ``full_name``
on GitHub (``gh`` follows the rename redirect and returns the new name) and
reports - or with ``--fix`` applies - the ``git remote set-url`` needed to
realign.

Run it after repos are renamed on GitHub (e.g. from another machine) to see
what this checkout needs. Directory renames are intentionally NOT automated:
the repos/ convention deliberately strips the ``-private`` suffix from dir
names, so a dir-vs-repo-name diff is expected, not drift. Requires ``gh``
auth - run inside the sddcinfo zone.

Git and ``gh`` go through the :mod:`sddc.commands.release_two_repo` seam
surface (``r2r._git`` / ``r2r._gh``), so the same monkeypatch points the
two-repo release tests use cover this command too.
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from sddc.commands import release_two_repo as r2r
from sddc.creds import find_repo_root
from sddc.output import SddcError, get_json_mode
from sddc.tools.repo_stats import _norm, is_git_repo

_DRIFT_STATUSES = frozenset({"RENAMED", "MISSING", "UNPARSEABLE"})


def _discover_repos(repo_root: Path) -> list[tuple[str, Path]]:
    """Every standalone git repo under ``repos/`` plus the monorepo root."""
    repos: list[tuple[str, Path]] = []
    repos_dir = repo_root / "repos"
    if repos_dir.is_dir():
        for child in sorted(repos_dir.iterdir()):
            if child.is_dir() and is_git_repo(child):
                repos.append((child.name, child))
    if is_git_repo(repo_root):
        repos.append((repo_root.name, repo_root))
    return repos


def _list_remotes(path: Path) -> list[str]:
    res = r2r._git(path, "remote", check=False)
    return [r for r in res.stdout.split() if r] if res.returncode == 0 else []


def _https_url(full_name: str) -> str:
    return f"https://github.com/{full_name}.git"


def _check_remote(repo: str, path: Path, remote: str) -> dict:
    """Resolve one remote's canonical name and classify any drift."""
    url = r2r._remote_url(path, remote)
    row = {
        "repo": repo,
        "path": str(path),
        "remote": remote,
        "url": url,
        "configured": None,
        "canonical": None,
        "status": "OK",
        "fix": None,
    }
    if not url:
        row["status"] = "UNPARSEABLE"
        return row
    try:
        owner, name = r2r._parse_owner_repo(url)
    except click.ClickException:
        row["status"] = "UNPARSEABLE"
        return row
    configured = f"{owner}/{name}"
    row["configured"] = configured
    meta = r2r._gh_api_json(f"/repos/{owner}/{name}")
    if not isinstance(meta, dict):
        # 404 / inaccessible (or private-plan 403, per _gh_api_json)
        row["status"] = "MISSING"
        return row
    canonical = meta.get("full_name")
    row["canonical"] = canonical
    if canonical and canonical != configured:
        row["status"] = "RENAMED"
        row["fix"] = _https_url(canonical)
    return row


def _check(repos: list[tuple[str, Path]]) -> list[dict]:
    rows: list[dict] = []
    for repo, path in repos:
        for remote in _list_remotes(path):
            rows.append(_check_remote(repo, path, remote))
    return rows


def _apply_fixes(rows: list[dict]) -> int:
    fixed = 0
    for r in rows:
        if r["status"] == "RENAMED" and r["fix"]:
            r2r._git(Path(r["path"]), "remote", "set-url", r["remote"], r["fix"])
            r["status"] = "FIXED"
            fixed += 1
    return fixed


def _emit_table(rows: list[dict]) -> None:
    cols = ["Repo", "Remote", "Status", "Configured", "Canonical", "Suggested fix"]
    table = [
        [
            r["repo"],
            r["remote"],
            r["status"],
            r["configured"] or "-",
            r["canonical"] or "-",
            (f"git remote set-url {r['remote']} {r['fix']}" if r["fix"] else "-"),
        ]
        for r in rows
    ]
    widths = [len(c) for c in cols]
    for row in table:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    line = lambda cells: "  ".join(c.ljust(widths[i]) for i, c in enumerate(cells)).rstrip()  # noqa: E731
    click.echo(line(cols))
    click.echo("  ".join("-" * w for w in widths))
    for row in table:
        click.echo(line(row))


@click.command("rename-check")
@click.argument("names", nargs=-1)
@click.option("--fix", is_flag=True, help="Apply `git remote set-url` for every RENAMED remote.")
@click.pass_context
def rename_check(ctx: click.Context, names: tuple[str, ...], fix: bool) -> None:
    """Detect GitHub repo renames and report (or --fix) stale local remote URLs.

    \b
    Examples:
      sddc repo rename-check                 # check every repo + remote
      sddc repo rename-check meeting-scribe  # narrow to one repo
      sddc repo rename-check --fix           # realign any renamed remote

    Exits non-zero if RENAMED drift remains unfixed (so it gates scripts).
    """
    jm = get_json_mode(ctx)

    repo_root = find_repo_root()
    repos = _discover_repos(repo_root)
    if not repos:
        raise SddcError(f"no git repositories found under {repo_root}", json_mode=jm)
    if names:
        wanted = {_norm(n) for n in names}
        repos = [(n, p) for (n, p) in repos if _norm(n) in wanted]
        if not repos:
            raise SddcError(f"no repos matched: {', '.join(names)}", json_mode=jm)

    rows = _check(repos)
    fixed = _apply_fixes(rows) if fix else 0

    if jm:
        click.echo(json.dumps({"rows": rows, "fixed": fixed}, indent=2))
    else:
        _emit_table(rows)
        renamed = [r for r in rows if r["status"] == "RENAMED"]
        missing = [r for r in rows if r["status"] in ("MISSING", "UNPARSEABLE")]
        click.echo()
        if fixed:
            click.echo(f"realigned {fixed} remote(s).")
        if renamed:
            click.echo(f"{len(renamed)} renamed remote(s) need fixing - re-run with --fix.")
        if missing:
            click.echo(f"{len(missing)} remote(s) unresolved (missing/unparseable) - check manually.", err=True)
        if not renamed and not missing:
            click.echo("all remotes point at their canonical names.")

    if any(r["status"] in _DRIFT_STATUSES for r in rows):
        ctx.exit(1)
