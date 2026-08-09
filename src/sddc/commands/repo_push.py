"""Serialized, policy-checked git push (``sddc repo push``).

Bare ``git push`` from parallel agent sessions races: each runs the expensive
pre-push suite concurrently and the loser burns minutes of checks only to hit
the remote ref lock (seen live 2026-07-02, two sessions pushing the same
meetingscribe clone). This verb is the single sanctioned push path:

* an exclusive flock on the clone's git dir serializes pushes, so a second
  session waits for the in-flight push instead of racing it;
* policy runs BEFORE any network round-trip: only the ``dev`` branch is
  hand-pushed (main lands via PR / the release tooling), except for the
  single-branch data repos in ``_MAIN_PUSH_OK`` where main IS the hand-pushed
  branch; and the origin must be a ``*-private`` repo or an explicitly
  sanctioned non-mirror, because a clone's origin can silently point at a
  public mirror after release tooling ran (`git remote set-url` mid-release
  has bitten before).

The bash-guard denies bare ``git push`` and points here.
"""

from __future__ import annotations

import fcntl
import re
import subprocess
import sys
import time
from pathlib import Path

import click

from sddc.output import SddcError

# Repos without the -private suffix that are pushed directly by design (not
# wipe-republished mirrors): the private state repo, the Pages landing repo,
# the data-only comic repo, and the private Go repo. Everything else outside
# the -private convention is a mirror and must never be pushed.
_SANCTIONED_PUBLIC = {
    "sddcinfo/sddcinfo",
    "sddcinfo/sddcinfo.github.io",
    "sddcinfo/munted-man",
    "sddcinfo/sddc",
}

# Single-branch data repos without a dev branch, PR flow, or release
# tooling: their main is the hand-pushed branch, so the dev-only rule would
# make their sanction above unreachable.
_MAIN_PUSH_OK = {
    "sddcinfo/munted-man",
}

_LOCK_POLL_S = 5
_LOCK_NOTE_EVERY_S = 30


def _git_out(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise SddcError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


def _owner_repo(url: str) -> str:
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise SddcError(f"cannot parse owner/repo from origin url: {url}")
    return f"{m.group(1)}/{m.group(2)}"


def check_policy(branch: str, origin_url: str) -> str:
    """Return the owner/repo slug when the push is allowed; raise otherwise."""
    slug = _owner_repo(origin_url)
    allowed = "main" if slug in _MAIN_PUSH_OK else "dev"
    if branch != allowed:
        reason = (
            "(single-branch data repo, main is its only branch)."
            if allowed == "main"
            else "(main lands via PR or the release tooling)."
        )
        raise SddcError(f"refusing to push branch '{branch}': only {allowed} is hand-pushed {reason}")
    if slug.endswith("-private") or slug in _SANCTIONED_PUBLIC:
        return slug
    raise SddcError(
        f"refusing to push to '{slug}': not a -private repo or a sanctioned "
        "direct-push repo. Public mirrors are wipe-republished by "
        "`sddc release publish-all`, never pushed."
    )


def acquire_push_lock(git_dir: Path, timeout_s: int):
    """Blockingly acquire the per-clone push lock; return the open handle.

    The flock lives in the git common dir so every worktree of the clone
    shares one lock. Polling (not a blocking flock) keeps the wait
    interruptible and lets us tell the operator another push is in flight.
    """
    lock_path = git_dir / "sddc-push.lock"
    handle = lock_path.open("w")
    start = time.monotonic()
    last_note = 0.0
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            waited = time.monotonic() - start
            if waited >= timeout_s:
                handle.close()
                raise SddcError(
                    f"another push has held the lock for {int(waited)}s (> --timeout {timeout_s}s); giving up."
                ) from None
            if waited - last_note >= _LOCK_NOTE_EVERY_S or last_note == 0.0:
                click.echo(f"  another push is in flight; waiting ({int(waited)}s)...")
                last_note = waited
            time.sleep(_LOCK_POLL_S)


@click.command("push")
@click.argument("path", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--timeout",
    "timeout_s",
    default=1800,
    show_default=True,
    help="Seconds to wait for an in-flight push before giving up.",
)
def push_cmd(path: Path | None, timeout_s: int) -> None:
    """Push the policy-allowed branch to origin, serialized against parallel
    sessions.

    Takes the per-clone push lock, verifies the branch/origin policy (dev for
    code repos, main for the single-branch data repos), then runs ``git push``
    with the pre-push suite streaming.
    """
    cwd = (path or Path.cwd()).resolve()
    root = Path(_git_out(cwd, "rev-parse", "--show-toplevel"))
    git_dir = Path(_git_out(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    branch = _git_out(root, "branch", "--show-current")
    origin = _git_out(root, "remote", "get-url", "origin")
    slug = check_policy(branch, origin)

    lock = acquire_push_lock(git_dir, timeout_s)
    try:
        click.echo(f"pushing {root.name} {branch} -> {slug} (push lock held)")
        res = subprocess.run(["git", "push", "origin", branch], cwd=str(root), check=False)
    finally:
        lock.close()
    sys.exit(res.returncode)
