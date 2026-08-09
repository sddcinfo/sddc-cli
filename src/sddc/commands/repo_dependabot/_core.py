"""GitHub I/O + orchestration for ``sddc repo dependabot``.

Every ``gh`` invocation funnels through :func:`_gh` (the single subprocess
chokepoint the test-suite monkeypatches); the higher-level helpers build on it.
Pure verdict / generator logic lives in :mod:`._rules`.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import _rules


@dataclass(frozen=True)
class GhResult:
    returncode: int
    stdout: str
    stderr: str


def _gh(*args: str, check: bool = False) -> GhResult:
    """Run a ``gh`` command. The single seam the tests monkeypatch."""
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    return GhResult(proc.returncode, proc.stdout, proc.stderr)


def _gh_json(*args: str) -> object:
    """Run ``gh`` and parse stdout as JSON, or None on failure / empty."""
    res = _gh(*args)
    if res.returncode != 0:
        return None
    out = res.stdout.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _api_list(gh: Callable[..., GhResult], path: str) -> list | None:
    """GET a GitHub array endpoint through *gh*.

    None means the feature is unavailable (403 / 404: disabled or no access),
    which is deliberately distinct from an empty list (enabled, nothing open).
    """
    res = gh("api", "--paginate", "-X", "GET", path)
    if res.returncode != 0:
        return None
    out = res.stdout.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


# ── owner / repo enumeration ─────────────────────────────────────────────────


def list_owner_repos(owner: str) -> list[dict]:
    """Non-archived repos of *owner* with the fields the drift rules need."""
    data = _gh_json(
        "repo",
        "list",
        owner,
        "--limit",
        "200",
        "--json",
        "name,visibility,isArchived,defaultBranchRef",
    )
    if not isinstance(data, list):
        return []
    return [r for r in data if isinstance(r, dict) and not r.get("isArchived")]


# ── per-repo collection ──────────────────────────────────────────────────────


def _fetch_tree(owner: str, slug: str, branch: str) -> list[str] | None:
    """Blob paths on *branch*, or None when the branch does not exist."""
    data = _gh_json("api", f"repos/{owner}/{slug}/git/trees/{branch}?recursive=1")
    if not isinstance(data, dict):
        return None
    tree = data.get("tree")
    if not isinstance(tree, list):
        return None
    return [e.get("path", "") for e in tree if isinstance(e, dict) and e.get("type") == "blob"]


def _fetch_config(owner: str, slug: str, branch: str) -> str | None:
    """Raw ``.github/dependabot.yml`` text on *branch*, or None if absent."""
    import base64

    data = _gh_json("api", f"repos/{owner}/{slug}/contents/.github/dependabot.yml?ref={branch}")
    if not isinstance(data, dict):
        return None
    content = data.get("content")
    if not isinstance(content, str):
        return None
    try:
        return base64.b64decode(content).decode("utf-8", "replace")
    except ValueError, TypeError:
        return None


def _open_prs(owner: str, slug: str) -> list[dict]:
    data = _gh_json(
        "pr",
        "list",
        "-R",
        f"{owner}/{slug}",
        "--author",
        "app/dependabot",
        "--state",
        "open",
        "--json",
        "number,title,baseRefName,createdAt",
    )
    return data if isinstance(data, list) else []


def _fetch_open_alerts(gh: Callable[..., GhResult], owner: str, slug: str) -> list[dict] | None:
    """Open Dependabot alerts, or None when the feature is disabled (403/404)."""
    rows = _api_list(gh, f"repos/{owner}/{slug}/dependabot/alerts?state=open&per_page=100")
    if rows is None:
        return None
    out: list[dict] = []
    for a in rows:
        if not isinstance(a, dict):
            continue
        adv = a.get("security_advisory") or {}
        dep = a.get("dependency") or {}
        pkg = (dep.get("package") or {}).get("name") or "?"
        out.append(
            {
                "number": a.get("number"),
                "severity": (adv.get("severity") or "").lower(),
                "package": pkg,
                "path": dep.get("manifest_path") or "",
                "ghsa_id": adv.get("ghsa_id") or "",
            }
        )
    return out


def _open_alerts(owner: str, slug: str) -> list[dict] | None:
    return _fetch_open_alerts(_gh, owner, slug)


def _vuln_alerts_enabled(owner: str, slug: str) -> bool:
    """True when repo-level vulnerability alerts are on (204), False on 404."""
    return _gh("api", f"repos/{owner}/{slug}/vulnerability-alerts").returncode == 0


def collect_repo_status(owner: str, meta: dict, *, default_branch_fallback: str = "main") -> dict:
    """Gather one repo's full Dependabot picture for the drift rules."""
    slug = meta.get("name") or "?"
    visibility = (meta.get("visibility") or "").lower()
    is_private = visibility == "private" or slug.endswith("-private")
    default_branch = (meta.get("defaultBranchRef") or {}).get("name") or default_branch_fallback

    dev_tree = _fetch_tree(owner, slug, "dev")
    has_dev = dev_tree is not None
    audited_branch = "dev" if has_dev else default_branch
    tree = dev_tree if has_dev else (_fetch_tree(owner, slug, default_branch) or [])
    manifests = _rules.detect_manifests(tree or [])

    config_text = _fetch_config(owner, slug, audited_branch)
    config = _rules.parse_config(config_text) if config_text else None

    return {
        "repo": slug,
        "owner": owner,
        "visibility": "private" if is_private else "public",
        "is_private": is_private,
        "archived": bool(meta.get("isArchived")),
        "default_branch": default_branch,
        "has_dev": has_dev,
        "audited_branch": audited_branch,
        "config": config,
        "manifests": manifests,
        "open_prs": _open_prs(owner, slug),
        "alerts": _open_alerts(owner, slug),
        "vuln_alerts_enabled": _vuln_alerts_enabled(owner, slug),
    }


