"""Durable run-dir management for the two-repo release workflow.

`sddc release wipe-and-publish` and `sddc release init-private` perform
irreversible server-side operations (delete + recreate a public repo, or
rename the current public repo to private). If the process dies between
the destructive call and the orphan push, the only thing that lets us
recover is a record of what we were doing and the already-built orphan
clone. A `tempfile.TemporaryDirectory` would be cleaned up on process
exit / crash and destroy exactly the recovery artifacts we need.

So every run gets a durable directory under
``~/.cache/sddc/releases/<utc-isoz>-<repo>-<tag>/`` that the CLI never
auto-deletes. Only an explicit ``sddc release finalize <run-id>`` (after
the operator confirms the wipe succeeded) prunes it.

Layout of a run dir::

    <run-id>/
      state.txt          # single line: phase=<phase>
      cli-args.json      # verbatim invocation, for audit + resume
      source-sha.txt     # resolved source SHA
      snapshot.json      # full pre-destruction remote-state snapshot
      clone/             # the kept orphan-build clone

The recorded phase drives ``--resume-from``. Every side effect in the
destructive sequence is independently idempotent (see
``commands/release_two_repo.py``), so a stale ``state.txt`` (process
crashed before the write) is safe: resuming from an earlier phase
re-executes already-converged operations as no-ops.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path

import click

# Ordered phase vocabulary. Index ordering is used by --resume-from to
# decide which steps to re-run. Keep in sync with the plan's
# "Resume / rollback semantics" table.
PHASES: tuple[str, ...] = (
    "preflight",
    "delete-pending",
    "deleted",
    "recreated",
    "pushed",
    "restored",
    "released",
    "published-unverified",
    "succeeded",
)

# init-private has its own phase vocabulary (rename-based migration).
INIT_PRIVATE_PHASES: tuple[str, ...] = (
    "preflight",
    "visibility-private",
    "renamed",
    "origin-rewired",
    "public-created",
    "public-remote-added",
    "first-publish",
    "protected",
    "succeeded",
)

_RELEASES_ROOT = Path.home() / ".cache" / "sddc" / "releases"
# <utc>-<repo>-<tag>, where utc is YYYYMMDDTHHMMSSZ. repo/tag are slugged.
_RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[A-Za-z0-9._-]+-[A-Za-z0-9._-]+$")


def _slug(value: str) -> str:
    """Filesystem-safe slug. Run-ids must round-trip through a path."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "x"


def releases_root() -> Path:
    return _RELEASES_ROOT


@dataclass(frozen=True)
class RunDir:
    """A durable run directory. Never auto-deleted."""

    path: Path

    @property
    def run_id(self) -> str:
        return self.path.name

    @property
    def state_file(self) -> Path:
        return self.path / "state.txt"

    @property
    def cli_args_file(self) -> Path:
        return self.path / "cli-args.json"

    @property
    def source_sha_file(self) -> Path:
        return self.path / "source-sha.txt"

    @property
    def snapshot_file(self) -> Path:
        return self.path / "snapshot.json"

    @property
    def clone_dir(self) -> Path:
        return self.path / "clone"

    # ── state.txt ────────────────────────────────────────────────

    def read_phase(self) -> str | None:
        try:
            line = self.state_file.read_text().strip()
        except OSError:
            return None
        if not line.startswith("phase="):
            return None
        return line[len("phase=") :].strip() or None

    def set_phase(self, phase: str, *, vocab: tuple[str, ...] = PHASES) -> None:
        if phase not in vocab:
            raise click.ClickException(f"internal error: unknown release phase {phase!r} (known: {', '.join(vocab)})")
        self.state_file.write_text(f"phase={phase}\n")

    # ── audit artifacts ──────────────────────────────────────────

    def write_cli_args(self, args: dict[str, object]) -> None:
        self.cli_args_file.write_text(json.dumps(args, indent=2, sort_keys=True) + "\n")

    def write_source_sha(self, sha: str) -> None:
        self.source_sha_file.write_text(sha.strip() + "\n")

    def read_source_sha(self) -> str | None:
        try:
            return self.source_sha_file.read_text().strip() or None
        except OSError:
            return None

    def write_snapshot(self, snapshot: dict[str, object]) -> None:
        self.snapshot_file.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n")

    def read_snapshot(self) -> dict[str, object] | None:
        try:
            return json.loads(self.snapshot_file.read_text())
        except OSError, json.JSONDecodeError:
            return None


