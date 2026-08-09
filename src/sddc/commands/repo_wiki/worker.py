"""Singleton fleet-wiki worker: a persisted dirty-set drained under one flock.

Triggers (post-commit hook, ``gb10 upgrade``, manual ``regen``) never build
inline. Each marks its repo dirty (a file under ``~/.sddc/repo-wiki/dirty/``) and
nudges this worker. One worker at a time holds an exclusive ``flock`` on
``worker.lock`` and owns the WHOLE cycle: claim the dirty set, rebuild + publish
(:func:`publish.publish`), then re-check the dirty set and repeat if a commit
landed during the build/publish window. It releases the lock only once the dirty
set is empty immediately after a publish, so a nudge that found the worker busy is
still safe: its marker persists and the active worker drains it before exiting.

One debounced, self-terminating run per nudge (no long-lived watcher), matching
the no-runaway-watcher rule and the autoswe journey-synth host precedent.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

from sddc.commands.repo_audit import llm

from . import publish as publish_mod

_MAX_ROUNDS = 8  # backstop against a pathological publish-window churn loop


def _clean_git_env() -> dict[str, str]:
    """Environment with all ``GIT_*`` vars stripped.

    A post-commit hook runs with ``GIT_DIR`` / ``GIT_INDEX_FILE`` / ``GIT_WORK_TREE``
    exported for the triggering repo. The worker we spawn must NOT inherit them, or
    every ``git`` call it makes against another checkout is poisoned by that context
    (``fatal: .git/index: ... Not a directory``). Stripping them lets each ``git -C
    <repo>`` rediscover its own context cleanly."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def state_dir() -> Path:
    d = Path.home() / ".sddc" / "repo-wiki"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _dirty_dir() -> Path:
    d = state_dir() / "dirty"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _lock_path() -> Path:
    return state_dir() / "worker.lock"


def mark_dirty(repos: list[str]) -> None:
    """Record that each repo's wiki needs a rebuild (idempotent marker files)."""
    dd = _dirty_dir()
    for r in repos:
        (dd / r).write_text("", encoding="utf-8")


def list_dirty() -> list[str]:
    return sorted(p.name for p in _dirty_dir().iterdir() if p.is_file())


def _clear(repos: list[str]) -> None:
    dd = _dirty_dir()
    for r in repos:
        (dd / r).unlink(missing_ok=True)


def nudge_detached(*, use_llm: bool = True) -> None:
    """Spawn a detached worker drain so a commit/trigger returns immediately.

    Re-invokes the CLI with ``--worker-only`` (drain without re-marking, so no
    recursion). If the worker is already running the spawned process simply finds
    the lock held and exits; the marker we just wrote is drained by the holder.
    """
    sddc = shutil.which("sddc")
    cmd = (
        [sddc, "repo", "wiki", "regen", "--worker-only"]
        if sddc
        else [sys.executable, "-m", "sddc", "repo", "wiki", "regen", "--worker-only"]
    )
    if not use_llm:
        cmd.append("--no-ai")
    log = (state_dir() / "worker.log").open("a", encoding="utf-8")
    subprocess.Popen(  # noqa: S603 - fixed argv, detached background drain
        cmd,
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=_clean_git_env(),  # never inherit the post-commit hook's GIT_* context
    )


def _resolve_hooks_dir(repo: Path) -> Path:
    """The directory git fires hooks from (honoring ``core.hooksPath``)."""
    res = subprocess.run(
        ["git", "-C", str(repo), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=False,
    )
    hp = res.stdout.strip()
    if hp:
        p = Path(hp).expanduser()
        return p if p.is_absolute() else repo / p
    return repo / ".git" / "hooks"


def install_post_commit_hooks(base: Path) -> tuple[list[str], list[str]]:
    """Install the wiki post-commit hook into every git checkout under ``base``.

    Returns ``(installed, skipped)``. Skips (does not clobber) a repo that already
    has a foreign ``post-commit`` hook; refreshes our own idempotently."""
    src = Path(__file__).parent / "hooks" / "post-commit"
    installed: list[str] = []
    skipped: list[str] = []
    for d in sorted(p for p in base.iterdir() if (p / ".git").exists()):
        hooks_dir = _resolve_hooks_dir(d)
        dest = hooks_dir / "post-commit"
        if dest.exists() and "sddc-repo-wiki-hook" not in dest.read_text(encoding="utf-8", errors="ignore"):
            skipped.append(d.name)
            continue
        hooks_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        dest.chmod(0o755)
        _ensure_gitignored(d, dest)
        installed.append(d.name)
    return installed, skipped


def _ensure_gitignored(repo: Path, dest: Path) -> None:
    """Keep a hooks-dir-installed file out of the worktree status.

    When ``core.hooksPath`` points at a TRACKED dir (e.g. ``.githooks``), this
    local fleet-regen hook would otherwise show as an untracked file and trip
    clean-tree gates (the release publisher refuses a dirty tree). Add it to
    ``.gitignore`` (idempotent). A dest under ``.git`` is already ignored."""
    try:
        rel = dest.relative_to(repo).as_posix()
    except ValueError:
        return
    if rel.startswith(".git/"):
        return
    line = f"/{rel}"
    gi = repo / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    if line in existing.splitlines():
        return
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    gi.write_text(
        existing + f"{sep}\n# Local fleet-wiki auto-regen hook (installed by `sddc repo wiki deploy`).\n{line}\n",
        encoding="utf-8",
    )


def drain(*, use_llm: bool = True) -> dict:
    """Drain the dirty set under the singleton lock. Returns a status dict.

    Returns ``{"status": "busy"}`` immediately if another worker holds the lock
    (safe: that worker re-checks the dirty set before releasing).

    Good-neighbor backoff: the wiki LLM tier is priority-10 (deferable), so when
    another workload owns the GPU a synth call blocks up to ``DEFER_MAX_WAIT_S``
    (600s) before yielding. Rather than hold the lock through that for every page,
    if the backend has no slack at the start of a round we DEFER the whole run:
    leave the dirty markers in place, release the lock, and let the next trigger
    retry. ``use_llm=False`` skips the check (deterministic/cached rebuild)."""
    lock_fp = _lock_path().open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_fp.close()
        return {"status": "busy"}
    try:
        rounds = 0
        last: dict = {}
        published = False
        deferred = False
        while rounds < _MAX_ROUNDS:
            claimed = list_dirty()
            if not claimed:
                break
            if use_llm and not llm.has_slack():
                deferred = True  # another workload owns the GPU; retry on next trigger
                break
            rounds += 1
            last = publish_mod.publish(claimed, use_llm=use_llm)
            _clear(claimed)  # only after a successful publish; new markers persist
            published = True
        status = "ok" if published else ("deferred" if deferred else "clean")
        return {"status": status, "rounds": rounds, **last}
    finally:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        lock_fp.close()