# ── committed acceptance baseline ────────────────────────────────────────────


@dataclass(frozen=True)
class AcceptedBaseline:
    key: str
    ghsas: frozenset[str]
    accepted_at: str


def baseline_key(slug: str) -> str:
    """Baseline lookup key: the project name, private suffix stripped.

    ``meetingscribe.security.baseline.json`` covers both ``meetingscribe-private``
    and the ``meetingscribe`` mirror, so a mirror and its source share acceptances.
    """
    return slug.removesuffix("-private")


def load_accepted_baseline(baseline_dir: Path, slug: str) -> AcceptedBaseline:
    """Load the committed security baseline for *slug*'s project.

    Acceptance lives in the committed baseline, never hand-edited on GitHub:
    the alert state we derive downstream is a function of this file. Returns an
    empty set when no baseline exists.
    """
    key = baseline_key(slug)
    path = baseline_dir / f"{key}.security.baseline.json"
    if not path.is_file():
        return AcceptedBaseline(key=key, ghsas=frozenset(), accepted_at="")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError, OSError:
        return AcceptedBaseline(key=key, ghsas=frozenset(), accepted_at="")
    ghsas: set[str] = set()
    for ident in doc.get("identities", []) or []:
        if not isinstance(ident, str):
            continue
        parts = ident.split("|")
        if parts and parts[0] == "dep" and parts[-1].startswith("GHSA-"):
            ghsas.add(parts[-1])
    return AcceptedBaseline(key=key, ghsas=frozenset(ghsas), accepted_at=doc.get("accepted_at", ""))


def baseline_dir_for(state_root: Path) -> Path:
    return state_root / ".repo-audit"


