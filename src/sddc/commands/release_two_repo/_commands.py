"""Two-repo release workflow - Click command entrypoints.

Commands
--------
* ``init-private`` - one-shot migration: rename current public to
                          ``<name>-private`` (preserving its GitHub repo
                          object + all PR/release history), create a
                          fresh empty public at the original name, then
                          first-publish into it.
* ``wipe-and-publish`` - delete + recreate the public repo, push a
                          single orphan + tag + release.
* ``snapshot-public`` - read-only audit dump of public repo state.
* ``status`` - side-by-side private/public summary.
* ``finalize`` - prune a completed durable run dir.

The pure / orchestration helpers live in :mod:`._helpers`. Patchable
seams are resolved through the package module at call time (see
:func:`._helpers._seam`) so the test-suite's package-level monkeypatches
are honoured unchanged after the split.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import click

from sddc import _release_run_dir as rundir

from ._helpers import (
    _PROD_TARGETS,
    _parse_owner_repo,
    _publish_to,
    _recreate_public,
    _seam,
    _snapshot_public,
)

__all__ = [
    "branch_align",
    "finalize",
    "init_private",
    "publish_all",
    "snapshot_public",
    "status",
    "wipe_and_publish",
]

# Ordered local-clone dir -> public slug for the full publish set. Order puts
# the bootstrap dependencies first (the appliance install.sh clones sddc-cli,
# provisioning, and autoswe by their public URL), then the apps. The slug is
# the per-repo `--yes-i-want-to-wipe` value.
_PUBLISH_ALL_TARGETS: tuple[tuple[str, str], ...] = (
    ("sddc-cli", "sddc-cli"),
    ("provisioning", "provisioning"),
    ("autoswe", "autoswe"),
    ("auto-sre", "autosre"),
    ("meetingscribe", "meetingscribe"),
    ("dapcli", "dapcli"),
    ("ppt-craft", "pptcraft"),
    ("website", "website"),
    ("glean-powershell", "glean-powershell"),
    ("aidp", "aidp"),
)


def _resolve_repos_dir(repos_dir: Path | None) -> Path:
    """Locate the directory holding the local repo clones.

    Explicit ``--repos-dir`` wins; otherwise prefer ``<state-repo>/repos`` and
    fall back to the appliance ``/data/repos`` layout.
    """
    if repos_dir:
        return repos_dir
    try:
        from sddc import creds

        cand = creds.state_root() / "repos"
        if cand.is_dir():
            return cand
    except Exception:
        pass
    return Path("/data/repos")


def _publish_one_subprocess(
    base: Path,
    local_dir: str,
    slug: str,
    source_ref: str,
    tag: str,
    message: str,
    align_main: bool,
    dry_run: bool,
) -> tuple[str, str]:
    """Publish one repo via isolated `sddc release` subprocesses (thread-safe,
    for `publish-all --jobs N`). Returns ``(slug, "ok" | "FAILED: ...")``."""
    path = base / local_dir
    try:
        if not path.is_dir():
            raise RuntimeError(f"no local clone at {path}")
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], cwd=path, capture_output=True, text=True
        ).stdout.strip()
        if dirty:
            raise RuntimeError("uncommitted changes; commit on dev before publishing.")
        public_url = _seam("_remote_url")(path, "public")
        if not public_url:
            raise RuntimeError("no 'public' remote. Run `sddc release init-private` first.")
        _, public_name = _parse_owner_repo(public_url)
        sddc = shutil.which("sddc") or "sddc"
        env = {**os.environ, "SDDC_RELEASE_SKIP_SANDBOX": "1"}

        def run(*args: str) -> None:
            proc = subprocess.run([sddc, *args], capture_output=True, text=True, env=env)
            if proc.returncode != 0:
                tail = (proc.stderr or proc.stdout).strip().splitlines()
                raise RuntimeError(tail[-1] if tail else f"exit {proc.returncode}")

        if align_main:
            run("release", "branch-align", "--repo", str(path), *(["--dry-run"] if dry_run else []))
            if not dry_run:
                # mirror dev->main locally so `--source main` resolves in the clone
                subprocess.run(["git", "branch", "-f", source_ref, "HEAD"], cwd=path, capture_output=True, text=True)
        wp = [
            "release",
            "wipe-and-publish",
            "--repo",
            str(path),
            "--source",
            source_ref,
            "--tag",
            tag,
            "--message",
            message,
            "--public-remote-name",
            "public",
            "--yes-i-want-to-wipe",
            public_name,
        ]
        if dry_run:
            wp.append("--dry-run")
        run(*wp)
        return (slug, "ok")
    except Exception as exc:  # aggregate per-repo; the caller reports all outcomes
        return (slug, f"FAILED: {exc}")


@click.command("init-private")
@click.option("--repo", type=click.Path(exists=True, file_okay=False, path_type=Path), required=True)
@click.option("--private-name", required=True, help="e.g. meeting-scribe-private")
@click.option("--public-remote-name", default="public", show_default=True)
@click.option("--initial-release-tag", required=True)
@click.option("--initial-release-message", required=True)
@click.option(
    "--initial-release-notes-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--allow-prod-first-publish",
    is_flag=True,
    default=False,
    help="REQUIRED for sddcinfo/meeting-scribe|autosre. Bypasses the "
    "inner sandbox gate (init-private validates it up-front instead).",
)
@click.option("--dry-run", is_flag=True, default=False)
def init_private(
    repo: Path,
    private_name: str,
    public_remote_name: str,
    initial_release_tag: str,
    initial_release_message: str,
    initial_release_notes_file: Path | None,
    allow_prod_first_publish: bool,
    dry_run: bool,
) -> None:
    """Rename the current public repo → ``<private-name>`` (preserving
    all PR/release/comment/watcher history), then create a fresh empty
    public at the original name and first-publish into it."""
    origin_url = _seam("_remote_url")(repo, "origin")
    if not origin_url:
        raise click.ClickException(f"no 'origin' remote in {repo}")
    owner, name = _parse_owner_repo(origin_url)
    public = f"{owner}/{name}"

    # 1-3 pre-flight
    meta = _seam("_gh_api_json")(f"/repos/{owner}/{name}")
    if not isinstance(meta, dict):
        raise click.ClickException(f"current public {public} not found")
    if meta.get("visibility") != "public" or meta.get("archived"):
        raise click.ClickException(
            f"{public} must be a non-archived public repo (got "
            f"visibility={meta.get('visibility')}, archived={meta.get('archived')})"
        )
    if _seam("_gh_api_json")(f"/repos/{owner}/{private_name}") is not None:
        raise click.ClickException(
            f"{owner}/{private_name} already exists - refusing (init is one-shot; this is not wipe-and-publish)."
        )
    _seam("_ensure_source_clean")(repo, allow_dirty=False)
    public_url = f"https://github.com/{owner}/{name}.git"
    _seam("_verify_push_auth")(public_url)

    # 5 snapshot + 6 non-replayable matrix (issues/discussions are NOT
    # abort triggers here - they move with the rename)
    snap = _seam("_snapshot_public")(owner, name)
    blocking = [
        o
        for o in _seam("_non_replayable_offenders")(snap)
        if not o.startswith(("issues", "discussions", "milestones", "pinned", "custom labels"))
    ]
    if blocking:
        raise click.ClickException(
            "non-replayable state on current public; remove first:\n  - " + "\n  - ".join(blocking)
        )

    # 6.5 prod-publish gate (checked here, up-front, not inside inner call)
    import os

    if public in _PROD_TARGETS and not allow_prod_first_publish and os.environ.get("SDDC_RELEASE_SKIP_SANDBOX") != "1":
        raise click.ClickException(
            f"{public} is a production target. The embedded first-publish "
            "would abort at the sandbox gate AFTER rename completes, "
            "leaving public empty. Pass --allow-prod-first-publish (after "
            "completing the sandbox rehearsal) or set "
            "SDDC_RELEASE_SKIP_SANDBOX=1."
        )

    if dry_run:
        click.echo(
            f"[dry-run] would: PATCH {public} private=true; rename → "
            f"{owner}/{private_name}; rewire local origin; create fresh "
            f"public {public}; first-publish {initial_release_tag}; "
            "protect private/main."
        )
        return

    run_dir = rundir.allocate(name, initial_release_tag, suffix="-init")
    run_dir.write_cli_args(
        {
            "command": "init-private",
            "repo": str(repo),
            "private_name": private_name,
            "initial_release_tag": initial_release_tag,
        }
    )
    # Persist the pre-rename snapshot so the embedded first-publish
    # (_publish_to) reuses it instead of re-fetching after the rename -
    # post-rename, GET /repos/{owner}/{name} redirects to the private
    # repo and snapshotting it would capture the wrong repo (and 403
    # on protection for a free-tier private repo). The snapshot MUST
    # be the one taken while the repo was still the public original.
    run_dir.write_snapshot(snap)

    # ── DESTRUCTIVE ──
    run_dir.set_phase("visibility-private", vocab=rundir.INIT_PRIVATE_PHASES)
    _seam("_gh")("api", "-X", "PATCH", f"/repos/{owner}/{name}", "-F", "private=true")
    run_dir.set_phase("renamed", vocab=rundir.INIT_PRIVATE_PHASES)
    _seam("_gh")("api", "-X", "PATCH", f"/repos/{owner}/{name}", "-f", f"name={private_name}")

    # step 10 - rewire local origin BEFORE creating fresh public.
    # HTTPS (not SSH): this environment authenticates via GH_TOKEN +
    # the gh https credential helper (CLAUDE.md). SSH host-key verify
    # fails here, and a broken `git fetch` AFTER the rename would
    # strand the migration past the irreversible step.
    private_url = f"https://github.com/{owner}/{private_name}.git"
    # Unconditionally point origin at the clean private URL. We already
    # parsed (owner, name) from this very origin and the whole premise
    # of init-private is "origin IS the repo being migrated", so an
    # exact-string guard adds no safety - and it actively FAILS on a
    # tokenised origin (e.g. https://x-access-token:ghp_…@github.com/…
    # - which is also a credential-hygiene problem on its own). Setting
    # the clean tokenless URL both fixes the rewire and scrubs any
    # inline PAT from the active remote.
    _seam("_git")(repo, "remote", "set-url", "origin", private_url)
    _seam("_git")(repo, "fetch", "origin", "--tags", check=False)
    _seam("_git")(repo, "branch", "--set-upstream-to=origin/main", "main", check=False)
    run_dir.set_phase("origin-rewired", vocab=rundir.INIT_PRIVATE_PHASES)

    # step 11 - fresh empty public
    _recreate_public(owner, name, snap)
    run_dir.set_phase("public-created", vocab=rundir.INIT_PRIVATE_PHASES)

    # step 12 - add public remote + topics
    if _seam("_git")(repo, "remote", "get-url", public_remote_name, check=False).returncode == 0:
        _seam("_git")(repo, "remote", "set-url", public_remote_name, public_url)
    else:
        _seam("_git")(repo, "remote", "add", public_remote_name, public_url)
    run_dir.set_phase("public-remote-added", vocab=rundir.INIT_PRIVATE_PHASES)

    # step 13 - first publish into the fresh empty public
    run_dir.set_phase("first-publish", vocab=rundir.INIT_PRIVATE_PHASES)
    _publish_to(
        repo=repo,
        source_ref=initial_release_tag,
        public_owner=owner,
        public_name=name,
        tag=initial_release_tag,
        message=initial_release_message,
        notes_file=initial_release_notes_file,
        release_title=initial_release_tag,
        run_dir=run_dir,
        skip_destroy=True,
        skip_sandbox_gate=True,
        source_repo_url=private_url,
        archive_ref_url=private_url,
    )

    # step 14 - protect private/main (best-effort). Branch protection
    # and rulesets on a PRIVATE repo require a paid plan; on free tier
    # GitHub returns 403 "Upgrade to GitHub Pro". This is a hard
    # platform limitation, not a recoverable error - so attempt it,
    # but on the Pro-gated 403 emit a loud, actionable WARNING rather
    # than silently pretending main is protected.
    prot = _seam("_gh")(
        "api",
        "-X",
        "PUT",
        f"/repos/{owner}/{private_name}/branches/main/protection",
        "-F",
        "required_pull_request_reviews[required_approving_review_count]=1",
        "-F",
        "required_pull_request_reviews[dismiss_stale_reviews]=true",
        "-F",
        "enforce_admins=false",
        "-F",
        "required_status_checks[strict]=true",
        "-f",
        "required_status_checks[contexts][]=tests",
        "-F",
        "restrictions=",
        "-F",
        "allow_force_pushes=false",
        "-F",
        "allow_deletions=false",
        check=False,
    )
    if prot.returncode != 0:
        if "Upgrade to GitHub Pro" in prot.stderr or "403" in prot.stderr:
            click.secho(
                f"  ⚠ WARNING: could not protect {owner}/{private_name}@main - "
                "branch protection on a PRIVATE repo requires a paid GitHub "
                "plan (free tier returned 403). main is NOT protected. "
                "Rely on the local pre-push hook + PR discipline, or upgrade "
                "the plan to enforce server-side.",
                fg="yellow",
            )
        else:
            click.secho(
                f"  ⚠ WARNING: branch-protection PUT failed: {prot.stderr.strip()}",
                fg="yellow",
            )
    run_dir.set_phase("protected", vocab=rundir.INIT_PRIVATE_PHASES)
    run_dir.set_phase("succeeded", vocab=rundir.INIT_PRIVATE_PHASES)

    pr_count = _seam("_gh")(
        "pr",
        "list",
        "-R",
        f"{owner}/{private_name}",
        "--state",
        "all",
        "--json",
        "number",
        "--jq",
        "length",
        check=False,
    ).stdout.strip()
    click.secho(
        f"✓ init-private complete\n"
        f"  private: {owner}/{private_name} ({pr_count} PRs preserved)\n"
        f"  public:  {owner}/{name} (fresh, 0 PRs)\n"
        f"  origin → private (HTTPS), {public_remote_name} → public (HTTPS)",
        fg="green",
        bold=True,
    )


@click.command("wipe-and-publish")
@click.option("--repo", type=click.Path(exists=True, file_okay=False, path_type=Path), required=True)
@click.option("--source", "source_ref", required=True, help="tag/branch/SHA on private")
@click.option("--tag", required=True)
@click.option("--message", required=True)
@click.option("--public-remote-name", default="public", show_default=True)
@click.option(
    "--release-notes-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option("--release-title", default="")
@click.option("--sandbox", default=None, help="Target a sandbox repo instead (rehearsal).")
@click.option(
    "--baseline-name",
    default=None,
    help="Security-gate baseline name override. With --sandbox, set this to the REAL "
    "public slug (e.g. --baseline-name meetingscribe) so the rehearsal gates against "
    "the real baseline instead of a non-existent <repo>-sandbox (empty) one.",
)
@click.option("--resume-from", default=None, help="Run-id of a prior partial run.")
@click.option(
    "--skip-destroy",
    is_flag=True,
    default=False,
    hidden=True,
    help="Recovery-only: reuse the existing (empty) public repo.",
)
@click.option("--dry-run", is_flag=True, default=False)
@click.option(
    "--yes-i-want-to-wipe",
    "confirm",
    default=None,
    metavar="REPO_NAME",
    help="Destructive confirmation. Must equal the parsed public repo "
    "name exactly (e.g. --yes-i-want-to-wipe meeting-scribe). "
    "Tab-completion never supplies this; the operator types the name.",
)
def wipe_and_publish(
    repo: Path,
    source_ref: str,
    tag: str,
    message: str,
    public_remote_name: str,
    release_notes_file: Path | None,
    release_title: str,
    sandbox: str | None,
    baseline_name: str | None,
    resume_from: str | None,
    skip_destroy: bool,
    dry_run: bool,
    confirm: str | None,
) -> None:
    """Delete + recreate the public repo, then publish a single orphan
    commit + tag + release.

    Requires ``--yes-i-want-to-wipe <repo-name>`` exactly matching the
    parsed public repo name.
    """
    if sandbox:
        public_owner, public_name = _parse_owner_repo(sandbox)
        # Rehearsal: there is no private repo to archive to. Skip the
        # archive-ref push so we never write a branch into the real
        # source repo's origin.
        archive_ref_url: str | None = None
    else:
        public_url = _seam("_remote_url")(repo, public_remote_name)
        if not public_url:
            raise click.ClickException(f"no '{public_remote_name}' remote. Run `sddc release init-private` first.")
        public_owner, public_name = _parse_owner_repo(public_url)
        # Real flow: archive ref goes to the PRIVATE GitHub repo, which
        # is the source repo's configured `origin` remote (post-init
        # `origin` = private). Resolved explicitly - never the clone's
        # origin (that is the local path).
        archive_ref_url = _seam("_remote_url")(repo, "origin")

    if confirm != public_name and not dry_run:
        raise click.ClickException(
            f"refusing: pass --yes-i-want-to-wipe {public_name} "
            f"(got {confirm!r}). The confirmation must exactly match "
            "the public repo name."
        )

    if dry_run:
        click.echo(f"[dry-run] would delete+recreate {public_owner}/{public_name}, publish {tag} from {source_ref}.")
        return

    if resume_from:
        run_dir = rundir.resolve(resume_from)
        phase = run_dir.read_phase()
        click.echo(f"resuming {run_dir.run_id} from phase={phase}")
        if phase == "succeeded":
            click.echo("already succeeded - nothing to do")
            return
    else:
        run_dir = rundir.allocate(public_name, tag)
        run_dir.write_cli_args(
            {
                "command": "wipe-and-publish",
                "repo": str(repo),
                "source": source_ref,
                "tag": tag,
                "public": f"{public_owner}/{public_name}",
            }
        )

    _publish_to(
        repo=repo,
        source_ref=source_ref,
        public_owner=public_owner,
        public_name=public_name,
        tag=tag,
        message=message,
        notes_file=release_notes_file,
        release_title=release_title,
        run_dir=run_dir,
        skip_destroy=skip_destroy,
        skip_sandbox_gate=False,
        source_repo_url=None,
        archive_ref_url=archive_ref_url,
        baseline_name=baseline_name,
    )


@click.command("publish-all")
@click.option(
    "--repos-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Directory holding the local repo clones (default: <state-repo>/repos, else /data/repos).",
)
@click.option("--source", "source_ref", default="main", show_default=True, help="Ref to publish from on each repo.")
@click.option("--tag", default="v1.0", show_default=True)
@click.option("--message", default="Public release", show_default=True)
@click.option(
    "--align-main/--no-align-main",
    "align_main",
    default=True,
    show_default=True,
    help="Run branch-align (dev tip -> main) on each repo before publishing.",
)
@click.option("--only", multiple=True, help="Limit to these public slugs (repeatable).")
@click.option(
    "--continue-on-error",
    is_flag=True,
    default=False,
    help="Keep going past a failing repo; report all outcomes at the end.",
)
@click.option("--dry-run", is_flag=True, default=False)
@click.option(
    "--jobs",
    "-j",
    type=int,
    default=1,
    show_default=True,
    help="Publish this many repos concurrently. Each repo's wipe+publish is "
    "independent, so >1 cuts wall-clock (the per-repo Pages health-probe is the "
    "long pole). 3-4 is a good speed/rate-limit balance.",
)
@click.option(
    "--yes-i-want-to-wipe-all",
    "confirm_all",
    is_flag=True,
    default=False,
    help="Destructive confirmation: wipe + republish EVERY public repo.",
)
@click.pass_context
def publish_all(
    ctx: click.Context,
    repos_dir: Path | None,
    source_ref: str,
    tag: str,
    message: str,
    align_main: bool,
    only: tuple[str, ...],
    continue_on_error: bool,
    dry_run: bool,
    jobs: int,
    confirm_all: bool,
) -> None:
    """Publish ALL public repos with the standing release defaults.

    Bakes in the fixed policy so there are no per-run questions: publish
    ``--source main``, skip the sandbox rehearsal (sets
    ``SDDC_RELEASE_SKIP_SANDBOX=1``), tag ``v1.0`` / "Public release", across
    every production target. Each repo must already be committed on its
    publish source; a dirty working tree aborts that repo.
    """
    if not confirm_all and not dry_run:
        raise click.ClickException("refusing: pass --yes-i-want-to-wipe-all to wipe + republish every public repo.")

    base = _resolve_repos_dir(repos_dir).resolve()  # absolute: the publish clones by this path
    only_set = set(only)
    targets = [(d, s) for (d, s) in _PUBLISH_ALL_TARGETS if not only_set or s in only_set]
    if not targets:
        raise click.ClickException(f"no targets match --only {list(only)!r}")

    # Standing policy: straight to prod, no sandbox rehearsal.
    os.environ["SDDC_RELEASE_SKIP_SANDBOX"] = "1"

    if jobs > 1:
        # Parallel: each repo's wipe+publish is independent, so run up to `jobs`
        # at once via subprocesses (process-isolated, unlike ctx.invoke). The
        # gh-api rate-limit retry in _gh_api_json keeps the health probes robust
        # under concurrency.
        from concurrent.futures import ThreadPoolExecutor

        click.echo(f"\npublishing {len(targets)} repos, up to {jobs} at a time ...")
        with ThreadPoolExecutor(max_workers=jobs) as ex:
            par = list(
                ex.map(
                    lambda t: _publish_one_subprocess(base, t[0], t[1], source_ref, tag, message, align_main, dry_run),
                    targets,
                )
            )
        click.secho("\n=== publish-all summary ===", bold=True)
        for slug, outcome in par:
            click.secho(f"  {slug}: {outcome}", fg="green" if outcome == "ok" else "red")
        failed = [s for s, o in par if o != "ok"]
        if failed:
            raise click.ClickException(f"{len(failed)} repo(s) failed: {', '.join(failed)}")
        click.secho(f"all {len(par)} repos published.", fg="green")
        return

    results: list[tuple[str, str]] = []
    aborted = False
    for local_dir, slug in targets:
        path = base / local_dir
        click.secho(f"\n=== publish-all: {slug} ({path}) ===", bold=True)
        try:
            if not path.is_dir():
                raise click.ClickException(f"no local clone at {path}")
            dirty = subprocess.run(
                ["git", "status", "--porcelain"], cwd=path, capture_output=True, text=True
            ).stdout.strip()
            if dirty:
                raise click.ClickException("uncommitted changes; commit on dev before publishing.")
            public_url = _seam("_remote_url")(path, "public")
            if not public_url:
                raise click.ClickException("no 'public' remote. Run `sddc release init-private` first.")
            _, public_name = _parse_owner_repo(public_url)
            if align_main:
                ctx.invoke(branch_align, repo=path, dry_run=dry_run)
                if not dry_run:
                    # branch-align pushed dev->origin/main; mirror it to a local
                    # branch at the same tip so `--source main` resolves in this
                    # clone (a bare ref name never resolves a remote-tracking
                    # ref, and a stale local main would publish old content).
                    subprocess.run(
                        ["git", "branch", "-f", source_ref, "HEAD"],
                        cwd=path,
                        capture_output=True,
                        text=True,
                    )
            ctx.invoke(
                wipe_and_publish,
                repo=path,
                source_ref=source_ref,
                tag=tag,
                message=message,
                public_remote_name="public",
                release_notes_file=None,
                release_title="",
                sandbox=None,
                baseline_name=None,
                resume_from=None,
                skip_destroy=False,
                dry_run=dry_run,
                confirm=public_name,
            )
            results.append((slug, "ok"))
            click.secho(f"  {slug}: ok", fg="green")
        except Exception as exc:
            results.append((slug, f"FAILED: {exc}"))
            click.secho(f"  {slug}: FAILED: {exc}", fg="red")
            if not continue_on_error:
                aborted = True
                break

    click.secho("\n=== publish-all summary ===", bold=True)
    done = {s for s, _ in results}
    for slug, outcome in results:
        click.echo(f"  {slug}: {outcome}")
    if aborted:
        for _, slug in targets:
            if slug not in done:
                click.echo(f"  {slug}: skipped (stopped after a failure; use --continue-on-error)")
    failed = [s for s, o in results if o != "ok"]
    if failed:
        raise click.ClickException(f"{len(failed)} repo(s) failed: {', '.join(failed)}")
    click.secho(f"all {len(results)} repos published.", fg="green")


@click.command("snapshot-public")
@click.option("--repo", type=click.Path(exists=True, file_okay=False, path_type=Path), required=True)
@click.option("--public-remote-name", default="public", show_default=True)
@click.option("--out", type=click.Path(dir_okay=False, path_type=Path), required=True)
def snapshot_public(repo: Path, public_remote_name: str, out: Path) -> None:
    """Read-only: dump the public repo's full state to a JSON file."""
    url = _seam("_remote_url")(repo, public_remote_name) or _seam("_remote_url")(repo, "origin")
    if not url:
        raise click.ClickException("no public/origin remote found")
    owner, name = _parse_owner_repo(url)
    snap = _snapshot_public(owner, name)
    out.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
    offenders = _seam("_non_replayable_offenders")(snap)
    click.echo(f"snapshot written: {out}")
    if offenders:
        click.secho("non-replayable state present:", fg="yellow")
        for o in offenders:
            click.echo(f"  - {o}")


