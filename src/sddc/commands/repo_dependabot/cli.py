"""``sddc repo dependabot`` Click command group.

The GitHub-side Dependabot lifecycle across an owner's repos: config drift,
open PRs, and alerts. Its local counterpart, ``sddc repo audit deps``, audits
whether our pins are behind the latest upstream release; this group manages the
server side (config, PRs, alerts). Alert acceptance is derived from the
committed security baselines (``.repo-audit/<project>.security.baseline.json``),
never hand-edited on GitHub.
"""

from __future__ import annotations

import difflib
import json

import click

from . import _core, _rules

_ECOSYSTEM_SHORT = {"npm": "npm", "gomod": "go", "github-actions": "ga", "pip": "pip"}


def _resolve_targets(owner: str, repos: tuple[str, ...]) -> tuple[list[dict], list[str]]:
    """Repo metadata for the target set, plus any requested-but-missing slugs."""
    metas = _core.list_owner_repos(owner)
    if not repos:
        return sorted(metas, key=lambda m: m.get("name", "")), []
    by_name = {m.get("name"): m for m in metas}
    wanted = list(repos)
    missing = [r for r in wanted if r not in by_name]
    return [by_name[r] for r in wanted if r in by_name], missing


def _baseline_dir():
    try:
        from sddc.creds import state_root

        return _core.baseline_dir_for(state_root())
    except Exception:
        return None


def _clones() -> dict:
    """Slug -> local clone path, or empty when the state repo is unresolvable."""
    try:
        from sddc.creds import state_root

        return _core.discover_clones(state_root())
    except Exception:
        return {}


def _accepted(baseline_dir, slug: str) -> _core.AcceptedBaseline:
    from pathlib import Path

    if baseline_dir is None:
        return _core.AcceptedBaseline(key=_core.baseline_key(slug), ghsas=frozenset(), accepted_at="")
    return _core.load_accepted_baseline(Path(baseline_dir), slug)


@click.group("dependabot")
def dependabot() -> None:
    """GitHub Dependabot lifecycle (config / PRs / alerts) across the owner's repos.

    \b
    status  standing maintenance gate: config drift, open PRs, open alerts
    ensure  enable vulnerability alerts + write target-branch=dev config
    merge   rebase-merge open Dependabot PRs, oldest first, majors held back

    Counterpart to ``sddc repo audit deps`` (local behind-latest pin audit); this
    group is the GitHub side.
    """


# ── status ───────────────────────────────────────────────────────────────────


@dependabot.command("status")
@click.option("--owner", default="sddcinfo", show_default=True)
@click.option("--repo", "repos", multiple=True, help="Limit to these repo slugs (repeatable; default: all).")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output.")
@click.option(
    "--exit-code/--no-exit-code",
    default=True,
    show_default=True,
    help="Exit non-zero when a gate-failing finding exists (for cron / gating).",
)
@click.option("--max-pr-age-days", type=int, default=7, show_default=True, help="Age above which an open PR gates.")
def status(owner: str, repos: tuple[str, ...], as_json: bool, exit_code: bool, max_pr_age_days: int) -> None:
    """Standing Dependabot maintenance gate across every repo of the owner.

    Reports config drift (missing / wrong-target dependabot.yml), stale open PRs,
    and open alerts, so a Dependabot ticket is never silently left unread. The
    exit code is non-zero when any gate-failing finding exists, so this runs as a
    cron / scheduled gate that fails loudly. Baseline-accepted alerts are surfaced
    as informational, never as a failure.
    """
    baseline_dir = _baseline_dir()
    metas, missing = _resolve_targets(owner, repos)
    now = _core.now_utc()

    statuses: list[dict] = []
    findings: list[dict] = []
    for meta in metas:
        st = _core.collect_repo_status(owner, meta)
        statuses.append(st)
        accepted = _accepted(baseline_dir, st["repo"])
        findings.extend(
            _rules.evaluate_findings(
                st,
                max_pr_age_days=max_pr_age_days,
                accepted_ghsas=set(accepted.ghsas),
                now=now,
            )
        )

    gate_hits = [f for f in findings if f["gate"]]

    if as_json:
        click.echo(
            json.dumps({"repos": [_summary(s) for s in statuses], "findings": findings}, indent=2, sort_keys=True)
        )
        if exit_code and gate_hits:
            raise SystemExit(1)
        return

    for slug in missing:
        click.secho(f"  warning: {slug} not found among non-archived repos of {owner}", fg="yellow", err=True)

    _render_matrix(statuses, findings)
    _render_findings(findings)

    if gate_hits and exit_code:
        raise SystemExit(1)