def restore_public_alert_state(owner: str, name: str, gh: Callable[..., GhResult]) -> None:
    """Re-enable vulnerability alerts + re-derive accepted dismissals after a wipe.

    Called by the publish flow against a freshly recreated public mirror, using
    that flow's own *gh* seam. A recreate resets both the alerts-enabled setting
    and any dismissals, so accepted alerts (a committed risk acceptance, e.g. the
    torch CVE with no upstream patch) re-open on every publish. Acceptance is
    derived from the committed baseline, never hand-edited, so re-applying it is
    idempotent. A settings pass must never fail the publish: every step here is
    best-effort with a loud warning. GitHub may not have finished computing
    alerts on a fresh repo, so the reconcile is a single pass (no polling); a
    miss self-heals on the next ``sddc repo dependabot ensure``.
    """
    import click

    res = gh("api", "-X", "PUT", f"repos/{owner}/{name}/vulnerability-alerts")
    if res.returncode != 0:
        click.secho(
            f"  warning: could not enable vulnerability alerts on {owner}/{name}: {res.stderr.strip()}",
            fg="yellow",
        )
    try:
        from sddc.creds import state_root

        baseline = load_accepted_baseline(baseline_dir_for(state_root()), name)
        for d in reconcile_accepted_alerts(owner, name, baseline, apply=True, gh=gh):
            click.echo(f"  dismissed baseline-accepted alert #{d['number']} {d['package']} {d['ghsa']}")
    except Exception as e:  # best-effort: a settings pass must not fail the publish
        click.secho(f"  warning: baseline-accepted alert reconcile skipped on {owner}/{name}: {e}", fg="yellow")


# ── accepted-alert reconcile (shared by ensure + publish) ────────────────────


def reconcile_accepted_alerts(
    owner: str,
    slug: str,
    baseline: AcceptedBaseline,
    *,
    apply: bool,
    gh: Callable[..., GhResult] | None = None,
) -> list[dict]:
    """Dismiss every open alert whose GHSA is accepted in the committed baseline.

    Idempotent: only currently-open alerts are fetched, so an already-dismissed
    acceptance is never re-touched. Under dry-run (``apply=False``) it reports the
    planned dismissals without calling the API. Shared with the publish flow,
    which passes its own *gh* seam; None resolves this module's seam at call time.
    """
    gh = gh or _gh
    if not baseline.ghsas:
        return []
    alerts = _fetch_open_alerts(gh, owner, slug)
    if not alerts:
        return []
    planned: list[dict] = []
    for a in alerts:
        ghsa = a.get("ghsa_id") or ""
        number = a.get("number")
        if not ghsa or ghsa not in baseline.ghsas or number is None:
            continue
        planned.append({"number": number, "ghsa": ghsa, "package": a.get("package", "?")})
        if apply:
            comment = (
                f"Accepted risk per committed baseline {baseline.key}.security.baseline.json "
                f"({ghsa}, accepted_at={baseline.accepted_at or 'n/a'}). Dismissed by "
                "sddc repo dependabot; do not hand-edit alert state."
            )
            gh(
                "api",
                "-X",
                "PATCH",
                f"repos/{owner}/{slug}/dependabot/alerts/{number}",
                "-f",
                "state=dismissed",
                "-f",
                "dismissed_reason=tolerable_risk",
                "-f",
                f"dismissed_comment={comment}",
            )
    return planned


# ── local clone discovery + manifest scan ────────────────────────────────────


def _git_origin(clone: Path) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(clone), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _slug_from_url(url: str) -> str | None:
    u = url.strip().removesuffix(".git")
    if u.startswith("git@github.com:"):
        tail = u[len("git@github.com:") :]
    elif "github.com/" in u:
        tail = u.split("github.com/", 1)[1]
    else:
        return None
    parts = [p for p in tail.split("/") if p]
    return parts[1] if len(parts) >= 2 else None


def discover_clones(state_root: Path) -> dict[str, Path]:
    """Map GitHub repo slug -> local clone path via each clone's origin remote.

    Directory names do not track the slug (``repos/auto-sre`` is
    ``autosre-private`` on GitHub), so the origin URL is the source of truth.
    """
    out: dict[str, Path] = {}
    repos_dir = state_root / "repos"
    if not repos_dir.is_dir():
        return out
    for child in sorted(repos_dir.iterdir()):
        if not (child.is_dir() and (child / ".git").exists()):
            continue
        url = _git_origin(child)
        if not url:
            continue
        slug = _slug_from_url(url)
        if slug:
            out[slug] = child
    return out


def tracked_files(clone: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(clone), "ls-files"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line]


# ── merge orchestration ──────────────────────────────────────────────────────


