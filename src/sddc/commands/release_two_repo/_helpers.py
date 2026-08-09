"""Two-repo release workflow - pure + orchestration helpers.

This module hosts every non-Click helper for the two-repo workflow.
The Click commands live in :mod:`._commands`; the package
``__init__`` re-exports the public surface.

Monkeypatch contract
--------------------
The test-suite patches seam callables on the *package* module
(``sddc.commands.release_two_repo``) and then drives helpers /
commands that must observe those patches. To keep that behaviour
identical after the package split, every internal call to a patchable
seam is resolved through the package module at call time via
:func:`_seam` (the package ``__init__`` is the single patch surface).
This relocates only *name resolution*, never behaviour: the same
callable is executed with the same arguments and return values.

Summary
-------
All daily development happens on a PRIVATE repo (created by renaming the
current public repo, preserving every PR / review / release / watcher).
The PUBLIC repo is **deleted and recreated** on every release so no PR
history, review thread, or diff is ever public - it carries only the
latest tagged orphan commit + one release object.

Safety properties (enforced + tested)
-------------------------------------
* Throwaway-clone discipline - the user's working tree is never mutated
  (inherited from ``release.publish``'s ``cafa11c`` postmortem).
* Durable run dir under ``~/.cache/sddc/releases/`` survives crashes;
  ``--resume-from`` recovers a partial run; every step >= recreate is
  idempotent so a stale ``state.txt`` is safe.
* Push-auth proven against the public URL *before* any destructive call.
* Non-replayable state (Actions/dependabot/env secrets, webhook
  secrets, release assets, issues, discussions, custom labels,
  milestones, pinned items) aborts the wipe *before* deletion.
* The new public repo is always ``has_issues=false`` etc. - no external
  issue/discussion surface that a future wipe could silently destroy.
* Public carries the latest release only; historical release objects
  are never replayed (they live on private).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from sddc import _release_run_dir as rundir
from sddc.commands.release import (
    _build_orphan_release,
    _clone_to_worktree,
    _ensure_source_clean,
    _git,
    _resolve_source_ref,
    _run_bootstrap_smoke_gate,
    _run_precommit_scan,
    _run_preflight_scan,
    _run_prose_gate,
    _run_security_gate,
)

# The push-auth preflight lives in its own module (file-size ceiling);
# callers resolve it via _seam and the package __init__ imports it from here.
from ._push_auth import _verify_push_auth as _verify_push_auth
from ._wiki_gate import _build_wiki

# Re-export names imported from sibling modules so the package module
# carries the same patch surface the original single-file module did
# (tests monkeypatch e.g. ``r2r._git`` / ``r2r._ensure_source_clean``).
__all__ = [
    "GhResult",
    "_PROD_TARGETS",
    "_DEFAULT_LABELS",
    "_build_orphan_release",
    "_clone_to_worktree",
    "_ensure_source_clean",
    "_git",
    "_resolve_source_ref",
    "_run_bootstrap_smoke_gate",
    "_run_precommit_scan",
    "_run_preflight_scan",
    "_run_prose_gate",
    "_run_security_gate",
    "_gh",
    "_gh_json",
    "_gh_api_json",
    "_parse_owner_repo",
    "_remote_url",
    "_snapshot_public",
    "_non_replayable_offenders",
    "_verify_push_auth",
    "_env_passthrough",
    "_atomic_push_branch_and_tag",
    "_build_wiki",
    "_restore_replayable_config",
    "_create_or_update_release",
    "_recreate_public",
    "_publish_to",
    "_poll_until_absent",
    "_health_probe",
]

_PACKAGE = "sddc.commands.release_two_repo"


def _seam(name: str) -> Any:
    """Resolve a patchable seam through the package module.

    The test-suite patches seams on the package ``__init__``; resolving
    them here (rather than as a bare module global) makes every helper
    honour those patches after the package split. Behaviour is
    unchanged - only the lookup location moves.
    """
    pkg = sys.modules.get(_PACKAGE)
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    return globals()[name]


# Known production targets. The sandbox-rehearsal gate fires on these
# unless the operator explicitly opts out.
_PROD_TARGETS = frozenset(
    {
        "sddcinfo/meetingscribe",
        "sddcinfo/autosre",
        "sddcinfo/provisioning",
        "sddcinfo/sddc-cli",
        "sddcinfo/autoswe",
        "sddcinfo/dapcli",
        "sddcinfo/pptcraft",
        "sddcinfo/website",
    }
)

# GitHub's default label set - present on every new repo automatically.
# Any label whose name is NOT in this set is an operator customisation
# that would be lost on recreate, so its presence aborts the wipe.
_DEFAULT_LABELS = frozenset(
    {
        "bug",
        "documentation",
        "duplicate",
        "enhancement",
        "good first issue",
        "help wanted",
        "invalid",
        "question",
        "wontfix",
    }
)


# ── gh plumbing (single monkeypatchable chokepoint) ──────────────


@dataclass(frozen=True)
class GhResult:
    returncode: int
    stdout: str
    stderr: str


def _gh(*args: str, check: bool = True) -> GhResult:
    """Run a ``gh`` command. The single seam tests monkeypatch.

    Mirrors ``release._git``'s shape so the two read the same way.
    """
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise click.ClickException(f"gh {' '.join(args)} failed:\n{proc.stderr.strip()}")
    return GhResult(proc.returncode, proc.stdout, proc.stderr)


def _gh_json(*args: str) -> Any:
    res = _seam("_gh")(*args)
    out = res.stdout.strip()
    if not out:
        return None
    return json.loads(out)


def _gh_api_json(path: str, *extra: str) -> Any:
    """``gh api <path>`` → parsed JSON, or None when the resource is
    absent / unavailable.

    "Absent" includes two cases, both meaning "nothing to capture or
    act on here":
      * 404 Not Found - the resource doesn't exist.
      * 403 with the "Upgrade to GitHub Pro / make this repository
        public" message - branch protection and rulesets are gated
        behind a paid plan for *private* repos. A free-tier private
        repo simply has no protection to snapshot; surfacing this as
        a fatal error strands the migration mid-rename (this is
        exactly what broke the first meeting-scribe run).
    """
    # Retry on GitHub's primary/secondary rate limit (hit when several
    # publishes run concurrently, e.g. `publish-all --jobs N`): back off and
    # retry rather than false-failing the health probe.
    delays = (0, 3, 8, 20)
    last = ""
    for i, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        res = _seam("_gh")("api", path, *extra, check=False)
        if res.returncode == 0:
            out = res.stdout.strip()
            return json.loads(out) if out else None
        last = res.stderr
        if "404" in res.stderr or "Not Found" in res.stderr:
            return None
        # GraphQL reports a missing repo as an errors[] entry, not an HTTP
        # 404: "Could not resolve to a Repository". A first publish hits this
        # in the pre-wipe snapshot, where absent must mean "empty snapshot"
        # so the create-fresh path downstream can run.
        if "Could not resolve to a Repository" in res.stderr:
            return None
        if "403" in res.stderr and (
            "Upgrade to GitHub Pro" in res.stderr or "make this repository public" in res.stderr
        ):
            return None
        rate_limited = "rate limit" in res.stderr.lower() or "429" in res.stderr
        if rate_limited and i < len(delays) - 1:
            continue
        raise click.ClickException(f"gh api {path} failed:\n{res.stderr.strip()}")
    raise click.ClickException(f"gh api {path} failed after retries:\n{last.strip()}")


# ── repo coordinate helpers ──────────────────────────────────────


def _parse_owner_repo(url: str) -> tuple[str, str]:
    """Extract ``(owner, name)`` from an SSH/HTTPS GitHub URL or a bare
    ``owner/name`` slug (the form ``--sandbox`` accepts)."""
    u = url.strip().removesuffix(".git")
    if u.startswith("git@github.com:"):
        path = u[len("git@github.com:") :]
    elif "github.com/" in u:
        path = u.split("github.com/", 1)[1]
    elif "://" not in u and "@" not in u and u.count("/") == 1:
        # bare owner/name slug
        path = u
    else:
        raise click.ClickException(f"cannot parse GitHub owner/repo from {url!r}")
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        raise click.ClickException(f"cannot parse GitHub owner/repo from {url!r}")
    return parts[0], parts[1]


def _remote_url(repo: Path, remote: str) -> str | None:
    res = _seam("_git")(repo, "remote", "get-url", remote, check=False)
    return res.stdout.strip() if res.returncode == 0 else None


# ── snapshot + non-replayable abort matrix ───────────────────────


def _snapshot_public(owner: str, name: str) -> dict[str, Any]:
    """Capture full pre-destruction state. All list endpoints are
    exhaustively paginated (``rundir.gh_paginate``)."""
    base = f"/repos/{owner}/{name}"
    _api = _seam("_gh_api_json")
    snap: dict[str, Any] = {
        "owner": owner,
        "name": name,
        "repo_meta": _api(base),
        "pages_cfg": _api(f"{base}/pages"),
        "topics": _api(f"{base}/topics"),
        "protection": _api(f"{base}/branches/main/protection"),
        # restore-driving lists - MUST exhaustively paginate.
        # Bare-array endpoints use the default `.[]`; total_count-
        # envelope endpoints pass the inner-array selector.
        "releases": rundir.gh_paginate(f"{base}/releases"),
        "environments": _api(f"{base}/environments"),
        "repo_vars": rundir.gh_paginate(f"{base}/actions/variables", jq=".variables[]"),
        "repo_secrets": rundir.gh_paginate(f"{base}/actions/secrets", jq=".secrets[]"),
        "dependabot_secrets": rundir.gh_paginate(f"{base}/dependabot/secrets", jq=".secrets[]"),
        "hooks": rundir.gh_paginate(f"{base}/hooks"),
        "rulesets": rundir.gh_paginate(f"{base}/rulesets"),
        "labels": rundir.gh_paginate(f"{base}/labels"),
    }
    # per-release assets (binaries - non-replayable)
    assets: list[Any] = []
    for rel in snap["releases"] or []:
        rid = rel.get("id") if isinstance(rel, dict) else None
        if rid is not None:
            assets.extend(rundir.gh_paginate(f"{base}/releases/{rid}/assets"))
    snap["release_assets"] = assets
    # existence probes. The /issues endpoint also returns pull requests; PRs
    # are NOT non-replayable issues (and on a versionless wipe-republish repo
    # they are transient, e.g. Dependabot bump PRs), so filter them out -
    # only genuine issues (no ``pull_request`` field) count.
    issues = [i for i in (_api(f"{base}/issues?state=all&per_page=20") or []) if not i.get("pull_request")]
    milestones = _api(f"{base}/milestones?state=all&per_page=1") or []
    snap["issues_present"] = bool(issues)
    snap["milestones_present"] = bool(milestones)
    gql = (
        "query($o:String!,$n:String!){repository(owner:$o,name:$n){"
        "discussions(first:1){totalCount} "
        "pinnedIssues(first:1){nodes{id}} "
        "pinnedDiscussions(first:1){nodes{id}}}}"
    )
    g = _api("graphql", "-f", f"query={gql}", "-F", f"o={owner}", "-F", f"n={name}")
    repo_node = (g.get("data", {}).get("repository", {}) if isinstance(g, dict) else {}) or {}
    disc = (repo_node.get("discussions") or {}).get("totalCount", 0)
    pinned_i = (repo_node.get("pinnedIssues") or {}).get("nodes") or []
    pinned_d = (repo_node.get("pinnedDiscussions") or {}).get("nodes") or []
    snap["discussions_present"] = bool(disc)
    snap["pinned_present"] = bool(pinned_i) or bool(pinned_d)
    return snap


def _non_replayable_offenders(snap: dict[str, Any]) -> list[str]:
    """Return human-readable kinds of non-replayable state present.

    Empty list ⇒ safe to wipe.
    """
    offenders: list[str] = []

    def _named(items: Any, key: str = "name") -> str:
        names = [
            i.get(key, "?")
            for i in (items or [])
            if isinstance(i, dict)  # type: ignore[union-attr]
        ]
        return ", ".join(names)

    if snap.get("repo_secrets"):
        offenders.append(f"Actions secrets ({_named(snap['repo_secrets'])})")
    if snap.get("dependabot_secrets"):
        offenders.append(f"dependabot secrets ({_named(snap['dependabot_secrets'])})")
    for env in (
        snap.get("environments", {}).get("environments", []) if isinstance(snap.get("environments"), dict) else []
    ):
        ename = env.get("name") if isinstance(env, dict) else None
        if ename:
            es = rundir.gh_paginate(
                f"/repos/{snap['owner']}/{snap['name']}/environments/{ename}/secrets",
                jq=".secrets[]",
            )
            if es:
                offenders.append(f"environment '{ename}' secrets")
    for h in snap.get("hooks", []) or []:
        if isinstance(h, dict) and (h.get("config") or {}).get("secret"):
            offenders.append(f"webhook with secret ({h.get('config', {}).get('url', '?')})")
    if snap.get("release_assets"):
        offenders.append(f"release binary assets ({len(snap['release_assets'])})")
    if snap.get("issues_present"):
        offenders.append("issues (open or closed)")
    if snap.get("discussions_present"):
        offenders.append("discussions")
    if snap.get("milestones_present"):
        offenders.append("milestones")
    if snap.get("pinned_present"):
        offenders.append("pinned issues/discussions")
    custom_labels: list[Any] = [
        lbl.get("name")
        for lbl in (snap.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name") not in _DEFAULT_LABELS
    ]
    if custom_labels:
        offenders.append(f"custom labels ({', '.join(custom_labels)})")
    return offenders


def _env_passthrough() -> dict[str, str]:
    return dict(os.environ)


# ── atomic probe-then-push of branch + tag ───────────────────────


def _atomic_push_branch_and_tag(clone: Path, public_url: str, tag: str) -> None:
    """Publish ``HEAD`` as ``refs/heads/main`` and ``refs/tags/<tag>``
    to ``public_url`` in one atomic transaction, retry-safe.

    Probes the remote first and pushes only the missing refs. Fails
    loud on a SHA mismatch (a different run wrote there). Verifies
    post-push that both refs landed.
    """
    git = _seam("_git")
    # idempotent named remote
    if git(clone, "remote", "get-url", "public-target", check=False).returncode == 0:
        git(clone, "remote", "set-url", "public-target", public_url)
    else:
        git(clone, "remote", "add", "public-target", public_url)

    git(clone, "tag", "-f", tag, "HEAD")
    orphan_sha = git(clone, "rev-parse", "HEAD").stdout.strip()

    def _remote_sha(ref: str) -> str | None:
        out = git(clone, "ls-remote", "public-target", ref).stdout.strip()
        return out.split()[0] if out else None

    main_remote = _remote_sha("refs/heads/main")
    tag_remote = _remote_sha(f"refs/tags/{tag}")

    if main_remote and main_remote != orphan_sha:
        raise click.ClickException(
            f"FATAL: refs/heads/main on public is {main_remote}, expected "
            f"{orphan_sha}. Different SHA suggests another run pushed here. "
            "Investigate before resuming."
        )
    if tag_remote and tag_remote != orphan_sha:
        raise click.ClickException(
            f"FATAL: refs/tags/{tag} on public is {tag_remote}, expected {orphan_sha}. Investigate before resuming."
        )

    refspecs: list[str] = []
    if not main_remote:
        refspecs.append("HEAD:refs/heads/main")
    if not tag_remote:
        refspecs.append(f"refs/tags/{tag}")

    if refspecs:
        # --no-verify: the orphan clone carries the source repo's pre-push hook
        # (which refuses direct pushes to main). This publish IS the authoritative
        # orphan push to main of a freshly-recreated repo (no server-side ruleset
        # yet), so the local main-protection hook must not block it.
        git(clone, "push", "--no-verify", "--atomic", "public-target", *refspecs)
    else:
        click.echo("  step 13: both refs already present - no push needed")

    # post-push verification (defense in depth)
    if not _remote_sha("refs/heads/main"):
        raise click.ClickException("post-push verification: main missing on public")
    if not _remote_sha(f"refs/tags/{tag}"):
        raise click.ClickException("post-push verification: tag missing on public")


# ── shared publish core (used by wipe-and-publish + init-private) ─


def _restore_replayable_config(owner: str, name: str, snap: dict[str, Any]) -> None:
    """Idempotent restore of replayable repo config onto the fresh
    public repo. Every operation is upsert - re-running converges."""
    base = f"/repos/{owner}/{name}"
    gh = _seam("_gh")
    api = _seam("_gh_api_json")
    meta = snap.get("repo_meta") or {}

    # topics (PUT replaces - idempotent by API contract)
    topics = (snap.get("topics") or {}).get("names", []) if isinstance(snap.get("topics"), dict) else []
    if topics:
        args = ["api", "-X", "PUT", f"{base}/topics"]
        for t in topics:
            args += ["-f", f"names[]={t}"]
        gh(*args)

    # Actions on (idempotent re-assert; also enabled pre-push) - Pages needs it.
    gh("api", "-X", "PUT", f"{base}/actions/permissions", "-F", "enabled=true", check=False)

    # Pages - ALWAYS enable with the Actions (workflow) build type: a freshly
    # recreated repo has no Pages config and actions/deploy-pages 404s without it.
    # The workflow GITHUB_TOKEN lacks admin scope, so the publish does it with the
    # PAT. POST creates the site (workflow build needs no branch); PUT updates.
    existing = api(f"{base}/pages")
    if existing is None:
        gh("api", "-X", "POST", f"{base}/pages", "-f", "build_type=workflow", check=False)
    gh(
        "api",
        "-X",
        "PUT",
        f"{base}/pages",
        "-f",
        "build_type=workflow",
        "-f",
        "source[branch]=main",
        "-f",
        "source[path]=/",
        "-F",
        "https_enforced=true",
        check=False,
    )

    # repo variables - per-name GET → PATCH/POST
    for var in snap.get("repo_vars") or []:
        if not isinstance(var, dict):
            continue
        vname = var.get("name")
        vval = var.get("value", "")
        exists = api(f"{base}/actions/variables/{vname}")
        if exists is None:
            gh(
                "api",
                "-X",
                "POST",
                f"{base}/actions/variables",
                "-f",
                f"name={vname}",
                "-f",
                f"value={vval}",
                check=False,
            )
        else:
            gh(
                "api",
                "-X",
                "PATCH",
                f"{base}/actions/variables/{vname}",
                "-f",
                f"name={vname}",
                "-f",
                f"value={vval}",
                check=False,
            )

    # hooks (match by config.url) - POST-or-PATCH
    existing_hooks: list[Any] = rundir.gh_paginate(f"{base}/hooks")
    by_url = {(h.get("config") or {}).get("url"): h.get("id") for h in existing_hooks if isinstance(h, dict)}
    for h in snap.get("hooks") or []:
        if not isinstance(h, dict):
            continue
        url = (h.get("config") or {}).get("url")
        events = h.get("events") or ["push"]
        body = ["-f", f"config[url]={url}", "-f", "config[content_type]=json"]
        for ev in events:
            body += ["-f", f"events[]={ev}"]
        if url in by_url and by_url[url]:
            gh("api", "-X", "PATCH", f"{base}/hooks/{by_url[url]}", *body, check=False)
        else:
            gh("api", "-X", "POST", f"{base}/hooks", *body, check=False)

    # rulesets: POST-or-PUT. Body goes via a temp file; `_gh` wires no stdin, so
    # `--input -` would send an empty body and drop the ruleset.
    existing_rs = rundir.gh_paginate(f"{base}/rulesets")
    rs_by_name = {r.get("name"): r.get("id") for r in existing_rs if isinstance(r, dict)}
    for r in snap.get("rulesets") or []:
        if not isinstance(r, dict):
            continue
        rid = rs_by_name.get(r.get("name"))
        fd, body_path = tempfile.mkstemp(prefix="ruleset-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as bf:
            json.dump(r, bf)
        url = f"{base}/rulesets/{rid}" if rid else f"{base}/rulesets"
        gh("api", "-X", "PUT" if rid else "POST", url, "--input", body_path, check=False)
        os.unlink(body_path)

    # Public mirrors keep vulnerability alerts ON and re-derive baseline-accepted
    # dismissals so `sddc security alerts` sees only genuinely-open findings. A
    # recreate resets both, and a settings call must never fail the publish, so
    # this is best-effort with loud warnings (see repo_dependabot._core).
    from sddc.commands.repo_dependabot._core import restore_public_alert_state

    restore_public_alert_state(owner, name, gh)
    _ = meta  # meta currently only informs the recreate step (caller)


def _create_or_update_release(
    owner: str,
    name: str,
    tag: str,
    title: str,
    notes_file: Path | None,
) -> None:
    """Latest-release-only: find-or-create-or-update the release for
    ``tag``. Historical releases are deliberately NOT replayed."""
    if notes_file is None:
        return
    base = f"/repos/{owner}/{name}"
    gh = _seam("_gh")
    existing = _seam("_gh_api_json")(f"{base}/releases/tags/{tag}")
    rid = existing.get("id") if isinstance(existing, dict) else None
    args = [
        "-F",
        f"name={title or tag}",
        "-F",
        f"body=@{notes_file}",
        "-F",
        "draft=false",
        "-F",
        "prerelease=false",
    ]
    if rid:
        gh("api", "-X", "PATCH", f"{base}/releases/{rid}", *args)
    else:
        gh("api", "-X", "POST", f"{base}/releases", "-F", f"tag_name={tag}", *args)


def _recreate_public(owner: str, name: str, snap: dict[str, Any]) -> None:
    """Idempotent: skip only if a repo *actually at* ``{owner}/{name}``
    already exists. Always forces issues/discussions/wiki/projects OFF
    regardless of snapshot (the user-decided invariant).

    Critical: after init-private renames ``{name}`` → ``{name}-private``,
    GitHub serves ``GET /repos/{owner}/{name}`` as a 301 redirect to
    the renamed private repo, and ``gh api`` follows it - returning a
    200 whose ``full_name`` is ``{owner}/{name}-private``. A naive
    "is it 200?" check is fooled by this redirect and skips creating
    the fresh public repo (this is exactly what broke the first
    meeting-scribe run - the public slot was left as a bare redirect
    to the private repo, so the public URL 404'd for anonymous users).
    We therefore require the returned ``full_name`` to match the
    requested path before treating the repo as already-present."""
    existing = _seam("_gh_api_json")(f"/repos/{owner}/{name}")
    if isinstance(existing, dict) and existing.get("full_name") == f"{owner}/{name}":
        click.echo(f"  {owner}/{name} already exists - skipping recreate")
        return
    if isinstance(existing, dict):
        click.echo(
            f"  GET /repos/{owner}/{name} redirected to "
            f"{existing.get('full_name')!r} (rename alias) - the fresh "
            "public repo does not exist yet; creating it"
        )
    meta = snap.get("repo_meta") or {}

    def _mb(key: str, default: bool = True) -> str:
        return "true" if meta.get(key, default) else "false"

    _seam("_gh")(
        "api",
        "-X",
        "POST",
        "/user/repos",
        "-f",
        f"name={name}",
        "-f",
        f"description={meta.get('description') or ''}",
        "-f",
        f"homepage={meta.get('homepage') or ''}",
        "-F",
        "private=false",
        "-F",
        "has_issues=false",
        "-F",
        "has_projects=false",
        "-F",
        "has_wiki=false",
        "-F",
        "has_discussions=false",
        "-F",
        f"allow_rebase_merge={_mb('allow_rebase_merge')}",
        "-F",
        f"allow_squash_merge={_mb('allow_squash_merge')}",
        "-F",
        f"allow_merge_commit={_mb('allow_merge_commit')}",
        "-F",
        f"allow_auto_merge={_mb('allow_auto_merge', False)}",
        "-F",
        f"delete_branch_on_merge={_mb('delete_branch_on_merge', False)}",
        "-F",
        "auto_init=false",
    )


def _publish_to(
    *,
    repo: Path,
    source_ref: str,
    public_owner: str,
    public_name: str,
    tag: str,
    message: str,
    notes_file: Path | None,
    release_title: str,
    run_dir: rundir.RunDir,
    skip_destroy: bool,
    skip_sandbox_gate: bool,
    source_repo_url: str | None,
    archive_ref_url: str | None,
    baseline_name: str | None = None,
) -> None:
    """The shared publish core. Builds an orphan from ``source_ref``
    (resolved against ``repo``'s origin), optionally deletes+recreates
    the public repo, then atomically pushes orphan+tag and restores
    replayable config + the single release object.

    ``skip_destroy`` - used by init-private (fresh public already
    created empty) and panic-button recovery.
    ``skip_sandbox_gate`` - internal only; init-private validates the
    same condition up-front so it's not re-checked here.
    ``source_repo_url`` - explicit guard against the iteration-5
    ordering bug: if the source-resolving origin equals the public
    URL, the source would be empty - abort before building anything.
    ``archive_ref_url`` - where to push the ``refs/heads/release/<tag>``
    archive ref (the private GitHub URL in the real flow). MUST be an
    explicit URL, NOT the clone's ``origin`` - a clone made from a
    local path has ``origin`` = that local path, so pushing the
    archive ref to the clone's origin would write a branch into the
    operator's local repo (or, worse, resolve to the wrong GitHub
    repo). ``None`` (sandbox rehearsal) skips the archive push
    entirely - there is no private repo to archive to.
    """
    public = f"{public_owner}/{public_name}"
    public_url = f"https://github.com/{public_owner}/{public_name}.git"

    git = _seam("_git")

    # ordering-bug guard
    origin_url = source_repo_url or _seam("_remote_url")(repo, "origin")
    if origin_url and _parse_owner_repo(origin_url) == (public_owner, public_name):
        raise click.ClickException(
            "init-private ordering bug: origin still points at "
            "fresh-public; source would be empty. Aborting before any "
            "orphan build."
        )

    # sandbox gate (unless explicitly skipped by init-private)
    if not skip_sandbox_gate and public in _PROD_TARGETS:
        if os.environ.get("SDDC_RELEASE_SKIP_SANDBOX") != "1":
            raise click.ClickException(
                f"{public} is a production target. Complete the sandbox "
                "rehearsal first, then set SDDC_RELEASE_SKIP_SANDBOX=1. "
                "(See plan §'Sandbox dress rehearsal'.)"
            )

    _seam("_ensure_source_clean")(repo, allow_dirty=False)
    source_sha = _seam("_resolve_source_ref")(repo, source_ref)
    run_dir.write_source_sha(source_sha)

    # snapshot (skipped if resuming past it and snapshot present)
    snap = run_dir.read_snapshot()
    if snap is None:
        snap = _seam("_snapshot_public")(public_owner, public_name)
        run_dir.write_snapshot(snap)
    offenders = _seam("_non_replayable_offenders")(snap)
    if offenders and not skip_destroy:
        # When skip_destroy (init-private fresh public) there is
        # nothing on the brand-new repo, so the matrix is vacuous.
        raise click.ClickException(
            "non-replayable state present on "
            f"{public}; remove it or do not adopt this workflow:\n  - " + "\n  - ".join(offenders)
        )

    # Phase-aware resume. The recorded phase tells us how far a prior
    # run got. Steps already completed are skipped; everything is also
    # individually idempotent so a stale phase (crash before the
    # set_phase write) is still safe.
    _resume_phase = run_dir.read_phase()
    _reached = rundir.PHASES.index(_resume_phase) if _resume_phase in rundir.PHASES else 0

    def _done(p: str) -> bool:
        return _reached >= rundir.PHASES.index(p)

    # Push-auth preflight proves git push works BEFORE deleting. On a
    # resume that already passed deletion the repo may not exist yet,
    # and the prior run already proved auth before it deleted - so
    # only verify while the repo still exists and we haven't entered
    # the destructive section.
    if not skip_destroy and not _done("delete-pending"):
        _seam("_verify_push_auth")(public_url)
    elif skip_destroy:
        _seam("_verify_push_auth")(public_url)

    # build orphan in the durable clone
    if not run_dir.clone_dir.exists():
        _clone_to_worktree(repo, run_dir.clone_dir, source_sha)
    if not (run_dir.clone_dir / ".gitignore").exists():
        raise click.ClickException(
            f"source ref {source_sha[:12]} has no .gitignore - refusing "
            "(would force-add every artifact; the cafa11c failure)."
        )
    import uuid

    orphan_branch = f"sddc-release-{uuid.uuid4().hex[:8]}"
    if git(run_dir.clone_dir, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip() not in {orphan_branch}:
        # build only if not already an orphan from a resumed run
        head_files = git(run_dir.clone_dir, "log", "-1", "--format=%P", check=False).stdout.strip()
        if head_files:  # has a parent ⇒ not yet orphaned
            # Generate the LLM wiki into the cleaned tree BEFORE the orphan commit
            # so it is both published and scanned by the gates below. Fail-closed
            # on stale-and-offline scans or an unsafe page. Canonical name keys the
            # audit/wiki caches off the real repo, not the temp ``clone`` dir.
            _seam("_build_wiki")(run_dir.clone_dir, baseline_name or public_name)
            _build_orphan_release(run_dir.clone_dir, orphan_branch, message, None, None)
    _run_precommit_scan(run_dir.clone_dir)
    # Fail-closed publish-readiness gate: operator-identity leakage (usernames /
    # home paths, company-domain, tracked .env*/.repo-audit/) that precommit's
    # secret scan does not cover. Runs on the orphan tree before any destruction.
    _run_preflight_scan(run_dir.clone_dir)
    # Fail-closed prose-hygiene gate: dashes / emoji / AI-speak / narration
    # comments in the published tree. The repos' own pre-push/CI runs the same
    # vendored checker, so a hit here means a locally-bypassed push.
    _run_prose_gate(run_dir.clone_dir)
    # Fail-closed, regression-vs-baseline security gate against the published tree
    # (override via SDDC_RELEASE_ALLOW_SECURITY=1). Loads the committed baseline by
    # name; --no-persist keeps the temp clone out of cache. ``baseline_name`` lets a
    # --sandbox rehearsal gate against the REAL repo's baseline instead of a
    # non-existent ``<repo>-sandbox`` one (which would gate against an empty set).
    _run_security_gate(run_dir.clone_dir, baseline_name or public_name, allow_security=False)
    _run_bootstrap_smoke_gate(run_dir.clone_dir, baseline_name or public_name)

    # archive ref → private (before any destruction). MUST target an
    # explicit URL, never the clone's `origin` (which is the local
    # source path). Skipped entirely in sandbox rehearsals.
    if archive_ref_url:
        if git(run_dir.clone_dir, "remote", "get-url", "archive-private", check=False).returncode == 0:
            git(run_dir.clone_dir, "remote", "set-url", "archive-private", archive_ref_url)
        else:
            git(run_dir.clone_dir, "remote", "add", "archive-private", archive_ref_url)
        # --no-verify: the orphan clone carries the source repo's pre-push hook
        # (core.hooksPath=.githooks), whose branch policy refuses any ref that is
        # not ``dev`` - including this ``release/<tag>`` archive ref. The hook is a
        # developer-workflow guard, irrelevant to release machinery, so we bypass
        # it here exactly as the authoritative public push does. Sandbox rehearsals
        # skip the archive push (archive_ref_url is None), so this path was never
        # exercised until the first real wipe-and-publish.
        git(
            run_dir.clone_dir,
            "push",
            "--no-verify",
            "--force",
            "archive-private",
            f"HEAD:refs/heads/release/{tag}",
        )
    else:
        click.echo("  (sandbox / no private: skipping archive-ref push)")

    if not skip_destroy:
        repo_exists = _seam("_gh_api_json")(f"/repos/{public}") is not None
        if not _done("deleted") and repo_exists:
            run_dir.set_phase("delete-pending")
            click.secho(
                f"ABOUT TO WIPE {public}\n"
                "  expected URL-404 window:   5-15s (hard limit 60s)\n"
                "  expected Pages-404 window: 30-90s (hard limit 20min)\n"
                f"  run dir (durable):         {run_dir.path}",
                fg="yellow",
            )
            _seam("_gh")("api", "-X", "DELETE", f"/repos/{public}")
            _poll_until_absent(public_owner, public_name)
            run_dir.set_phase("deleted")
        else:
            # already deleted in a prior run (resume), or never
            # existed - nothing to delete.
            click.echo(f"  (resume: {public} already deleted - skipping DELETE)")
            run_dir.set_phase("deleted")
        # _recreate_public is itself idempotent (GET → skip if 200).
        _recreate_public(public_owner, public_name, snap)
        run_dir.set_phase("recreated")
    else:
        # init-private path: public was just created empty
        _recreate_public(public_owner, public_name, snap)

    # Enable Actions BEFORE the push so the on:push workflows (CI/CodeQL/wiki-pages)
    # run live, not a dead startup_failure ("No jobs were run" email); idempotent.
    _seam("_gh")("api", "-X", "PUT", f"/repos/{public}/actions/permissions", "-F", "enabled=true", check=False)
    if not _done("pushed"):
        _atomic_push_branch_and_tag(run_dir.clone_dir, public_url, tag)
    run_dir.set_phase("pushed")

    if not _done("restored"):
        _restore_replayable_config(public_owner, public_name, snap)
    run_dir.set_phase("restored")

    if not _done("released"):
        _create_or_update_release(public_owner, public_name, tag, release_title, notes_file)
    run_dir.set_phase("released")

    _health_probe(public_owner, public_name, run_dir)
    run_dir.set_phase("succeeded")
    click.secho(
        f"✓ published {public}@{tag}\n  run dir: {run_dir.path}\n"
        f"  finalize when satisfied: sddc release finalize {run_dir.run_id}",
        fg="green",
        bold=True,
    )


def _poll_until_absent(owner: str, name: str) -> None:
    import time

    for delay in (1, 1, 2, 4, 8, 14):
        if _seam("_gh_api_json")(f"/repos/{owner}/{name}") is None:
            return
        time.sleep(delay)
    raise click.ClickException(
        f"{owner}/{name} still present 30s after DELETE - aborting "
        "(GitHub async-deletion lag exceeded). Run dir preserved."
    )


def _health_probe(owner: str, name: str, run_dir: rundir.RunDir) -> None:
    """Confirm the recreated repo reached steady state. On timeout do
    NOT roll back - leave state at published-unverified for the
    operator to inspect."""
    import time

    base = f"/repos/{owner}/{name}"
    api = _seam("_gh_api_json")
    meta = api(base)
    if not isinstance(meta, dict) or meta.get("default_branch") != "main":
        run_dir.set_phase("published-unverified")
        raise click.ClickException(
            f"health probe: {owner}/{name} not at expected steady state. "
            f"Run dir preserved at {run_dir.path}; inspect with "
            "`sddc release status`."
        )
    if api(f"{base}/contents/.gitignore?ref=main") is None:
        run_dir.set_phase("published-unverified")
        raise click.ClickException(
            f"health probe: orphan tree not visible on main. Run dir preserved at {run_dir.path}."
        )
    # Steady-state signal = wiki Pages DEPLOY success (other CI may lag/fail, must
    # NOT gate). Dispatch it explicitly: the orphan push to a fresh branch may not
    # match wiki-pages' path filter, so do not rely on a push-triggered run. Accept
    # any event (no event=push filter) so the workflow_dispatch run counts.
    gh = _seam("_gh")
    dispatch = ("api", "-X", "POST", f"{base}/actions/workflows/wiki-pages.yml/dispatches", "-f", "ref=main")
    gh(*dispatch, check=False)
    # The wiki Pages run is npm ci + astro build + pagefind on a cold public
    # runner, behind a queue: 10-15 min observed on first publishes (glean
    # 9m42s run time, aidp 5m32s queued before starting). Success returns
    # early, so a large cap only delays FAILURE detection; 300s false-failed
    # two otherwise healthy publishes as published-unverified.
    start = time.time()
    deadline = start + 1200
    redispatched = False
    while time.time() < deadline:
        runs = api(f"{base}/actions/runs")
        wf = (runs or {}).get("workflow_runs", []) if isinstance(runs, dict) else []
        pages = [
            r
            for r in wf
            if isinstance(r, dict)
            and (str(r.get("path", "")).endswith("wiki-pages.yml") or r.get("name") == "Wiki (GitHub Pages)")
        ]
        if pages:
            run = pages[0]
            if run.get("status") == "completed":
                if run.get("conclusion") == "success":
                    return
                break  # the Pages deploy itself failed - genuinely unverified
        elif not redispatched and time.time() > start + 60:
            gh(*dispatch, check=False)  # Actions enablement can lag the dispatch
            redispatched = True
        time.sleep(10)
    # Terminal: Pages deploy never confirmed - FAIL, no rollback (inspect manually).
    run_dir.set_phase("published-unverified")
    raise click.ClickException(
        "health probe: Pages/CI workflow did not confirm success within 20min - "
        f"published-unverified. Run dir preserved at {run_dir.path}; inspect with "
        "`sddc release status` (no rollback performed)."
    )
