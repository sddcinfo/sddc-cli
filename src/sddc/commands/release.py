"""Safe public-release publisher for sddcinfo-managed repos.

Motivation
----------
On 2026-04-20 a public release of ``meeting-scribe`` was produced
by manipulating the user's live working tree with ad-hoc
``git checkout --orphan`` / ``git rm -rf`` sequences. Two things
went wrong:

1. The tracked ``.gitignore`` was removed from the index, so the
   subsequent ``git add .`` swept in ``certs/*.pem``, ``meetings/``
   audio, ``benchmarks/samples/*.wav``, and ``containers/tts/``
   voice files. That was commit ``cafa11c`` - a dirty orphan that
   almost became the public tip.
2. When the dirty orphan was scrapped, ``git rm`` against the bad
   paths deleted them from the **working tree** as well as the
   index. The gitignored working-tree copies were permanently
   lost from the user's live clone; only a reboot-time reminder
   revealed some had survived and the rest had to be recovered
   from the ``cafa11c`` blob.

Both failures trace to a single root cause: the release workflow
ran in the user's live clone. ``sddc release publish`` removes
that class of failure entirely by cloning the source repo to a
throwaway directory, building the public tip there, and pushing
from the clone. The user's working tree is never touched.

Flow
----
1. ``git clone --no-hardlinks`` the source repo to a tempdir.
2. Check out the requested source ref in the clone.
3. ``git checkout --orphan`` the release branch.
4. Re-stage via ``git rm -rf --cached .`` + ``git add .`` so
   ``.gitignore`` filters the tree. (If ``.gitignore`` is missing
   we refuse outright - that was the exact cafa11c trigger.)
5. Run ``sddc precommit`` against the staged set as a last-
   chance safety. Any block-level hit aborts.
6. Commit with the supplied message.
7. ``--dry-run``: keep the clone, print the diff stats, exit.
   Otherwise ``git push --force-with-lease`` to origin's target
   branch, then clean up the clone.

The command is idempotent in the sense that a second run
produces a fresh clone; nothing about the source repo or
remote accumulates state between runs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

import click

# ── Git plumbing ───────────────────────────────────────────────


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


def _git(cwd: Path, *args: str, check: bool = True) -> GitResult:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise click.ClickException(f"git {' '.join(args)} failed in {cwd}:\n{proc.stderr.strip()}")
    return GitResult(proc.returncode, proc.stdout, proc.stderr)


def _resolve_source_ref(repo: Path, ref: str) -> str:
    """Accept a branch name, tag, or SHA - return the full SHA."""
    return _git(repo, "rev-parse", "--verify", ref).stdout.strip()


def _remote_tip(repo: Path, remote: str, branch: str) -> str | None:
    """Current SHA on ``<remote>/<branch>``, or None if the ref does not exist."""
    result = _git(
        repo,
        "ls-remote",
        "--exit-code",
        remote,
        f"refs/heads/{branch}",
        check=False,
    )
    if result.returncode != 0:
        return None
    line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    return line.split()[0] if line else None


def _commit_stat(repo: Path, sha: str) -> dict[str, int]:
    """Return {files, insertions} for a single commit."""
    out = _git(repo, "show", "--stat", "--format=", sha).stdout
    lines = [line for line in out.splitlines() if line.strip()]
    summary = lines[-1] if lines else ""
    files = 0
    insertions = 0
    # Summary looks like: " 279 files changed, 89260 insertions(+)"
    for token in summary.split(","):
        token = token.strip()
        if token.endswith("files changed") or token.endswith("file changed"):
            files = int(token.split()[0])
        elif "insertion" in token:
            insertions = int(token.split()[0])
    return {"files": files, "insertions": insertions}


# ── Clone + release workflow ───────────────────────────────────


def _ensure_source_clean(repo: Path, *, allow_dirty: bool) -> None:
    """Refuse to release from a repo with staged / unstaged changes.

    When ``allow_dirty=True`` (dry-run), we warn and proceed -
    the user is iterating and the clone uses a named ref anyway.
    When ``allow_dirty=False`` (real publish), we abort. Committed
    source refs are a hard requirement for reproducible releases.
    """
    status = _git(repo, "status", "--porcelain").stdout
    if not status.strip():
        return
    if allow_dirty:
        click.secho(
            "[sddc release] warning: source repo has uncommitted "
            "changes. They are NOT included in the release because "
            "we snapshot a named ref, but the dirty tree suggests "
            "you might publish a different ref than you expected.",
            fg="yellow",
        )
        return
    raise click.ClickException(
        f"Source repo {repo} has uncommitted changes. Commit, stash, "
        "or revert before running `sddc release publish` (or use "
        "`--dry-run` to iterate without pushing)."
    )


def _clone_to_worktree(source: Path, dest: Path, ref: str) -> None:
    """Clone ``source`` into ``dest`` and check out ``ref``.

    We use ``--no-hardlinks`` so the clone's object store is
    physically independent of the source's - any destructive
    operation in the clone cannot corrupt the source .git.
    """
    _git(
        source,
        "clone",
        "--no-hardlinks",
        "--quiet",
        str(source),
        str(dest),
    )
    _git(dest, "checkout", "--quiet", ref)


def _build_orphan_release(
    clone: Path,
    branch: str,
    message: str,
    author_name: str | None,
    author_email: str | None,
) -> str:
    """Turn the clone's current tree into a clean orphan commit.

    Returns the new commit SHA. .gitignore is re-read by `git add`
    automatically, so the orphan commit includes only files the
    repo's .gitignore permits.
    """
    gitignore = clone / ".gitignore"
    if not gitignore.exists():
        raise click.ClickException(
            "Refusing to build release: .gitignore is missing at "
            f"{gitignore}. Without it, `git add .` would sweep in "
            "every gitignored artifact in the tree - that is the exact "
            "failure that produced cafa11c."
        )

    _git(clone, "checkout", "--orphan", branch)
    _git(clone, "rm", "-rf", "--cached", "--quiet", ".")
    _git(clone, "add", ".")

    # Always pin an author identity so the orphan release commit succeeds even
    # where git has no global user configured - CI runners and freshly
    # provisioned appliances have none, and relying on it made `git commit` fail
    # with "Author identity unknown". An explicit author_name/email overrides the
    # project default.
    name = author_name or "sddc.info"
    email = author_email or "sddc@sddc.info"
    commit_args = ["-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "--quiet", "-m", message]
    _git(clone, *commit_args)

    return _git(clone, "rev-parse", "HEAD").stdout.strip()


def _run_precommit_scan(clone: Path) -> None:
    """Run ``sddc precommit --include-all-tracked`` against the clone.

    Runs after the orphan commit so ``git ls-files`` sees the
    exact set of paths the release will publish. Block-level hits
    abort the release.
    """
    sddc_bin = shutil.which("sddc")
    if sddc_bin is None:
        raise click.ClickException(
            "`sddc` executable not on PATH - cannot run precommit scan. "
            "Reinstall sddc-cli (e.g. `uv pip install -e sddc-cli`)."
        )
    result = subprocess.run(
        [sddc_bin, "precommit", "--repo", str(clone), "--include-all-tracked"],
        capture_output=True,
        text=True,
        check=False,
    )
    click.echo(result.stdout.rstrip())
    if result.stderr.strip():
        click.echo(result.stderr.rstrip(), err=True)
    if result.returncode != 0:
        raise click.ClickException("sddc precommit blocked the release - see scan output above.")


def _run_preflight_scan(clone: Path) -> None:
    """Run ``sddc repo preflight`` against the orphan clone before publishing.

    Fail-closed publish-readiness gate. precommit catches secrets, but only
    ``repo preflight`` blocks operator-identity leakage - usernames / home
    paths, company-domain references, and tracked ``.env*`` / ``.repo-audit/``.
    Runs after the orphan commit so it sees the exact published file set; a leak
    rule firing (exit 1) aborts the release before any destructive step.
    """
    sddc_bin = shutil.which("sddc")
    if sddc_bin is None:
        raise click.ClickException(
            "`sddc` executable not on PATH - cannot run preflight scan. "
            "Reinstall sddc-cli (e.g. `uv pip install -e sddc-cli`)."
        )
    result = subprocess.run(
        [sddc_bin, "repo", "preflight", str(clone)],
        capture_output=True,
        text=True,
        check=False,
    )
    click.echo(result.stdout.rstrip())
    if result.stderr.strip():
        click.echo(result.stderr.rstrip(), err=True)
    if result.returncode != 0:
        raise click.ClickException(
            "sddc repo preflight blocked the release - operator-identity leak; see output above."
        )


def _run_prose_gate(clone: Path) -> None:
    """Run the prose-hygiene gate against the orphan clone before publishing.

    Fail-closed comment/prose gate: em/en-dashes, decorative emoji, AI-speak,
    and narration comments. Every gated repo's own pre-push/CI runs the
    vendored copy of the same checker, so a hit here means a locally-bypassed
    push reached the release source; abort before any destructive step.
    """
    sddc_bin = shutil.which("sddc")
    if sddc_bin is None:
        raise click.ClickException("`sddc` executable not on PATH - cannot run the prose gate.")
    result = subprocess.run(
        [sddc_bin, "repo", "audit", "prose", str(clone)],
        capture_output=True,
        text=True,
        check=False,
    )
    click.echo(result.stdout.rstrip())
    if result.stderr.strip():
        click.echo(result.stderr.rstrip(), err=True)
    if result.returncode != 0:
        raise click.ClickException(
            "prose-hygiene gate blocked the release - dashes / emoji / AI-speak / narration comments "
            "in the published tree. Fix on the source repo (`sddc repo audit prose --fix` repairs "
            "dashes and emoji; reword AI-speak and delete narration by hand)."
        )


def _run_security_gate(clone: Path, source_name: str, *, allow_security: bool) -> None:
    """Run the local security gate against the orphan clone before publishing.

    Fail-closed + regression-vs-baseline: refuses the release if the published
    tree introduces a NEW dependency-vuln or SAST finding at/above threshold
    relative to the source repo's accepted baseline, or if a required control
    could not be evaluated. ``--name`` loads the SOURCE repo's baseline and
    ``--no-persist`` keeps the temp clone out of the committed audit cache.
    """
    if allow_security or os.environ.get("SDDC_RELEASE_ALLOW_SECURITY") == "1":
        allow_security = True
    sddc_bin = shutil.which("sddc")
    if sddc_bin is None:
        raise click.ClickException("`sddc` executable not on PATH - cannot run the security gate.")
    result = subprocess.run(
        [sddc_bin, "repo", "audit", "security", str(clone), "--gate", "--name", source_name, "--no-persist"],
        capture_output=True,
        text=True,
        check=False,
    )
    click.echo(result.stdout.rstrip())
    if result.stderr.strip():
        click.echo(result.stderr.rstrip(), err=True)
    if result.returncode != 0:
        if allow_security:
            click.secho("  --allow-security: security gate failed but overridden.", fg="yellow")
            return
        raise click.ClickException(
            "security gate blocked the release - a NEW finding >= threshold, or a control could not be "
            "evaluated. Fix it on the source repo (then `sddc repo audit security <repo> --accept-baseline` "
            "if the finding is intentionally accepted), or override with --allow-security."
        )


# Repos whose customer install path MUST pass the bootstrap smoke gate. For these
# the harness is mandatory: a missing scripts/bootstrap_smoke.py fails the publish
# rather than silently skipping the gate.
_BOOTSTRAP_SMOKE_REQUIRED = frozenset({"meetingscribe"})


def _run_bootstrap_smoke_gate(clone: Path, public_name: str) -> None:
    """Smoke-test the bootstrap install path against the orphan clone.

    For a repo that ships a customer ``bootstrap.sh`` (currently meetingscribe),
    run ``scripts/bootstrap_smoke.py`` from the clone: it drives the real
    bootstrap staging path in a rootless bwrap sandbox across the leftover-state
    matrix that has broken on the customer box, and exits non-zero on any
    regression. Fail-closed, so a broken bootstrap can never be published.

    Keyed on repo identity, not just file presence: a REQUIRED repo missing the
    harness fails the publish (the gate cannot be silently dropped by deleting or
    failing to stage the script). A non-required repo with no harness is a no-op;
    one that ships its own harness gets it run opt-in. Override the whole gate
    with ``SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE=1``.
    """
    if os.environ.get("SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE") == "1":
        click.secho("  SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE=1: bootstrap smoke gate skipped.", fg="yellow")
        return
    harness = clone / "scripts" / "bootstrap_smoke.py"
    required = public_name in _BOOTSTRAP_SMOKE_REQUIRED
    if not harness.exists():
        if required:
            raise click.ClickException(
                f"{public_name} requires scripts/bootstrap_smoke.py but it is missing from the "
                "release tree - refusing to publish (the bootstrap gate must not be silently "
                "dropped). Restore the harness, or override with SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE=1."
            )
        return  # not a required repo and ships no harness: nothing to gate
    if shutil.which("bwrap") is None:
        raise click.ClickException(
            "bootstrap smoke gate needs `bwrap`, which is not on PATH. Install bubblewrap, or "
            "override with SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE=1 (publishes run on the GB10, which has it)."
        )
    click.secho(f"[sddc release] bootstrap smoke gate ({public_name})", fg="cyan")
    result = subprocess.run([sys.executable, str(harness)], cwd=str(clone), check=False)
    if result.returncode != 0:
        raise click.ClickException(
            "bootstrap smoke gate blocked the release - the install staging path failed in the "
            "isolated sandbox (see output above). Fix bootstrap.sh on the source repo, or override "
            "with SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE=1."
        )


def _push(
    clone: Path,
    source_repo: Path,
    target_branch: str,
    *,
    expected_tip: str | None,
    force: bool,
    target_url: str | None = None,
    target_remote_name: str = "origin",
) -> None:
    """Push the clone's current HEAD to a target remote branch.

    Default behaviour (``target_url`` unset) is unchanged: the
    clone's ``origin`` is re-pointed at the *source repo's* origin
    URL and we push there. Existing ``sddc release publish`` callers
    rely on this exact behaviour.

    When ``target_url`` is set (the two-repo ``wipe-and-publish``
    flow), we push to an explicitly-named remote pointed at that URL
    instead of rewiring ``origin``. The named remote is created or
    updated idempotently so a resumed run does not error on "remote
    already exists".

    Uses ``--force-with-lease`` keyed on ``expected_tip`` so a
    concurrent push from someone else rejects us rather than
    silently overwriting their work.
    """
    if target_url is None:
        # Legacy path - byte-identical to the pre-two-repo behaviour.
        # The clone was made from ``source_repo``, so its own "origin"
        # points at the user's working-tree .git. Re-point it at the
        # source repo's configured origin (the real public remote).
        source_origin_url = _git(source_repo, "remote", "get-url", "origin").stdout.strip()
        _git(clone, "remote", "set-url", "origin", source_origin_url)
        remote = "origin"
    else:
        # Two-repo path - explicit named remote, idempotent.
        existing = _git(clone, "remote", "get-url", target_remote_name, check=False)
        if existing.returncode == 0:
            _git(clone, "remote", "set-url", target_remote_name, target_url)
        else:
            _git(clone, "remote", "add", target_remote_name, target_url)
        remote = target_remote_name

    push_args = ["push", remote, f"HEAD:refs/heads/{target_branch}"]
    if force:
        push_args.append("--force")
    elif expected_tip is None:
        # New branch on the remote - no concurrent-write risk yet.
        # `--force-with-lease` alone errors in that case, so we
        # push without the lease on first creation.
        pass
    else:
        push_args.append(f"--force-with-lease=refs/heads/{target_branch}:{expected_tip}")

    _git(clone, *push_args)


# ── CLI ────────────────────────────────────────────────────────


@click.group("release")
def release() -> None:
    """Build and publish a clean orphan commit to a public branch.

    Every subcommand operates on a throwaway clone - your live
    working tree is never modified.
    """


@release.command("publish")
@click.option(
    "--repo",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=True,
    help="Path to the source repo whose current tree becomes the public release.",
)
@click.option(
    "--source",
    default="HEAD",
    show_default=True,
    help="Git ref to snapshot. Branch name, tag, or SHA.",
)
@click.option(
    "--target",
    required=True,
    help="Remote branch to publish to (e.g. main, dev). Force-pushed.",
)
@click.option(
    "--message",
    "message_text",
    default=None,
    help="Commit message. Mutually exclusive with --message-file.",
)
@click.option(
    "--message-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Read commit message from a file. Mutually exclusive with --message.",
)
@click.option(
    "--author-name",
    default=None,
    help="Override commit author name for the release commit.",
)
@click.option(
    "--author-email",
    default=None,
    help="Override commit author email for the release commit.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Build + scan the release clone but do not push. Preserves the "
    "clone path for inspection and prints it on exit.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Use plain --force instead of --force-with-lease. Skip only "
    "when the remote branch is known-stale (e.g. first publish).",
)
@click.option(
    "--keep-clone",
    is_flag=True,
    default=False,
    help="Do not delete the clone after a successful push. Useful "
    "when you want to run additional verification on the exact "
    "tree that was published.",
)
@click.option(
    "--allow-security",
    is_flag=True,
    default=False,
    help="Override a failed security gate (new vuln/SAST finding or "
    "unevaluated control). Also honoured via SDDC_RELEASE_ALLOW_SECURITY=1.",
)
def publish(
    repo: Path,
    source: str,
    target: str,
    message_text: str | None,
    message_file: Path | None,
    author_name: str | None,
    author_email: str | None,
    dry_run: bool,
    force: bool,
    keep_clone: bool,
    allow_security: bool,
) -> None:
    """Build a clean orphan commit from ``--source`` and push it
    to ``origin/<target>`` on the ``--repo``'s remote.

    Exit codes:

    * 0 - published (or built + scanned in --dry-run)
    * 1 - refused (dirty tree, missing .gitignore, failed scan,
      push rejected)
    """
    if message_text is None and message_file is None:
        raise click.ClickException("Provide either --message or --message-file for the release commit.")
    if message_text is not None and message_file is not None:
        raise click.ClickException("--message and --message-file are mutually exclusive.")
    if message_file is not None:
        message = message_file.read_text()
    else:
        assert message_text is not None  # narrow for mypy
        message = message_text
    if not message.strip():
        raise click.ClickException("Release commit message must not be empty.")

    source_repo = repo.resolve()
    click.secho(f"[sddc release] source: {source_repo}", fg="cyan")
    click.secho(f"[sddc release] source ref: {source}", fg="cyan")
    click.secho(f"[sddc release] target: origin/{target}", fg="cyan")

    _ensure_source_clean(source_repo, allow_dirty=dry_run)
    source_sha = _resolve_source_ref(source_repo, source)
    click.echo(f"  source SHA: {source_sha}")

    expected_tip = _remote_tip(source_repo, "origin", target)
    if expected_tip is None:
        click.echo("  remote tip: (branch does not yet exist on origin)")
    else:
        click.echo(f"  remote tip: {expected_tip}")

    clone_root = Path(tempfile.mkdtemp(prefix=f"sddc-release-{uuid.uuid4().hex[:8]}-"))
    click.echo(f"  clone: {clone_root}")

    try:
        _clone_to_worktree(source_repo, clone_root, source_sha)

        # `.gitignore` must be present in the clone *before* we
        # start mutating the index. If it's missing here, the
        # source commit itself omits it - abort rather than
        # reproduce the cafa11c failure.
        if not (clone_root / ".gitignore").exists():
            raise click.ClickException(
                f"Source commit {source_sha[:12]} has no .gitignore - "
                "refusing to build a release from a tree that would "
                "force-add every artifact. Fix the source ref first."
            )

        new_sha = _build_orphan_release(
            clone_root,
            branch=f"sddc-release-{uuid.uuid4().hex[:8]}",
            message=message,
            author_name=author_name,
            author_email=author_email,
        )
        stats = _commit_stat(clone_root, new_sha)
        click.echo(f"  built orphan commit {new_sha[:12]} ({stats['files']} files, {stats['insertions']} insertions)")

        click.secho("[sddc release] precommit scan (last-chance safety)", fg="cyan")
        _run_precommit_scan(clone_root)

        click.secho("[sddc release] prose-hygiene gate (dashes / emoji / AI-speak / narration)", fg="cyan")
        _run_prose_gate(clone_root)

        click.secho("[sddc release] security gate (deps + SAST, regression vs baseline)", fg="cyan")
        _run_security_gate(clone_root, source_repo.name, allow_security=allow_security)

        # Fail-closed: the customer install path must build a venv before we ship.
        # Runs before the dry-run return so `--dry-run` exercises the gate too.
        _run_bootstrap_smoke_gate(clone_root, source_repo.name)

        if dry_run:
            click.secho(
                "[sddc release] --dry-run: not pushing. Inspect the clone:",
                fg="yellow",
            )
            click.echo(f"  {clone_root}")
            click.echo("  (run `git log --stat`, `git ls-files`, or `diff -qr <clone> <source>` to validate)")
            return

        click.secho(f"[sddc release] pushing to origin/{target}", fg="cyan")
        _push(
            clone_root,
            source_repo,
            target,
            expected_tip=expected_tip,
            force=force,
        )
        click.secho(f"✓ published {new_sha[:12]} to origin/{target}", fg="green", bold=True)
    finally:
        if (not keep_clone) and (not dry_run) and clone_root.exists():
            shutil.rmtree(clone_root, ignore_errors=True)
        elif keep_clone or dry_run:
            click.echo(f"  clone retained at {clone_root}")