def _pr_view(owner: str, slug: str, number: int) -> dict:
    data = _gh_json(
        "pr",
        "view",
        str(number),
        "-R",
        f"{owner}/{slug}",
        "--json",
        "mergeable,mergeStateStatus",
    )
    return data if isinstance(data, dict) else {}


def _pr_body(owner: str, slug: str, number: int) -> str:
    data = _gh_json("pr", "view", str(number), "-R", f"{owner}/{slug}", "--json", "body")
    if isinstance(data, dict) and isinstance(data.get("body"), str):
        return data["body"]
    return ""


def _has_dev_branch(owner: str, slug: str) -> bool:
    return _gh("api", f"repos/{owner}/{slug}/branches/dev").returncode == 0


def _merge_pr(owner: str, slug: str, number: int) -> GhResult:
    return _gh("pr", "merge", str(number), "-R", f"{owner}/{slug}", "--rebase")


def _comment_pr(owner: str, slug: str, number: int, body: str) -> GhResult:
    return _gh("pr", "comment", str(number), "-R", f"{owner}/{slug}", "--body", body)


def _merge_when_ready(
    owner: str,
    slug: str,
    number: int,
    *,
    wait: int,
    sleep: Callable[[float], None],
) -> dict:
    """Poll one PR until its mergeable state resolves, then act.

    GitHub recomputes mergeability asynchronously after each prior merge, so we
    wait (bounded by *wait* seconds) for MERGEABLE / CONFLICTING before deciding.
    """
    deadline = time.monotonic() + max(0, wait)
    poll = 5
    while True:
        view = _pr_view(owner, slug, number)
        state = view.get("mergeable")
        if state == "CONFLICTING":
            _comment_pr(owner, slug, number, "@dependabot rebase")
            return {"action": "deferred", "reason": "conflicting; asked dependabot to rebase"}
        if state == "MERGEABLE":
            res = _merge_pr(owner, slug, number)
            if res.returncode == 0:
                return {"action": "merged", "reason": ""}
            return {"action": "deferred", "reason": f"merge failed: {res.stderr.strip()[:100]}"}
        if time.monotonic() >= deadline:
            return {"action": "deferred", "reason": "mergeable state still unknown after wait"}
        sleep(poll)


def run_merge(
    owner: str,
    targets: list[str],
    *,
    majors: bool,
    dry_run: bool,
    wait: int,
    pr_filter: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict]:
    """Classify + (optionally) merge open Dependabot PRs, oldest first per repo."""
    results: list[dict] = []
    for slug in targets:
        prs = _open_prs(owner, slug)
        if pr_filter is not None:
            prs = [p for p in prs if p.get("number") == pr_filter]
        prs.sort(key=lambda p: p.get("createdAt") or "")
        has_dev = _has_dev_branch(owner, slug) if prs else False
        for pr in prs:
            title = pr.get("title", "")
            level = _rules.classify_bump(title)
            if level == "major" and _rules.parse_title_bump(title) is None:
                # Grouped / unparsable title: the versions live in the body's
                # per-package "Updates `pkg` from A to B" lines. Fetched only on
                # this fallback path, never for a title that parses.
                level = _rules.classify_grouped_body(_pr_body(owner, slug, pr.get("number")))
            row = {"repo": slug, "number": pr.get("number"), "title": title, "level": level}
            base = pr.get("baseRefName")
            if has_dev and base != "dev":
                # GitHub hardwires SECURITY update PRs to the default branch
                # regardless of target-branch config, and main here is a dead
                # release alias rewritten from dev: merging into it loses the bump.
                results.append(
                    {
                        **row,
                        "action": "skipped-base",
                        "reason": f"base {base or '?'}: bump must land on dev (main is a release alias)",
                    }
                )
                continue
            if level == "major" and not majors:
                results.append({**row, "action": "skipped-major", "reason": "major bump (use --majors)"})
                continue
            if dry_run:
                results.append({**row, "action": "would-merge", "reason": ""})
                continue
            results.append({**row, **_merge_when_ready(owner, slug, pr.get("number"), wait=wait, sleep=sleep)})
    return results


def now_utc() -> datetime:
    return datetime.now(UTC)
