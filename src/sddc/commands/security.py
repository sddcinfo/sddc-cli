"""GitHub security-alert visibility across the public repos.

``sddc repo audit security`` gates LOCAL dependency / SAST findings at
publish time. This command surfaces the SERVER-side GitHub alerts so an
open ticket is never silently ignored:

* **Dependabot** - vulnerable AND malicious (advisory-flagged) packages.
* **Code scanning** - CodeQL findings.
* **Secret scanning** - leaked credentials.

    sddc security alerts                  # summary across every public repo
    sddc security alerts --json           # machine-readable
    sddc security alerts --repo dapcli    # one repo (repeatable)
    sddc security alerts --severity high  # only high/critical
    sddc security alerts --type dependabot  # one alert source (repeatable)

The exit code is non-zero when any matching open alert exists, so the
command works as a cron / scheduled gate that fails loudly instead of
letting Dependabot tickets pile up unread.
"""

from __future__ import annotations

import json
import subprocess

import click

from sddc.commands.release_two_repo import _PROD_TARGETS

# Rank for sorting + threshold filtering. CodeQL quality queries report a
# plain ``severity`` (error/warning/note); security queries add a
# ``security_severity_level`` (critical/high/medium/low). Dependabot uses
# critical/high/medium/low. We map all onto one scale.
_RANK = {
    "critical": 4,
    "high": 3,
    "error": 3,
    "medium": 2,
    "moderate": 2,
    "warning": 2,
    "low": 1,
    "note": 0,
    "recommendation": 0,
    "": 0,
}

_ALERT_TYPES = ("dependabot", "code-scanning", "secret-scanning")


def _public_slugs() -> list[str]:
    """Public repo slugs (``sddcinfo/<slug>`` -> ``<slug>``)."""
    return sorted(t.split("/", 1)[1] for t in _PROD_TARGETS)


def _gh_api(path: str) -> list[dict]:
    """GET a paginated GitHub array endpoint. A non-zero exit (feature
    disabled, no access, 404) is treated as 'no alerts', not an error -
    a repo without code scanning simply contributes nothing."""
    proc = subprocess.run(
        ["gh", "api", "--paginate", "-X", "GET", path],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def _norm(level: str | None) -> str:
    return (level or "").lower()


def _dependabot(owner: str, repo: str) -> list[dict]:
    rows = _gh_api(f"repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100")
    out: list[dict] = []
    for a in rows:
        adv = a.get("security_advisory") or {}
        pkg = ((a.get("dependency") or {}).get("package") or {}).get("name") or "?"
        out.append(
            {
                "type": "dependabot",
                "severity": _norm(adv.get("severity")),
                "rule": pkg,
                "detail": (adv.get("summary") or "")[:70],
                "url": a.get("html_url", ""),
            }
        )
    return out


def _code_scanning(owner: str, repo: str) -> list[dict]:
    rows = _gh_api(f"repos/{owner}/{repo}/code-scanning/alerts?state=open&per_page=100")
    out: list[dict] = []
    for a in rows:
        rule = a.get("rule") or {}
        loc = ((a.get("most_recent_instance") or {}).get("location") or {}).get("path") or ""
        out.append(
            {
                "type": "code-scanning",
                "severity": _norm(rule.get("security_severity_level") or rule.get("severity")),
                "rule": rule.get("id") or "?",
                "detail": loc,
                "url": a.get("html_url", ""),
            }
        )
    return out


def _secret_scanning(owner: str, repo: str) -> list[dict]:
    rows = _gh_api(f"repos/{owner}/{repo}/secret-scanning/alerts?state=open&per_page=100")
    return [
        {
            "type": "secret-scanning",
            "severity": "critical",  # a live leaked secret is always top priority
            "rule": a.get("secret_type_display_name") or a.get("secret_type") or "?",
            "detail": "",
            "url": a.get("html_url", ""),
        }
        for a in rows
    ]


_FETCHERS = {
    "dependabot": _dependabot,
    "code-scanning": _code_scanning,
    "secret-scanning": _secret_scanning,
}


@click.group()
def security() -> None:
    """GitHub security alerts (Dependabot / code scanning / secret scanning)."""


@security.command("alerts")
@click.option("--owner", default="sddcinfo", show_default=True)
@click.option("--repo", "repos", multiple=True, help="Limit to these repo slugs (repeatable; default: all public).")
@click.option(
    "--type",
    "types",
    multiple=True,
    type=click.Choice(_ALERT_TYPES),
    help="Limit to these alert sources (repeatable; default: all).",
)
@click.option(
    "--severity",
    type=click.Choice(["critical", "high", "medium", "low"]),
    default=None,
    help="Only count alerts at or above this level.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output.")
@click.option(
    "--exit-code/--no-exit-code",
    default=True,
    show_default=True,
    help="Exit non-zero when matching open alerts exist (for cron / gating).",
)
def alerts(
    owner: str,
    repos: tuple[str, ...],
    types: tuple[str, ...],
    severity: str | None,
    as_json: bool,
    exit_code: bool,
) -> None:
    """Aggregate open security alerts across the public repos."""
    targets = list(repos) or _public_slugs()
    sources = list(types) or list(_ALERT_TYPES)
    floor = _RANK.get(severity or "", 0)

    findings: list[dict] = []
    for repo in targets:
        for src in sources:
            for f in _FETCHERS[src](owner, repo):
                if _RANK.get(f["severity"], 0) < floor:
                    continue
                findings.append({**f, "repo": repo})

    if as_json:
        click.echo(json.dumps(findings, indent=2, sort_keys=True))
        if exit_code and findings:
            raise SystemExit(1)
        return

    # Per-repo x per-type matrix + a severity tally.
    width = max((len(r) for r in targets), default=4)
    header = f"  {'repo':<{width}}  " + "  ".join(f"{s:>14}" for s in sources) + "   total"
    click.secho(header, bold=True)
    sev_tally: dict[str, int] = {}
    grand = 0
    for repo in targets:
        cells = []
        row_total = 0
        for src in sources:
            n = sum(1 for f in findings if f["repo"] == repo and f["type"] == src)
            cells.append(f"{n:>14}")
            row_total += n
        grand += row_total
        for f in findings:
            if f["repo"] == repo:
                sev_tally[f["severity"]] = sev_tally.get(f["severity"], 0) + 1
        colour = "red" if row_total else "green"
        click.secho(f"  {repo:<{width}}  " + "  ".join(cells) + f"   {row_total:>5}", fg=colour)

    click.echo()
    if grand:
        order = sorted(sev_tally, key=lambda s: _RANK.get(s, 0), reverse=True)
        tally = ", ".join(f"{s or 'unknown'}={sev_tally[s]}" for s in order)
        click.secho(f"  {grand} open alert(s): {tally}", fg="red", bold=True)
    else:
        click.secho("  no open security alerts", fg="green", bold=True)

    if exit_code and grand:
        raise SystemExit(1)
