"""sddc gb10 dev - sync the local dev tree onto THIS box's live services.

A this-box-only preview/test step that happens BEFORE committing and publishing.
The live :4443 console, the meeting-scribe app, and the net daemon run as the
delladmin user importing code from ``/data/repos/<name>`` (a pristine public
``main`` checkout). Each is an EDITABLE install whose one-line ``.pth`` points at
``/data/repos/<name>/src``. So the toggle is:

  rsync the dev tree into a parallel overlay ``/data/repos-dev/<slug>``, rewrite
  each editable ``.pth`` prefix ``/data/repos`` -> ``/data/repos-dev``, restart
  the delladmin services.

``/data/repos`` is never touched (it stays public main); revert is the reverse
prefix swap. Because every subprocess + ``systemd-run`` job resolves the package
through the same ``.pth``, the whole live surface runs dev.

Scope is intentionally narrow: this dev-bootstrapped box, where the targeted
components are editable installs. ``deploy`` PROVES that first and aborts before
any change if a component is not editable (e.g. a stock ``/opt/sddc-cli/.venv``
box); it never silently no-ops.

Boundary: this does NOT rebuild the baked-in pod container images (those are
built in the meetingscribe/autoswe repos, not here). It covers host-side code
(via the ``.pth`` overlay) and k3s charts/values/injected patches (via
``MEETING_SCRIBE_REPO_ROOT=/data/repos-dev sddc k3s deploy``). ``--import-from-docker``
bridges locally-built images.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import click

from sddc.commands.gb10 import gb10
from sddc.output import SddcError

LIVE_ROOT = Path("/data/repos")
OVERLAY_ROOT = Path("/data/repos-dev")
_MARKER = OVERLAY_ROOT / ".active.json"
_DELLADMIN = "delladmin"
_USER_SYSTEMCTL = ["sudo", "-n", "systemctl", "--machine=delladmin@.host", "--user"]

# Artifacts the overlay never needs: the live /data/repos/*/.venv is reused via
# the .pth repoint, and .git is excluded (so overlay carries no history).
_RSYNC_EXCLUDES = (
    ".git",
    ".venv",
    "__pycache__",
    "*.pyc",
    "node_modules",
    # Anchor dist/build to the repo root (leading /) so they skip top-level
    # transient build output WITHOUT nuking nested served artifacts. meeting-
    # scribe ships compiled assets in static/dist and static/css/dist (the
    # Tailwind build); an unanchored `dist` stripped those from the overlay and
    # served an UNSTYLED page (CSS 404). Keep the nested ones.
    "/dist",
    "/build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    # certs/ is a per-box TLS artifact. Rsyncing the dev clone's certs/ over the
    # overlay copies a stale-SAN leaf, which makes the server regenerate a fresh
    # cert on restart (a new fingerprint every deploy that breaks every device
    # that trusted the old one). Exclude it so the overlay keeps its own cert.
    "certs",
    # .env is a per-box artifact too: production has no .env and reads correct
    # defaults, so the overlay must never carry the dev clone's stale .env over it.
    ".env",
)


@dataclass(frozen=True)
class _Component:
    key: str  # operator-facing name + `--only` value
    src_dir: str  # dev-tree dir under --from-root (autosre lives in `auto-sre`)
    slug: str  # overlay dir under /data/repos-dev
    pkg_token: str  # editable .pth filename token (`*editable*<token>*.pth`)
    pth_search: tuple[str, ...]  # base dirs to search for that .pth
    services: tuple[str, ...]  # delladmin user units to restart
    k3s_stack: str | None  # `sddc k3s deploy --stack <x>` to apply dev charts


# The host-side editable installs this box runs. autosre has no host systemd unit
# (its host proxies are not unit-managed and its real surface is the k3s chart),
# so its dev charts go out via k3s and its .pth repoint only affects manual runs.
COMPONENTS: tuple[_Component, ...] = (
    _Component(
        "sddc-cli",
        "sddc-cli",
        "sddc-cli",
        "sddc_cli",
        # BOTH entry points: the operator's mise python (/usr/local/bin/sddc,
        # the console unit) AND the /data/repos deploy venv behind
        # ~/.local/bin/sddc, which wins PATH in login shells (bash -lc), so the
        # gpu-boot unit and console jobs run it. Repointing only the mise .pth
        # left those on stale public main while `dev status` said DEV overlay
        # (2026-07-10).
        (
            f"/home/{_DELLADMIN}/.local/share/mise/installs/python",
            "/data/repos/sddc-cli/.venv",
        ),
        ("sddc-gb10-admin.service",),
        None,
    ),
    _Component(
        "meetingscribe",
        "meetingscribe",
        "meetingscribe",
        "meeting_scribe",
        ("/data/repos/meetingscribe/.venv",),
        ("meeting-scribe.service", "meeting-scribe-net.service"),
        "meeting-scribe",
    ),
    _Component(
        "autosre",
        "auto-sre",
        "autosre",
        "autosre",
        ("/data/repos/autosre/.venv",),
        (),
        "autosre",
    ),
)
_BY_KEY = {c.key: c for c in COMPONENTS}


# --- shell-out seams (monkeypatched in tests) ------------------------------


def _sh(
    argv: list[str],
    *,
    capture: bool = False,
    check: bool = True,
    input_text: str | None = None,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    r = subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv,
        capture_output=capture,
        text=True,
        input=input_text,
        env=env,
        timeout=3600,
        check=False,
    )
    if check and r.returncode != 0:
        detail = (getattr(r, "stderr", "") or "").strip()
        raise SddcError(f"command failed (exit {r.returncode}): {' '.join(argv[:6])}\n  {detail[:300]}")
    return r


def _resolve_pths(comp: _Component) -> list[Path]:
    """EVERY editable .pth the live runtime imports this component through.

    A component can have more than one entry point (sddc-cli: the mise python
    behind /usr/local/bin AND the /data/repos deploy venv behind ~/.local/bin);
    all of them must swing together or the box runs two versions at once
    depending on how a unit resolves the binary.
    """
    found: list[Path] = []
    for base in comp.pth_search:
        r = _sh(["sudo", "-n", "find", base, "-name", f"*editable*{comp.pkg_token}*.pth"], capture=True, check=False)
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.endswith(".pth") and Path(line) not in found:
                found.append(Path(line))
    return found


def _read_pth(path: Path) -> str:
    return _sh(["sudo", "-n", "cat", str(path)], capture=True).stdout.strip()


def _write_pth(path: Path, content: str) -> None:
    if not content.endswith("\n"):
        content += "\n"
    _sh(["sudo", "-n", "tee", str(path)], capture=True, input_text=content)


def _rsync_overlay(comp: _Component, src: Path) -> None:
    dest = OVERLAY_ROOT / comp.slug
    _sh(["sudo", "-n", "mkdir", "-p", str(dest)])
    excludes = [f"--exclude={e}" for e in _RSYNC_EXCLUDES]
    _sh(["sudo", "-n", "rsync", "-a", "--delete", *excludes, f"{src}/", f"{dest}/"])
    _sh(["sudo", "-n", "chown", "-R", f"{_DELLADMIN}:{_DELLADMIN}", str(dest)])
    # rsync -a --delete (not --delete-excluded) PRESERVES an already-present
    # excluded file on the destination, so excluding .env above stops a NEW stale
    # .env from being copied in but does not clear one left by a prior deploy.
    # Remove it outright: production has no .env and reads correct defaults.
    _sh(["sudo", "-n", "rm", "-f", str(dest / ".env")])
    # The overlay reuses the live /data/repos/<slug>/.venv (excluded from the rsync
    # above). Symlink it in so a tool that resolves a repo-root-relative venv finds
    # the real interpreter instead of crashing: meeting-scribe's `start` checks
    # PROJECT_ROOT/.venv, and PROJECT_ROOT follows the imported code to the overlay,
    # so without this it failed with "No .venv found" and crashlooped :443. rsync
    # --delete protects the excluded .venv, so this symlink survives re-runs.
    real_venv = Path("/data/repos") / comp.slug / ".venv"
    if _sh(["sudo", "-n", "test", "-d", str(real_venv)], check=False).returncode == 0:
        link = dest / ".venv"
        _sh(["sudo", "-n", "ln", "-sfn", str(real_venv), str(link)])
        _sh(["sudo", "-n", "chown", "-h", f"{_DELLADMIN}:{_DELLADMIN}", str(link)])
    # certs/ is excluded above (the `certs` entry in _RSYNC_EXCLUDES) but NOT
    # symlinked: the server self-heals a missing cert dir on startup, and the
    # exclude alone is what fixes the churn (the rsync no longer copies the dev
    # clone's stale-SAN leaf over the live one, so no regenerate-on-restart).
    # The overlay just keeps its own per-box cert across deploys.


def _restart_services(units: list[str]) -> None:
    _sh([*_USER_SYSTEMCTL, "daemon-reload"])
    for unit in units:
        _sh([*_USER_SYSTEMCTL, "restart", unit])


def _sddc_k3s(args: list[str], repo_root: Path) -> None:
    sddc = shutil.which("sddc") or "sddc"
    env = {**os.environ, "MEETING_SCRIBE_REPO_ROOT": str(repo_root)}
    click.echo(f"  $ MEETING_SCRIBE_REPO_ROOT={repo_root} sddc {' '.join(args)}")
    _sh([sddc, *args], env=env)


def _console_healthz(*, tries: int = 8, delay: float = 1.0) -> str:
    """Poll the :4443 console healthz, tolerating the post-restart rebind race."""
    code = "000"
    for i in range(tries):
        code = _sh(
            ["curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}", "https://127.0.0.1:4443/healthz"],
            capture=True,
            check=False,
        ).stdout.strip()
        if code == "200":
            return code
        if i < tries - 1:
            time.sleep(delay)
    return code


def _dev_commit(src: Path) -> str:
    """`git describe` of a dev source tree (+ a dirty marker), for status/marker."""
    r = subprocess.run(
        ["git", "-C", str(src), "describe", "--tags", "--always", "--dirty"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return r.stdout.strip() or "?" if r.returncode == 0 else "?"


def _source_ok(src: Path) -> bool:
    return (src / ".git").exists()


def _write_marker(payload: dict) -> None:
    _sh(["sudo", "-n", "mkdir", "-p", str(OVERLAY_ROOT)])
    _sh(["sudo", "-n", "tee", str(_MARKER)], capture=True, input_text=json.dumps(payload, indent=2) + "\n")
    _sh(["sudo", "-n", "chown", f"{_DELLADMIN}:{_DELLADMIN}", str(_MARKER)], check=False)


def _read_marker() -> dict:
    r = _sh(["sudo", "-n", "cat", str(_MARKER)], capture=True, check=False)
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError, TypeError:
        return {}
    return data if isinstance(data, dict) else {}


def _delete_marker() -> None:
    _sh(["sudo", "-n", "rm", "-f", str(_MARKER)], check=False)


# --- pure helpers ----------------------------------------------------------


def _swap(content: str, *, to_dev: bool) -> str:
    """Toggle an editable .pth between live and overlay roots.

    The trailing slash makes this idempotent both ways: ``/data/repos/`` is not a
    substring of ``/data/repos-dev/``, so re-running never double-rewrites.
    """
    if to_dev:
        return content.replace(f"{LIVE_ROOT}/", f"{OVERLAY_ROOT}/")
    return content.replace(f"{OVERLAY_ROOT}/", f"{LIVE_ROOT}/")


def _is_overlay(content: str) -> bool:
    return f"{OVERLAY_ROOT}/" in content


def _repoint(pth: Path, *, to_dev: bool) -> bool:
    """Swap the .pth in place; return True if it changed (idempotent)."""
    content = _read_pth(pth)
    new = _swap(content, to_dev=to_dev)
    if new.strip() == content.strip():
        return False
    _write_pth(pth, new)
    return True


def _select(only: str | None) -> list[_Component]:
    if not only:
        return list(COMPONENTS)
    if only not in _BY_KEY:
        raise SddcError(f"unknown component {only!r}; choose one of: {', '.join(_BY_KEY)}")
    return [_BY_KEY[only]]


# --- commands --------------------------------------------------------------


@gb10.group()
def dev() -> None:
    """Sync the local dev tree onto THIS box's live services (pre-publish preview).

    \b
      sddc gb10 dev deploy   # dev tree -> /data/repos-dev overlay -> live services
      sddc gb10 dev restore  # back to /data/repos public main
      sddc gb10 dev status   # which components are on the dev overlay
    """


@dev.command()
@click.option(
    "--only", type=click.Choice([c.key for c in COMPONENTS]), help="Deploy just one component (default: all present)."
)
@click.option("--host-only", is_flag=True, help="Skip the k3s chart redeploy (host code only, fastest).")
@click.option(
    "--import-from-docker",
    is_flag=True,
    help="First `k3s import-images --from-docker` (load images you built locally).",
)
@click.option("--from-root", type=click.Path(file_okay=False), help="Dev checkouts root (default: ~/sddcinfo/repos).")
def deploy(only: str | None, host_only: bool, import_from_docker: bool, from_root: str | None) -> None:
    """Point the live services at the current dev tree (this box only)."""
    comps = _select(only)
    root = Path(from_root) if from_root else Path.home() / "sddcinfo" / "repos"

    # ── Preflight: PROVE every target is editable + has a dev source, BEFORE any
    # mutation. A stock non-editable box aborts here with no changes made.
    plan: list[tuple[_Component, list[Path], Path]] = []
    for c in comps:
        pths = _resolve_pths(c)
        if not pths or any(LIVE_ROOT.as_posix() not in _read_pth(p) for p in pths):
            raise SddcError(
                f"{c.key}: no editable /data/repos install found (searched {', '.join(c.pth_search)}).\n"
                f"  `sddc gb10 dev` only supports this dev-bootstrapped (editable) box. Aborting, no changes made."
            )
        src = root / c.src_dir
        if not _source_ok(src):
            raise SddcError(
                f"{c.key}: dev source {src} not found (expected a git checkout). Aborting, no changes made."
            )
        plan.append((c, pths, src))

    click.secho("\n=== sddc gb10 dev deploy (dev tree -> live, this box only) ===", bold=True)

    # ── Overlay rsync + .pth repoint (every entry point, so no unit can lag).
    commits: dict[str, str] = {}
    for c, _pths, src in plan:
        click.echo(f"  {c.key}: rsync {src} -> {OVERLAY_ROOT / c.slug}")
        _rsync_overlay(c, src)
        commits[c.key] = _dev_commit(src)
    for c, pths, _src in plan:
        for pth in pths:
            changed = _repoint(pth, to_dev=True)
            click.secho(f"  {c.key}: {'repointed' if changed else 'already on'} dev overlay ({pth})", fg="green")

    _write_marker(
        {
            "deployed_at": datetime.now(UTC).isoformat(),
            "from_root": str(root),
            "stacks": [c.key for c, _, _ in plan],
            "source_commits": commits,
            "host_only": host_only,
        }
    )

    # ── k3s charts/config from the overlay (unless host-only).
    if not host_only:
        if import_from_docker:
            _sddc_k3s(["k3s", "import-images", "--from-docker"], OVERLAY_ROOT)
        for c, _pth, _src in plan:
            if c.k3s_stack:
                _sddc_k3s(["k3s", "deploy", "--stack", c.k3s_stack], OVERLAY_ROOT)

    # ── Restart the live services that changed.
    units = sorted({u for c, _, _ in plan for u in c.services})
    if units:
        click.echo(f"  restarting: {', '.join(units)}")
        _restart_services(units)

    # ── Verify + report. The console takes a moment to rebind :4443 after a
    # restart, so poll healthz briefly rather than probing once into a race.
    healthz = _console_healthz() if any(c.key == "sddc-cli" for c, _, _ in plan) else ""
    click.secho("\nDEV overlay LIVE on this box:", fg="yellow", bold=True)
    for c, _pth, _src in plan:
        click.echo(f"  {c.key}: {commits.get(c.key, '?')}")
    if any(c.key == "sddc-cli" for c, _, _ in plan):
        click.echo(f"  :4443 healthz -> HTTP {healthz or '?'}")
    no_unit = [c.key for c, _, _ in plan if not c.services]
    if no_unit:
        click.secho(
            f"  note: {', '.join(no_unit)} has no host systemd unit; its host proxies (if any) restart manually.",
            fg="yellow",
        )
    click.secho(
        "  Run `sddc gb10 dev restore` before relying on public main (a real `gb10 upgrade` won't undo this).",
        fg="yellow",
    )


@dev.command()
@click.option("--host-only", is_flag=True, help="Skip the k3s public-chart redeploy.")
def restore(host_only: bool) -> None:
    """Return the live services to /data/repos public main (idempotent)."""
    restored: list[_Component] = []
    for c in COMPONENTS:
        changed_any = False
        for pth in _resolve_pths(c):
            if _is_overlay(_read_pth(pth)) and _repoint(pth, to_dev=False):
                changed_any = True
                click.secho(f"  {c.key}: restored to public main ({pth})", fg="green")
        if changed_any:
            restored.append(c)

    if not restored:
        click.secho("Already on public main (nothing to restore).", fg="green")
        _delete_marker()
        return

    # Re-apply public charts for the stacks that were on dev, then restart.
    if not host_only:
        for c in restored:
            if c.k3s_stack:
                _sddc_k3s(["k3s", "deploy", "--stack", c.k3s_stack], LIVE_ROOT)
    units = sorted({u for c in restored for u in c.services})
    if units:
        _restart_services(units)
    _delete_marker()
    click.secho("\nRestored to /data/repos public main.", fg="green", bold=True)


@dev.command()
def status() -> None:
    """Show which components are on the dev overlay vs public main."""
    marker = _read_marker()
    commits = marker.get("source_commits", {}) if isinstance(marker, dict) else {}
    any_dev = False
    click.secho("component       state         source", bold=True)
    for c in COMPONENTS:
        pths = _resolve_pths(c)
        if not pths:
            click.echo(f"  {c.key:<14} (not an editable install)")
            continue
        overlay_flags = [_is_overlay(_read_pth(p)) for p in pths]
        dev_active = any(overlay_flags)
        any_dev = any_dev or dev_active
        if all(overlay_flags):
            state = "DEV overlay"
        elif dev_active:
            # Split brain: two entry points running two versions (the exact
            # 2026-07-10 failure). Surface it loudly instead of picking one.
            state = "MIXED (!)"
        else:
            state = "public main"
        src = commits.get(c.key, "") if dev_active else ""
        click.echo(f"  {c.key:<14} {state:<13} {src}")
    if any_dev:
        click.secho("\nDEV overlay is ACTIVE on this box.", fg="yellow", bold=True)
        click.secho(
            "  A real `sddc gb10 upgrade` resets /data/repos but NOT the .pth, so the overlay would persist.",
            fg="yellow",
        )
        click.secho("  Run `sddc gb10 dev restore` to return to public main.", fg="yellow")
    else:
        click.secho("\nAll components on /data/repos public main.", fg="green")