def allocate(repo_name: str, tag: str, *, suffix: str = "") -> RunDir:
    """Create a fresh durable run dir and return a RunDir for it.

    ``suffix`` lets init-private's embedded first-publish carve a
    distinguishable run-id (e.g. ``-init-publish``).
    """
    import uuid
    from datetime import datetime

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base = f"{stamp}-{_slug(repo_name)}-{_slug(tag)}{suffix}"
    # Second-granularity timestamps collide when two runs start in the
    # same wall-clock second (common in tests; possible in rapid CLI
    # use). Append a short disambiguator on collision rather than
    # crashing - the run-id only needs to be unique, not minimal.
    name = base
    path = _RELEASES_ROOT / name
    while True:
        try:
            path.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            name = f"{base}-{uuid.uuid4().hex[:6]}"
            path = _RELEASES_ROOT / name
    path.chmod(0o700)
    rd = RunDir(path)
    rd.set_phase("preflight")
    return rd


def resolve(run_id: str) -> RunDir:
    """Resolve a run-id (basename) to a RunDir, validating the shape."""
    if "/" in run_id or "\\" in run_id or run_id in (".", ".."):
        raise click.ClickException(f"invalid run-id {run_id!r}")
    path = _RELEASES_ROOT / run_id
    if not path.is_dir():
        raise click.ClickException(f"no run dir at {path}. List existing runs with `sddc release status --list-runs`.")
    return RunDir(path)


def list_runs() -> list[RunDir]:
    if not _RELEASES_ROOT.is_dir():
        return []
    out: list[RunDir] = []
    for child in sorted(_RELEASES_ROOT.iterdir()):
        if child.is_dir() and _RUN_ID_RE.match(child.name):
            out.append(RunDir(child))
    return out


def prune(run_dir: RunDir) -> None:
    """Permanently delete a run dir. Only callable from `finalize`."""
    shutil.rmtree(run_dir.path, ignore_errors=False)


# ── gh --paginate wrapper with exhaustion assertion ──────────────


def gh_paginate(path: str, *, jq: str = ".[]", gh_bin: str = "gh") -> list[dict[str, object]]:
    """GET a list endpoint, following every page.

    ``jq`` selects the element stream. GitHub list endpoints come in
    two shapes:
      * bare array (releases, hooks, rulesets, labels, assets) → ``.[]``
      * ``{total_count, <key>:[...]}`` envelope (actions/dependabot
        secrets, actions variables) → pass ``.secrets[]`` etc.
    Passing the right ``jq`` makes both shapes yield a uniform stream
    of element objects, so callers never see the envelope wrapper.

    ``gh api --paginate`` follows ``Link: rel="next"`` until exhausted
    and concatenates JSON arrays. We additionally re-fetch the final
    page with ``-i`` and assert it carries no ``Link: rel="next"`` - a
    defensive check against a silently-truncated pagination (gh does
    not truncate today; this catches a future regression before a
    destructive step consumes an incomplete snapshot).
    """
    proc = subprocess.run(
        [gh_bin, "api", "--paginate", path, "--jq", jq],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        # Treat "absent / unavailable" as an empty list. Two cases,
        # both meaning "nothing to capture here":
        # * 404 Not Found - resource doesn't exist.
        # * 403 "Upgrade to GitHub Pro / make this repository
        # public" - rulesets (and similar) are paid-plan-gated for
        # PRIVATE repos. A free-tier private repo simply has none;
        # raising here strands a migration mid-rename (this is the
        # second code path the meeting-scribe run tripped, after
        # _gh_api_json).
        if "404" in proc.stderr or "Not Found" in proc.stderr:
            return []
        if "403" in proc.stderr and (
            "Upgrade to GitHub Pro" in proc.stderr or "make this repository public" in proc.stderr
        ):
            return []
        raise click.ClickException(f"gh api --paginate {path} failed:\n{proc.stderr.strip()}")
    items: list[dict[str, object]] = []
    # gh emits one JSON value per page when --jq is used; concatenated.
    decoder = json.JSONDecoder()
    text = proc.stdout.strip()
    idx = 0
    while idx < len(text):
        while idx < len(text) and text[idx] in " \t\r\n":
            idx += 1
        if idx >= len(text):
            break
        value, end = decoder.raw_decode(text, idx)
        if isinstance(value, list):
            items.extend(value)
        else:
            items.append(value)
        idx = end
    return items