def _summary(st: dict) -> dict:
    m = st["manifests"]
    return {
        "repo": st["repo"],
        "visibility": st["visibility"],
        "has_dev": st["has_dev"],
        "audited_branch": st["audited_branch"],
        "ecosystems": [e["ecosystem"] for e in (st["config"] or [])],
        "npm_dirs": m["npm_dirs"],
        "gomod_dirs": m["gomod_dirs"],
        "has_workflows": m["has_workflows"],
        "open_prs": len(st["open_prs"]),
        "alerts": None if st["alerts"] is None else len(st["alerts"]),
        "vuln_alerts_enabled": st["vuln_alerts_enabled"],
    }


def _cfg_cell(st: dict) -> str:
    config = st["config"]
    if config is None:
        return "-"
    ecos = sorted({_ECOSYSTEM_SHORT.get(e["ecosystem"], e["ecosystem"]) for e in config})
    return ",".join(ecos) or "(empty)"


def _target_cell(st: dict) -> str:
    config = st["config"]
    if config is None:
        return "-"
    return "dev" if all(e.get("target_branch") == "dev" for e in config) else "!=dev"


def _render_matrix(statuses: list[dict], findings: list[dict]) -> None:
    gate_by_repo: dict[str, bool] = {}
    for f in findings:
        gate_by_repo[f["repo"]] = gate_by_repo.get(f["repo"], False) or f["gate"]

    width = max((len(s["repo"]) for s in statuses), default=4)
    cols = ("cfg", "target", "PRs", "alerts", "vuln")
    header = f"  {'repo':<{width}}  " + "  ".join(f"{c:>8}" for c in cols)
    click.secho(header, bold=True)
    for st in statuses:
        alerts = st["alerts"]
        cells = [
            _cfg_cell(st),
            _target_cell(st),
            str(len(st["open_prs"])),
            "off" if alerts is None else str(len(alerts)),
            "on" if st["vuln_alerts_enabled"] else "off",
        ]
        colour = "red" if gate_by_repo.get(st["repo"]) else "green"
        click.secho(f"  {st['repo']:<{width}}  " + "  ".join(f"{c:>8}" for c in cells), fg=colour)
    click.echo()


def _render_findings(findings: list[dict]) -> None:
    if not findings:
        click.secho("  no dependabot drift", fg="green", bold=True)
        return
    for f in sorted(findings, key=lambda x: (not x["gate"], x["repo"], x["kind"])):
        colour = "red" if f["gate"] else "cyan"
        click.secho(f"  [{f['kind']}] {f['repo']}: {f['detail']}", fg=colour)
    gate = sum(1 for f in findings if f["gate"])
    info = len(findings) - gate
    click.echo()
    if gate:
        click.secho(f"  {gate} gate-failing finding(s), {info} informational", fg="red", bold=True)
    else:
        click.secho(f"  0 gate-failing findings, {info} informational", fg="green", bold=True)


# ── ensure ─────────────────────────────────────────────────────────────────


@dependabot.command("ensure")
@click.option("--owner", default="sddcinfo", show_default=True)
@click.option("--repo", "repos", multiple=True, help="Limit to these repo slugs (repeatable; default: all).")
@click.option("--apply", is_flag=True, default=False, help="Apply changes (default: print the plan only).")
def ensure(owner: str, repos: tuple[str, ...], apply: bool) -> None:
    """Enable vulnerability alerts + write target-branch=dev Dependabot config.

    Enables repo vulnerability alerts wherever manifests exist and alerts are off
    (never "automated security fixes": those PR the default branch, a dead release
    alias here), reconciles baseline-accepted alerts to dismissed, and generates
    ``.github/dependabot.yml`` in each private repo's local clone. Dry-run by
    default; pass ``--apply`` to write. Clones are never staged or committed.
    """
    baseline_dir = _baseline_dir()
    metas, missing = _resolve_targets(owner, repos)
    clones = _clones()
    verb = "" if apply else "would "

    for slug in missing:
        click.secho(f"  warning: {slug} not found among non-archived repos of {owner}", fg="yellow", err=True)

    for meta in metas:
        st = _core.collect_repo_status(owner, meta)
        slug = st["repo"]
        click.secho(slug, bold=True)

        if st["manifests"]["has_any"] and not st["vuln_alerts_enabled"]:
            if apply:
                res = _core._gh("api", "-X", "PUT", f"repos/{owner}/{slug}/vulnerability-alerts")
                if res.returncode != 0:
                    click.secho(f"    vulnerability alerts: enable FAILED: {res.stderr.strip()}", fg="red")
                else:
                    click.echo("    vulnerability alerts: enabled")
            else:
                click.echo("    vulnerability alerts: would enable")
        elif st["vuln_alerts_enabled"]:
            click.echo("    vulnerability alerts: on")

        accepted = _accepted(baseline_dir, slug)
        dismissed = _core.reconcile_accepted_alerts(owner, slug, accepted, apply=apply)
        for d in dismissed:
            click.echo(f"    alert #{d['number']} {d['package']} {d['ghsa']}: {verb}dismiss (baseline-accepted)")

        _ensure_config(owner, slug, st, clones, apply=apply)


