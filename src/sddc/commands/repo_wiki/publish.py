"""Build the fleet wiki from committed trees and publish it atomically.

The k3s worker (and ``sddc repo wiki regen``) call :func:`publish`. For each
dirty repo we build the wiki from its **committed HEAD**, not the live working
tree: a throwaway ``git worktree --detach`` at the HEAD sha is the build source,
so a post-commit edit can never leak half-saved WIP into the served site. The
rendered per-repo wiki is copied into a persistent staging tree (unchanged repos
keep their last render), the combined site is re-aggregated + Astro-built, and the
``current`` symlink is swapped over with a single ``rename(2)`` so nginx, which
mounts the parent dir, never observes a missing docroot.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from sddc.commands.repo_audit.security.naming import canonical_repo_name

from . import build as build_mod
from . import combined as combined_mod
from . import paths

_CONTENT_REL = ("wiki-site", "src", "content", "docs")


class PublishError(Exception):
    """Fatal publish condition (npm/astro failure, no buildable repos)."""


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise PublishError(f"git {' '.join(args)} failed (exit {res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def _git_quiet(cwd: Path, *args: str) -> None:
    """Best-effort git: swallow failures (used for prune/remove housekeeping)."""
    subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)


def _add_worktree(repo_path: Path, work: Path, sha: str, *, attempts: int = 8) -> None:
    """`git worktree add` with backoff retry.

    The post-commit hook fires this worker while the triggering ``git commit`` may
    still hold a repo lock in the same checkout, so the first add can lose the race
    (exit 128, ``index.lock``/``config.lock`` contention). Prune stale metadata and
    retry with a short backoff before giving up."""
    last = ""
    for i in range(attempts):
        _git_quiet(repo_path, "worktree", "prune")
        res = subprocess.run(
            ["git", "-C", str(repo_path), "worktree", "add", "--detach", "--quiet", str(work), sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        last = res.stderr.strip()
        time.sleep(0.5 * (i + 1))
    raise PublishError(f"git worktree add failed after {attempts} attempts: {last}")


def head_sha(repo_path: Path) -> str:
    """12-char committed HEAD sha for ``repo_path``."""
    return _git(repo_path, "rev-parse", "--short=12", "HEAD")


def _repo_path(base: Path, name: str) -> Path | None:
    """Resolve a canonical repo name to its checkout dir under ``base``."""
    direct = base / name
    if (direct / ".git").exists():
        return direct
    for d in sorted(p for p in base.iterdir() if p.is_dir()):
        if (d / ".git").exists() and canonical_repo_name(d.name) == name:
            return d
    return None


def discoverable_repos(base: Path) -> list[str]:
    """Canonical names of every git checkout under ``base`` (the full fleet)."""
    if not base.is_dir():
        return []
    return sorted(canonical_repo_name(d.name) for d in base.iterdir() if d.is_dir() and (d / ".git").exists())


def _build_one(name: str, repo_path: Path, staging: Path, *, use_llm: bool) -> str:
    """Build ``name`` from its committed HEAD in a throwaway worktree.

    Copies the rendered wiki into ``staging/<name>/`` so the combined aggregate
    reads a clean, committed-tree render. Returns the built sha.
    """
    sha = head_sha(repo_path)
    tmp = Path(tempfile.mkdtemp(prefix=f"wiki-{name}-", dir=str(staging.parent)))
    work = tmp / "tree"
    try:
        # Prune stale metadata + retry: this worker runs from a post-commit hook
        # and can race the triggering commit's repo lock on the first attempt.
        _add_worktree(repo_path, work, sha)
        try:
            src = work.joinpath(*_CONTENT_REL)
            # Single source of truth: if the repo ships a committed wiki at HEAD,
            # use it verbatim (the same content the publish renders to GitHub
            # Pages) instead of regenerating, so the fleet view matches the
            # published wikis. Only regenerate for repos with no committed wiki.
            if not (src / "index.md").exists():
                build_mod.build_repo(work, name, incremental_build=True, use_llm=use_llm, write=True)
            dest = staging.joinpath(name, *_CONTENT_REL)
            if dest.exists():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dest)
        finally:
            # Best-effort: never let teardown mask a build error, and never leave
            # the admin entry dangling (the prune above on the next run is the net).
            _git_quiet(repo_path, "worktree", "remove", "--force", str(work))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return sha


def _combined_sha(shas: dict[str, str]) -> str:
    """Short hash over the (repo, sha) fleet state - names the published dir."""
    h = hashlib.sha256()
    for name in sorted(shas):
        h.update(f"{name}:{shas[name]}".encode())
    return h.hexdigest()[:12]


_DEPS_STAMP_NAME = ".sddc-deps-stamp"


def deps_digest(site: Path) -> str:
    """sha256 hex digest of the manifest that pins ``site``'s npm dependencies.

    Hashes the lockfile when present (it reflects npm's actual resolution);
    falls back to ``package.json`` for a scaffold that has never been installed."""
    manifest = site / "package-lock.json"
    if not manifest.exists():
        manifest = site / "package.json"
    return hashlib.sha256(manifest.read_bytes()).hexdigest()


def _deps_stamp_path(site: Path) -> Path:
    return site / "node_modules" / _DEPS_STAMP_NAME


def deps_need_install(site: Path) -> bool:
    """True when ``npm install`` must run before building ``site``.

    The Astro scaffold (``package.json`` / ``package-lock.json``) is rewritten into
    the persistent build dir on every publish, so a bare "node_modules exists"
    check never notices a scaffold dependency bump (e.g. the Astro 6 -> 7
    migration that swapped ``@tailwindcss/postcss`` for ``@tailwindcss/vite``) and
    ``astro build`` fails against a stale install. Install whenever
    ``node_modules`` is missing, the stamp is missing, or the stamp no longer
    matches the current manifest."""
    node_modules = site / "node_modules"
    stamp = _deps_stamp_path(site)
    if not node_modules.exists() or not stamp.exists():
        return True
    return stamp.read_text().strip() != deps_digest(site)


def ensure_deps_installed(site: Path, npm: str, install_args: list[str] | None = None) -> bool:
    """Run ``npm install`` when :func:`deps_need_install`, then stamp the digest.

    Hashes again after install (npm can rewrite ``package-lock.json`` while
    resolving) so the stamp reflects what actually landed in ``node_modules``,
    not what was on disk before the install ran. Returns whether install ran."""
    if not deps_need_install(site):
        return False
    subprocess.run([npm, "install", *(install_args or [])], cwd=site, check=True)
    stamp = _deps_stamp_path(site)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(deps_digest(site))
    return True


def _astro_build(build_root: Path) -> Path:
    """Reconcile ``node_modules`` against the scaffold manifest, then ``npm run build``.

    Returns the dist dir."""
    site = build_root / "wiki-site"
    npm = shutil.which("npm")
    if not npm:
        raise PublishError("npm not found on PATH (needed to build the Astro site)")
    ensure_deps_installed(site, npm, ["--no-audit", "--no-fund"])
    subprocess.run([npm, "run", "build"], cwd=site, check=True)
    dist = site / "dist"
    if not (dist / "index.html").exists():
        raise PublishError("astro build produced no dist/index.html")
    return dist


def _atomic_swap(serve: Path, site_name: str) -> None:
    """Point ``serve/current`` at ``site_name`` via a single ``rename(2)``.

    Uses a relative symlink + ``os.replace`` (not ``ln -sfn``, which unlinks then
    recreates and leaves a window with no docroot). Relative so it resolves the
    same through the container's parent-dir mount."""
    tmp = serve / "current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(site_name)
    os.replace(tmp, serve / "current")


def _prune_old(serve: Path, keep: str) -> None:
    """Remove ``site-*`` dirs other than the just-published one."""
    for d in serve.glob("site-*"):
        if d.name != keep and d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


def publish(dirty: list[str], *, use_llm: bool = True) -> dict:
    """Rebuild the dirty repos from committed HEAD, aggregate, and publish.

    ``dirty`` is the set of canonical repo names whose wiki must be rebuilt; the
    aggregate always covers the whole fleet (unchanged repos reuse their staged
    render). Returns a summary dict.
    """
    base = paths.repos_base()
    serve = paths.serve_dir()
    staging = serve / "staging"
    build_root = paths.combined_build_root()
    staging.mkdir(parents=True, exist_ok=True)
    build_root.mkdir(parents=True, exist_ok=True)

    fleet = discoverable_repos(base)
    if not fleet:
        raise PublishError(f"no git checkouts found under {base}")
    # Build only the dirty repos (an empty/unknown dirty set rebuilds the fleet).
    # The combined aggregate covers whatever is staged, so a single-repo regen
    # stays cheap; `deploy`/`regen --all` mark every repo dirty for a full build.
    to_build = [r for r in fleet if r in dirty] or fleet

    built: dict[str, str] = {}
    for name in to_build:
        rp = _repo_path(base, name)
        if rp is None:
            continue
        built[name] = _build_one(name, rp, staging, use_llm=use_llm)

    # Record current shas for every staged repo so the combined dir name reflects
    # the whole fleet state, not just the repos rebuilt this run.
    shas: dict[str, str] = {}
    for name in fleet:
        if (staging / name).joinpath(*_CONTENT_REL, "index.md").exists():
            rp = _repo_path(base, name)
            shas[name] = built.get(name) or (head_sha(rp) if rp else "unknown")

    info = combined_mod.build_combined(build_root, staging)
    _astro_build(build_root)
    sha = _combined_sha(shas)
    site_name = f"site-{sha}"
    site_dir = serve / site_name
    if site_dir.exists():
        shutil.rmtree(site_dir)
    shutil.copytree(build_root / "wiki-site" / "dist", site_dir)
    _atomic_swap(serve, site_name)
    _prune_old(serve, site_name)
    return {
        "built": sorted(built),
        "repos": info["repos"],
        "pages": info["pages"],
        "sha": sha,
        "current": str(serve / "current"),
    }