@click.command("status")
@click.option("--repo", type=click.Path(exists=True, file_okay=False, path_type=Path), required=True)
@click.option("--public-remote-name", default="public", show_default=True)
@click.option("--list-runs", is_flag=True, default=False)
@click.option("--json", "as_json", is_flag=True, default=False)
def status(repo: Path, public_remote_name: str, list_runs: bool, as_json: bool) -> None:
    """Side-by-side private/public summary."""
    if list_runs:
        for rd in rundir.list_runs():
            click.echo(f"{rd.run_id}\tphase={rd.read_phase()}")
        return

    origin = _seam("_remote_url")(repo, "origin")
    public = _seam("_remote_url")(repo, public_remote_name)
    out: dict[str, Any] = {}
    if origin:
        po, pn = _parse_owner_repo(origin)
        meta = _seam("_gh_api_json")(f"/repos/{po}/{pn}")
        prs = _seam("_gh")(
            "pr", "list", "-R", f"{po}/{pn}", "--state", "all", "--json", "number", "--jq", "length", check=False
        ).stdout.strip()
        out["private"] = {
            "repo": f"{po}/{pn}",
            "created_at": meta.get("created_at") if isinstance(meta, dict) else None,
            "prs": prs,
        }
    if public:
        po, pn = _parse_owner_repo(public)
        meta = _seam("_gh_api_json")(f"/repos/{po}/{pn}")
        rels = rundir.gh_paginate(f"/repos/{po}/{pn}/releases")
        out["public"] = {
            "repo": f"{po}/{pn}",
            "created_at": meta.get("created_at") if isinstance(meta, dict) else None,
            "releases": len(rels),
        }
    if as_json:
        click.echo(json.dumps(out, indent=2, sort_keys=True))
        return
    for role, info in out.items():
        click.secho(f"{role}  {info.get('repo')}", bold=True)
        for k, v in info.items():
            if k != "repo":
                click.echo(f"  {k}: {v}")