def _ensure_config(owner: str, slug: str, st: dict, clones: dict, *, apply: bool) -> None:
    from pathlib import Path

    if not st["has_dev"]:
        # Two shapes land here: wipe-republished public mirrors, and a main-only
        # private repo (munted-man). The generated config targets dev, so writing
        # it would point Dependabot at a nonexistent branch; alerts still cover
        # both. Dev-bearing public repos (sddcinfo.github.io) fall through and get
        # a config like any private repo.
        click.echo("    dependabot.yml: skip (no dev branch; alerts-only posture)")
        return
    clone = clones.get(slug)
    if clone is None:
        click.secho(f"    dependabot.yml: skip (no local clone for {slug})", fg="yellow")
        return
    files = _core.tracked_files(Path(clone))
    manifests = _rules.detect_manifests(files)
    if not _rules.has_generatable(manifests["npm_dirs"], manifests["gomod_dirs"], manifests["has_workflows"]):
        click.echo("    dependabot.yml: no npm/gomod/actions manifests, nothing to generate")
        return
    desired = _rules.render_dependabot_yaml(manifests["npm_dirs"], manifests["gomod_dirs"], manifests["has_workflows"])
    target = Path(clone) / ".github" / "dependabot.yml"
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    if existing == desired:
        click.echo("    dependabot.yml: ok (already matches)")
        return
    if apply:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(desired, encoding="utf-8")
        click.secho(f"    dependabot.yml: {'updated' if existing else 'created'} {target}", fg="green")
        return
    if existing is None:
        click.echo(f"    dependabot.yml: would create {target}")
    diff = difflib.unified_diff(
        (existing or "").splitlines(keepends=True),
        desired.splitlines(keepends=True),
        fromfile=f"a/{target.name}",
        tofile=f"b/{target.name}",
    )
    for line in diff:
        click.echo("    " + line.rstrip("\n"))


# ── merge ─────────────────────────────────────────────────────────────────


@dependabot.command("merge")
@click.option("--owner", default="sddcinfo", show_default=True)
@click.option("--repo", "repos", multiple=True, help="Limit to these repo slugs (repeatable; default: all).")
@click.option("--pr", "pr", type=int, default=None, help="Merge only this PR number (requires a single --repo).")
@click.option("--majors/--no-majors", default=False, show_default=True, help="Also merge major-version bumps.")
@click.option("--dry-run", is_flag=True, default=False, help="Classify + print the intended order without merging.")
@click.option(
    "--wait", type=int, default=180, show_default=True, help="Seconds to wait for GitHub to recompute mergeability."
)
def merge(owner: str, repos: tuple[str, ...], pr: int | None, majors: bool, dry_run: bool, wait: int) -> None:
    """Rebase-merge open Dependabot PRs, oldest first per repo, majors held back.

    Minor / patch bumps merge with ``--rebase`` (house style); majors are listed
    but skipped unless ``--majors``. Grouped PRs are classified from the body's
    per-package update lines. On a dev-bearing repo a PR based on any other
    branch is never merged (GitHub hardwires security-update PRs to the default
    branch, and main is a dead release alias here); it is reported as
    skipped-base instead. A conflicting PR gets a ``@dependabot rebase`` comment
    and is deferred to the next run. Local clones still need ``git pull``
    afterward; this command does not pull for you.
    """
    if pr is not None and len(repos) != 1:
        raise click.ClickException("--pr requires exactly one --repo")

    metas, missing = _resolve_targets(owner, repos)
    for slug in missing:
        click.secho(f"  warning: {slug} not found among non-archived repos of {owner}", fg="yellow", err=True)
    targets = [m["name"] for m in metas]

    results = _core.run_merge(owner, targets, majors=majors, dry_run=dry_run, wait=wait, pr_filter=pr)
    _render_merge(results, dry_run=dry_run)


def _render_merge(results: list[dict], *, dry_run: bool) -> None:
    if not results:
        click.secho("  no open Dependabot PRs", fg="green", bold=True)
        return
    by_repo: dict[str, list[dict]] = {}
    for r in results:
        by_repo.setdefault(r["repo"], []).append(r)

    for slug in sorted(by_repo):
        click.secho(slug, bold=True)
        for r in by_repo[slug]:
            action = r["action"]
            colour = {
                "merged": "green",
                "skipped-major": "yellow",
                "skipped-base": "yellow",
                "would-merge": "cyan",
                "deferred": "yellow",
            }.get(action, "white")
            suffix = f" ({r['reason']})" if r.get("reason") else ""
            click.secho(f"    #{r['number']} [{r['level']}] {action}: {r['title']}{suffix}", fg=colour)

    counts: dict[str, int] = {}
    for r in results:
        counts[r["action"]] = counts.get(r["action"], 0) + 1
    click.echo()
    tally = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    click.secho(f"  {tally}", bold=True)
    if not dry_run and counts.get("merged"):
        click.secho("  reminder: local clones need `git pull` to pick up the merged bumps", fg="cyan")
