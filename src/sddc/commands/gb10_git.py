"""Shared git helpers for the GB10 appliance update path (onboard + upgrade).

The appliance tracks the **public** release repos (anonymous, no credentials,
customer-safe). Public releases are single *orphan* commits recreated on every
release, so fast-forward is structurally impossible - the box syncs by fetching
and hard-resetting to the latest release tag.

This module is the single source of truth for the public repo URLs and the
fetch/reset/tag plumbing, shared by ``gb10_onboard`` (offline seed → public
remote) and ``gb10_upgrade`` (online release sync). It must not import from
either of those (one-directional).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from sddc.output import SddcError

# Release tags are ``vMAJOR.MINOR.PATCH`` (missing components default to 0). The
# sort key is numeric so ``v1.10.0`` orders above ``v1.9.0`` (a lexical sort
# would not). A non-matching tag sorts lowest so a stray tag never wins.
_SEMVER_RE = re.compile(r"^v(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _semver_key(tag: str) -> tuple[int, int, int]:
    m = _SEMVER_RE.match(tag)
    if not m:
        return (0, 0, 0)
    return tuple(int(g) if g else 0 for g in m.groups())  # type: ignore[return-value]


# Canonical public release repos. Keys are the hyphen-free repo names - they
# match the appliance clone dirs (``~/meetingscribe``, ``~/autosre``) and the
# bundle / wheels staging keys. The GitHub slugs dropped the hyphen in the
# rename migration (meeting-scribe → meetingscribe, auto-sre → autosre). The k8s
# namespace, the ``meeting-scribe`` console command, and the in-repo
# ``helm/meeting-scribe`` chart dir keep the hyphen as runtime identifiers.
PUBLIC_REPO_URLS: dict[str, str] = {
    "meetingscribe": "https://github.com/sddcinfo/meetingscribe.git",
    "autosre": "https://github.com/sddcinfo/autosre.git",
}


def public_repo_url(name: str) -> str:
    try:
        return PUBLIC_REPO_URLS[name]
    except KeyError as exc:
        raise SddcError(f"no public repo URL known for {name!r}") from exc


def _git(repo: Path, *args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def set_origin_to_public(repo: Path, name: str) -> str:
    """Point the clone's ``origin`` at the public GitHub repo and return the URL.

    A bundle-seeded clone has ``origin`` = the (now-deleted) ``/tmp/*.bundle``
    path. Re-pointing it at the public repo is what makes future ``upgrade``
    fetches work over the network.
    """
    url = public_repo_url(name)
    _git(repo, "remote", "set-url", "origin", url)
    return url


def fetch_public_tags(repo: Path, *, remote: str = "origin", timeout: int = 120) -> None:
    """Fetch the public release tags, pruning local tags deleted upstream.

    ``--prune-tags`` keeps the local tag set identical to the remote's, so a
    later ``latest_tag`` never picks a stale or private-origin tag.

    ``--force`` is REQUIRED: the public mirror is wipe-and-republished
    (`sddc release publish-all`), which re-points a fixed tag like ``v1.0`` at a
    new commit. Without ``--force`` git refuses to move an already-present tag
    ("would clobber existing tag") and the fetch fails non-zero, so every
    already-onboarded box is stuck at its first-synced release and can never
    `gb10 upgrade` again. Forcing the tag update is what makes the upgrade path
    survive a re-publish.
    """
    r = _git(repo, "fetch", remote, "--tags", "--force", "--prune", "--prune-tags", check=False, timeout=timeout)
    if r.returncode != 0:
        raise SddcError(f"git fetch {remote} failed in {repo}: {r.stderr.strip()[:200]}")


def latest_tag(repo: Path) -> str | None:
    """Highest version tag among the clone's LOCAL tags (semver-ordered).

    Callers that need the authoritative remote set must ``fetch_public_tags``
    first - after a public-only seed or fetch the local tags == the public
    release tags.
    """
    r = _git(repo, "tag", "--sort=-v:refname", check=False)
    if r.returncode != 0:
        return None
    tags = [t for t in r.stdout.splitlines() if t.strip()]
    return tags[0] if tags else None


def reset_to_tag(repo: Path, tag: str) -> None:
    """Hard-reset the working tree to ``tag`` (survives orphan/unrelated history).

    ``reset --hard`` moves the current branch to any commit regardless of
    ancestry and rewrites tracked files; gitignored paths (e.g. ``.venv``) are
    left untouched.
    """
    r = _git(repo, "reset", "--hard", tag, check=False)
    if r.returncode != 0:
        raise SddcError(f"git reset --hard {tag} failed in {repo}: {r.stderr.strip()[:200]}")


def checkout_latest_tag(repo: Path, *, fetch: bool = False, remote: str = "origin") -> str:
    """Sync the clone to its latest release tag; return the tag.

    ``fetch=True`` (upgrade, online) refreshes tags from the remote first;
    ``fetch=False`` (onboard, offline) uses the tags already present from the
    public-only seed bundle.
    """
    if fetch:
        fetch_public_tags(repo, remote=remote)
    tag = latest_tag(repo)
    if not tag:
        raise SddcError(f"no release tag found in {repo} (remote={remote}); cannot sync.")
    reset_to_tag(repo, tag)
    return tag


def is_dirty(repo: Path) -> bool:
    """True if the working tree has uncommitted changes to tracked files."""
    r = _git(repo, "status", "--porcelain", "--untracked-files=no", check=False)
    return bool(r.stdout.strip())


def private_refs(repo: Path) -> list[str]:
    """Refs that should NOT exist on a public-tracking appliance clone.

    A clean public-only clone has exactly ``refs/heads/main``,
    ``refs/remotes/origin/main`` (+ ``origin/HEAD``) and ``refs/tags/v*``.
    Anything else - e.g. a ``dev`` branch or a non-release tag shipped by the
    old ``--all`` private bundle - is flagged so the box can be re-cloned.
    """
    allowed_heads = {"main"}
    allowed_remotes = {"origin/main", "origin/HEAD"}
    offenders: list[str] = []
    r = _git(repo, "for-each-ref", "--format=%(refname)", check=False)
    if r.returncode != 0:
        return offenders
    for ref in r.stdout.splitlines():
        ref = ref.strip()
        if not ref:
            continue
        if ref.startswith("refs/heads/"):
            if ref[len("refs/heads/") :] not in allowed_heads:
                offenders.append(ref)
        elif ref.startswith("refs/remotes/"):
            if ref[len("refs/remotes/") :] not in allowed_remotes:
                offenders.append(ref)
        elif ref.startswith("refs/tags/"):
            if not ref[len("refs/tags/") :].startswith("v"):
                offenders.append(ref)
    return offenders


def origin_url(repo: Path) -> str | None:
    r = _git(repo, "remote", "get-url", "origin", check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def remote_has_tags(repo: Path, *, remote: str = "origin", timeout: int = 60) -> tuple[bool, int, str]:
    """Read-only reachability probe for ``--check``: (reachable, tag_count, error).

    ``git ls-remote`` neither fetches nor mutates; it just confirms the remote
    is reachable and how many release tags it advertises.
    """
    r = _git(repo, "ls-remote", "--tags", "--refs", remote, check=False, timeout=timeout)
    if r.returncode != 0:
        return False, 0, r.stderr.strip()[:200]
    count = sum(1 for line in r.stdout.splitlines() if "refs/tags/" in line)
    return True, count, ""


def latest_remote_tag(url: str, *, timeout: int = 8) -> str | None:
    """Highest release tag a public repo URL advertises, read-only (no fetch).

    Queries the canonical PUBLIC URL directly (not a local ``origin`` remote
    name), so a clone with a stale or wrong origin never poisons the answer. The
    timeout is short by default: the admin :4443 ``update-status`` route wraps
    this with its own budget, so a slow uplink degrades to ``None`` (the caller
    maps that to an ``unknown`` state) instead of hanging the card.
    """
    try:
        r = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", url],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.SubprocessError, OSError:
        return None
    if r.returncode != 0:
        return None
    tags = []
    for line in r.stdout.splitlines():
        if "refs/tags/" in line:
            tag = line.rsplit("refs/tags/", 1)[-1].strip()
            if tag.startswith("v"):
                tags.append(tag)
    return max(tags, key=_semver_key) if tags else None


def current_tag(repo: Path) -> str | None:
    """The clone's current release tag (``git describe``), or None.

    After ``upgrade`` resets to a release tag, HEAD sits exactly on it, so this
    is the on-disk *checkout* version. It is NOT a proof of the running release
    (the upgrade refreshes venvs / redeploys AFTER the git reset); callers pair
    it with the validated-upgrade stamp for the actual running version.
    """
    r = _git(repo, "describe", "--tags", "--always", check=False)
    out = r.stdout.strip()
    return out or None if r.returncode == 0 else None


def on_release_tag(repo: Path) -> bool:
    """True if HEAD is exactly on a ``v*`` release tag (a cleanliness invariant)."""
    r = _git(repo, "describe", "--tags", "--exact-match", check=False)
    return r.returncode == 0 and r.stdout.strip().startswith("v")