@click.command("branch-align")
@click.option(
    "--repo",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=True,
    help="Local clone of the private repo to align.",
)
@click.option("--dry-run", is_flag=True, default=False, help="Print actions without executing.")
def branch_align(repo: Path, dry_run: bool) -> None:
    """Create `main` from current `dev` tip and set it as the default branch.

    \b
    Steps:
      1. Push HEAD to origin/main (creates main if missing)
      2. Set GitHub default branch to main
      3. Update .githooks/pre-push to allow main pushes
      4. Add main to push: branches: in .github/workflows/*.yml

    Idempotent - safe to re-run if main already exists.
    """
    import re
    import subprocess

    git = _seam("_git")
    gh = _seam("_gh")

    def run(label: str, cmd: list[str], cwd: Path = repo) -> None:
        if dry_run:
            click.echo(f"  [DRY-RUN] {' '.join(cmd)}")
            return
        click.echo(f"  {label} ...")
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        if result.returncode != 0:
            raise click.ClickException(f"{label} failed: {result.stderr.strip()[:300]}")

    # Detect remote owner/repo from origin URL.
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise click.ClickException(f"Cannot determine origin URL: {result.stderr.strip()}")
    origin_url = result.stdout.strip()
    # Expect https://github.com/owner/name or git@github.com:owner/name
    m = re.search(r"[:/]([^/]+/[^/]+?)(?:\.git)?$", origin_url)
    if not m:
        raise click.ClickException(f"Cannot parse owner/repo from: {origin_url}")
    owner_repo = m.group(1)

    click.echo(f"=== branch-align: {repo.name} ({owner_repo}) ===")

    # Step 1: Push HEAD to origin/main (create / fast-forward, else safe-force).
    # --no-verify: creating main from dev is the blessed release action. The
    # pre-push hook's "no direct push to main" rule guards against manual
    # mistakes, not the release tooling (which matches the public push below).
    if dry_run:
        click.echo("  [DRY-RUN] git push --no-verify origin HEAD:main")
    else:
        click.echo("  Push HEAD to origin/main ...")
        push = subprocess.run(
            ["git", "push", "--no-verify", "origin", "HEAD:main"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if push.returncode != 0:
            stderr = push.stderr.strip()
            if not any(s in stderr for s in ("fetch first", "non-fast-forward", "rejected")):
                raise click.ClickException(f"Push HEAD to origin/main failed: {stderr[:300]}")
            # main diverged. Overwriting is safe ONLY if every commit on
            # origin/main already exists (as an equivalent patch) in HEAD;
            # otherwise main carries unmerged work and we must not clobber it.
            subprocess.run(["git", "fetch", "origin"], cwd=repo, capture_output=True, text=True)
            cherry = subprocess.run(
                ["git", "cherry", "HEAD", "origin/main"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            unique = [ln for ln in cherry.stdout.splitlines() if ln.startswith("+")]
            if unique:
                raise click.ClickException(
                    f"origin/main has {len(unique)} commit(s) not on dev. "
                    "Reconcile (merge to dev) before releasing; refusing to force main."
                )
            click.echo("  origin/main is fully contained in dev; safe-forcing main = dev tip ...")
            force = subprocess.run(
                ["git", "push", "--no-verify", "--force-with-lease", "origin", "HEAD:main"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            if force.returncode != 0:
                raise click.ClickException(f"force push to main failed: {force.stderr.strip()[:300]}")

    # Step 2: Set GitHub default branch to main.
    if dry_run:
        click.echo(f"  [DRY-RUN] gh repo edit {owner_repo} --default-branch main")
    else:
        click.echo("  Setting GitHub default branch to main ...")
        result = subprocess.run(
            ["gh", "repo", "edit", owner_repo, "--default-branch", "main"],
            capture_output=True,
            text=True,
            env=_seam("_env_passthrough")(),
        )
        if result.returncode != 0:
            click.echo(f"  WARNING: gh repo edit failed: {result.stderr.strip()[:200]}")

    # Step 3: Update .githooks/pre-push to allow main.
    hook_file = repo / ".githooks" / "pre-push"
    if hook_file.exists():
        content = hook_file.read_text()
        if "main" not in content:
            # Patterns like: refs/heads/dev is allowed
            updated = content.replace('refs/heads/dev"', 'refs/heads/dev" || [ "$local_ref" = "refs/heads/main" ]')
            if updated != content:
                if not dry_run:
                    hook_file.write_text(updated)
                click.echo("  Updated .githooks/pre-push to allow main.")
            else:
                click.echo("  .githooks/pre-push: pattern not found, skipping auto-update.")
        else:
            click.echo("  .githooks/pre-push already allows main.")
    else:
        click.echo("  No .githooks/pre-push found, skipping.")

    # Step 4: Add main to GitHub Actions workflow push triggers.
    workflows_dir = repo / ".github" / "workflows"
    if workflows_dir.exists():
        for wf in sorted(workflows_dir.glob("*.yml")):
            text = wf.read_text()
            if "push:" in text and "branches:" in text and "main" not in text:
                updated = re.sub(
                    r"(branches:\s*\n(\s+)-\s*dev\b)",
                    r"\1\n\2- main",
                    text,
                )
                if updated != text:
                    if not dry_run:
                        wf.write_text(updated)
                    click.echo(f"  Updated {wf.name}: added main to push branches.")
                else:
                    click.echo(f"  {wf.name}: could not auto-update push branches.")
            elif "main" in text:
                click.echo(f"  {wf.name}: main already present.")

    click.echo(f"\nbranch-align complete for {owner_repo}.")
    click.echo("  dev remains the working branch; main is the stable/release branch.")


@click.command("finalize")
@click.argument("run_id")
@click.option(
    "--force-prune-failed",
    is_flag=True,
    default=False,
    help="Allow pruning a published-unverified run (manual sign-off).",
)
def finalize(run_id: str, force_prune_failed: bool) -> None:
    """Prune a completed durable run dir."""
    rd = rundir.resolve(run_id)
    phase = rd.read_phase()
    if phase == "succeeded":
        rundir.prune(rd)
        click.secho(f"pruned {run_id}", fg="green")
        return
    if phase == "published-unverified":
        if not force_prune_failed:
            raise click.ClickException(
                f"{run_id} is published-unverified - pass --force-prune-failed to prune after manual sign-off."
            )
        rundir.prune(rd)
        click.secho(f"pruned {run_id} (forced)", fg="yellow")
        return
    raise click.ClickException(
        f"{run_id} is at phase={phase} - partial runs are kept for `--resume-from`. Not pruning."
    )
