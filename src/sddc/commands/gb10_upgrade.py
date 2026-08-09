"""sddc gb10 upgrade - self-upgrade the appliance to the latest PUBLIC release.

The appliance tracks the **public** release repos (anonymous, customer-safe).
Each release is a single orphan commit recreated upstream, so fast-forward is
impossible - the box syncs by fetching the public tags and hard-resetting to the
latest one, then refreshes the host venvs, re-imports the images those releases
reference, ``helm upgrade``s the stacks (materializing any NEW chart component),
and re-validates.

Usage:
  sddc gb10 upgrade                 # sync → venv → images → helm → validate
  sddc gb10 upgrade --check         # read-only preflight: is the update path wired?
  sddc gb10 upgrade --no-pull       # redeploy current on-disk source (local dev change)
  sddc gb10 upgrade --enable-diarization
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import click

from sddc.commands.gb10 import gb10
from sddc.commands.gb10_git import (
    checkout_latest_tag,
    current_tag,
    is_dirty,
    latest_remote_tag,
    on_release_tag,
    origin_url,
    private_refs,
    public_repo_url,
    remote_has_tags,
)
from sddc.output import SddcError

_SDDC_VENV = Path("/opt/sddc-cli/.venv")


# The validated-release stamp: the tags `gb10 upgrade` last synced AND verified
# end-to-end (host venv refresh + service restart + deploy + validate). This is
# the authoritative "running release", distinct from the git checkout tag, which
# the upgrade moves first and so can run ahead of what the host is serving.
# Resolved at call time (not import) so it tracks $HOME and is redirectable.
def _stamp_path() -> Path:
    return Path.home() / ".config" / "sddc" / "gb10" / "last-upgrade.json"


# Appliance stacks that carry a Helm chart + host package inside their repo clone.
# Each tuple is (internal-name, dir-aliases) - the alias covers a legacy
# hyphenated ~/auto-sre checkout from before the autosre slug migration.
_STACKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("meetingscribe", ()),
    ("autosre", ("auto-sre",)),
)


def _step(label: str, description: str) -> None:
    click.secho(f"\n[{label}] {description}", bold=True)


def _sddc_run(args: list[str], timeout: int = 1800) -> None:
    sddc = shutil.which("sddc") or "sddc"
    click.echo(f"  $ sddc {' '.join(args)}")
    result = subprocess.run([sddc, *args], timeout=timeout)
    if result.returncode != 0:
        raise SddcError(f"`sddc {' '.join(args)}` failed (exit {result.returncode})")


def _repos_base() -> Path:
    """Base dir the appliance bootstrap clones the public repos into.

    The GB10 install lays them out under ``/data/repos/<name>`` (overridable via
    ``MEETING_SCRIBE_REPO_ROOT``, the same contract the meetingscribe bootstrap
    and ``k3s/_repos.py`` honor). This is the highest-priority candidate so a
    venv-only ``sddc`` on a provisioned box finds the real checkout, not a stale
    legacy ``~`` clone.
    """
    return Path(os.environ.get("MEETING_SCRIBE_REPO_ROOT", "/data/repos")).expanduser()


def _repo_path(name: str, dir_aliases: tuple[str, ...] = ()) -> Path | None:
    """Resolve a repo checkout on the appliance.

    Appliance ``/data/repos/<name>`` layout first (the provisioned box), then the
    legacy onboard clone (~/<name>), the dev monorepo, and a shared /opt install.
    """
    for n in (name, *dir_aliases):
        for cand in (
            _repos_base() / n,
            Path.home() / n,
            Path.home() / "sddcinfo" / "repos" / n,
            Path(f"/opt/{n}"),
        ):
            if (cand / ".git").exists():
                return cand
    return None


def _sync_to_release(name: str, path: Path) -> str:
    """Fetch public tags and hard-reset the clone to the latest release tag.

    Public releases are orphan commits (no shared ancestor), so a fast-forward
    pull can never work; reset is the only thing that survives the model. Refuse
    on a dirty working tree so local edits are never clobbered silently.
    """
    if is_dirty(path):
        raise SddcError(
            f"{name}: working tree at {path} has uncommitted changes - refusing to reset.\n"
            f"  Commit/stash/restore it, then retry."
        )
    click.echo(f"  {name}: fetch public tags + reset --hard to latest release ...")
    tag = checkout_latest_tag(path, fetch=True)
    click.secho(f"  {name}: now at release {tag}", fg="green")
    return tag


def _refresh_venv(name: str, repo: Path) -> None:
    """Reinstall the released package into the repo's host .venv.

    A git reset updates the chart + source tree but NOT the wheel-installed host
    Python (the meeting-scribe service runs `python -m meeting_scribe` from this
    venv, and `validate` uses the same binary). Reinstall so host code matches the
    synced release; deps refresh from the lockfile when present.
    """
    venv = repo / ".venv"
    pip = venv / "bin" / "pip"
    if not pip.exists():
        click.secho(f"  {name}: no .venv at {venv} - skipping host-package refresh.", fg="yellow")
        return
    lock = repo / "requirements.lock"
    if lock.exists():
        click.echo(f"  {name}: pip install -r requirements.lock ...")
        r = subprocess.run([str(pip), "install", "-r", str(lock)], timeout=900, check=False)
        if r.returncode != 0:
            raise SddcError(f"{name}: lockfile dep install failed")
    # Install EDITABLE (-e), never a plain/force reinstall. The host services
    # resolve PROJECT_ROOT from the package __file__ (walking parents up to the
    # repo) to locate .venv, src, charts, and static assets. A non-editable copy
    # lands the package under .venv/lib/.../site-packages, so PROJECT_ROOT then
    # resolves INTO site-packages where there is no .venv, and meeting-scribe
    # aborts its own start with "No .venv found" (field break 2026-06-17). A git
    # reset already refreshed the repo tree the editable install points at, so
    # the lockfile deps above are all that actually need updating.
    no_deps = ["--no-deps"] if lock.exists() else []
    click.echo(f"  {name}: ensuring editable host install from synced source ...")
    r = subprocess.run(
        [str(pip), "install", "-e", str(repo), *no_deps],
        timeout=600,
        check=False,
    )
    if r.returncode != 0:
        raise SddcError(f"{name}: editable host install failed")
    click.secho(f"  {name}: editable host install refreshed at {repo}", fg="green")


def _restart_host_meeting_scribe() -> None:
    """Restart the host-side meeting-scribe service (AP-safe).

    `meeting-scribe restart` cycles the app server only; the WiFi AP runs in a
    separate hostapd unit and is never bounced. (autosre's runtime is the k3s
    pod, which the helm upgrade rolls.)
    """
    ms = _find_ms_cli()
    if not ms:
        click.secho("  meeting-scribe CLI not found - skipping host service restart.", fg="yellow")
        return
    click.echo(f"  $ {ms} restart")
    r = subprocess.run([ms, "restart"], timeout=300, check=False)
    if r.returncode != 0:
        raise SddcError("meeting-scribe restart failed after host-package refresh.")


def _find_ms_cli() -> str | None:
    ms = shutil.which("meeting-scribe")
    if ms:
        return ms
    # Appliance + legacy install spots (mirror gb10_versions._meeting_scribe_bin).
    for cand in (
        _repos_base() / "meetingscribe" / ".venv" / "bin" / "meeting-scribe",
        Path("/data/repos/meetingscribe/.venv/bin/meeting-scribe"),
        Path("/usr/local/bin/meeting-scribe"),
        Path.home() / "meetingscribe" / ".venv" / "bin" / "meeting-scribe",
    ):
        if cand.exists():
            return str(cand)
    return None


def _write_upgrade_stamp(synced_tags: dict[str, str]) -> None:
    """Record the tags this upgrade synced AND validated end-to-end.

    Written only on the full canonical path (see ``upgrade``), so the stamp is a
    truthful "running release" marker: a half-finished or local-dev redeploy
    never advances it.
    """
    path = _stamp_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**synced_tags, "validated_at": datetime.now(UTC).isoformat()}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _sddc_cli_version() -> str:
    """Installed sddc-cli version (read-only info line; not release-tag tracked)."""
    try:
        from importlib.metadata import version

        return version("sddc-cli")
    except Exception:
        return "unknown"


def _read_upgrade_stamp() -> dict[str, str]:
    """The last validated-upgrade stamp, or ``{}`` if none / unreadable."""
    try:
        data = json.loads(_stamp_path().read_text(encoding="utf-8"))
    except OSError, json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _stack_update_info(name: str, aliases: tuple[str, ...], stamp: dict[str, str]) -> dict:
    """Read-only running-vs-latest assessment for one stack.

    Enforces the same invariants as ``_run_check`` BEFORE trusting local state or
    touching the network: a clone with a wrong origin, leaked private refs, a
    dirty tree, or a non-tag HEAD reports unknown/error and is never used to
    query a remote. Only a clean public-tracking clone queries the canonical
    public URL for the latest tag.
    """
    path = _repo_path(name, aliases)
    if path is None:
        return {"running": None, "checkout": None, "latest": None, "state": "unknown", "reason": "no checkout found"}
    checkout = current_tag(path)
    base = {"running": None, "checkout": checkout, "latest": None}
    want = public_repo_url(name)
    have = origin_url(path)
    if have != want:
        return {**base, "state": "error", "reason": f"origin is {have!r}, expected public {want!r}"}
    leaked = private_refs(path)
    if leaked:
        return {**base, "state": "error", "reason": f"non-public refs present: {', '.join(leaked[:3])}"}
    if is_dirty(path):
        return {**base, "state": "error", "reason": "working tree has uncommitted changes"}
    if not on_release_tag(path):
        return {**base, "state": "unknown", "reason": "checkout is not on a release tag"}
    latest = latest_remote_tag(want)
    if latest is None:
        return {**base, "running": stamp.get(name), "state": "unknown", "reason": "public origin unreachable"}
    stamped = stamp.get(name)
    if stamped is None:
        return {
            "running": checkout,
            "checkout": checkout,
            "latest": latest,
            "state": "unverified",
            "reason": "no validated-upgrade record; showing checkout tag",
        }
    if stamped != checkout:
        return {
            "running": stamped,
            "checkout": checkout,
            "latest": latest,
            "state": "drift",
            "reason": "checkout differs from last validated upgrade",
        }
    if stamped == latest:
        return {"running": stamped, "checkout": checkout, "latest": latest, "state": "up_to_date", "reason": ""}
    return {
        "running": stamped,
        "checkout": checkout,
        "latest": latest,
        "state": "behind",
        "reason": f"{latest} available",
    }


def _overall_update_state(states: list[str]) -> str:
    """Roll per-stack states up into one pill state (ok / warn / error / none)."""
    if not states:
        return "none"
    if "error" in states:
        return "error"
    if all(s == "up_to_date" for s in states):
        return "ok"
    return "warn"


def _update_summary(by_stack: dict[str, dict]) -> str:
    behind = [n for n, c in by_stack.items() if c["state"] == "behind"]
    if behind:
        return "update available: " + ", ".join(f"{n} -> {by_stack[n]['latest']}" for n in behind)
    bad = [n for n, c in by_stack.items() if c["state"] in ("error", "unknown", "drift", "unverified")]
    if bad:
        return "needs attention: " + ", ".join(f"{n} ({by_stack[n]['state']})" for n in bad)
    return "all stacks on the latest public release"


def _run_check() -> None:
    """Read-only preflight: assert the GitHub update path is fully wired."""
    click.secho("\n=== sddc gb10 upgrade --check (read-only preflight) ===", bold=True)
    problems: list[str] = []
    for name, aliases in _STACKS:
        path = _repo_path(name, aliases)
        if path is None:
            problems.append(f"{name}: no checkout found (expected ~/{name}).")
            continue
        want = public_repo_url(name)
        have = origin_url(path)
        if have != want:
            problems.append(f"{name}: origin is {have!r}, expected public {want!r}.")
        leaked = private_refs(path)
        if leaked:
            problems.append(f"{name}: non-public refs present (reclone needed): {', '.join(leaked[:5])}")
        if is_dirty(path):
            problems.append(f"{name}: working tree dirty - reset would be refused.")
        reachable, ntags, err = remote_has_tags(path)
        if not reachable:
            problems.append(f"{name}: origin unreachable - {err}")
        elif ntags == 0:
            problems.append(f"{name}: origin advertises no release tags.")
        else:
            click.secho(f"  ✓ {name}: origin={want} ({ntags} tag(s)), tree clean, public-only.", fg="green")
    if problems:
        for p in problems:
            click.secho(f"  ✗ {p}", fg="red")
        raise SddcError("update path is NOT ready - fix the above before `sddc gb10 upgrade`.")
    click.secho("\n✓ update path ready - `sddc gb10 upgrade` can pull from GitHub.", fg="green", bold=True)


@gb10.command("reinstall-cli")
@click.option(
    "--provisioning-server",
    envvar="SDDC_PROVISIONING_SERVER",
    required=True,
    help="Base URL of the provisioning server (e.g. http://<provision-host>).",
)
def reinstall_cli(provisioning_server: str) -> None:
    """Refresh sddc-cli on this appliance from the provisioning wheelhouse (offline).

    The codified form of the box-side sddc-cli update: fetch the staged wheelhouse
    and reinstall into /opt/sddc-cli/.venv (mirrors the first-boot
    sddc-cli-bootstrap.sh). The running process keeps its loaded code; the next
    `sddc` invocation picks up the new version. No internet - wheels come from the
    provisioning LAN.
    """
    server = provisioning_server.rstrip("/")
    pip = _SDDC_VENV / "bin" / "pip"
    if not pip.exists():
        raise SddcError(f"sddc-cli venv not found at {_SDDC_VENV} - is this an onboarded appliance?")

    # Resolve the wheelhouse dir from the manifest (default matches serve staging).
    bundle_dir = "repos/sddc-cli-bundle"
    try:
        manifest = urllib.request.urlopen(f"{server}/manifest.yaml", timeout=15).read().decode()  # noqa: S310
        m = re.search(r"^\s*dir:\s*['\"]?(\S+?)['\"]?\s*$", manifest, re.MULTILINE)
        if m:
            bundle_dir = m.group(1)
    except Exception as exc:
        click.secho(f"  WARNING: could not read manifest ({exc}); using default {bundle_dir}", fg="yellow")

    wheelhouse_url = f"{server}/{bundle_dir}/wheels"
    cache = Path("/var/cache/sddc-cli-wheels")
    subprocess.run(["sudo", "mkdir", "-p", str(cache)], check=True, timeout=30)
    click.echo(f"  Fetching wheelhouse from {wheelhouse_url}/ ...")
    try:
        listing = urllib.request.urlopen(f"{wheelhouse_url}/", timeout=30).read().decode()  # noqa: S310
    except Exception as exc:
        raise SddcError(f"failed to list wheelhouse at {wheelhouse_url}: {exc}") from exc
    wheels = sorted(set(re.findall(r'href="([^"]+\.whl)"', listing)))
    if not wheels:
        raise SddcError(f"no wheels found at {wheelhouse_url} - was the wheelhouse staged?")
    for whl in wheels:
        name = whl.rsplit("/", 1)[-1]
        subprocess.run(
            ["sudo", "curl", "-fsSL", f"{wheelhouse_url}/{name}", "-o", str(cache / name)],
            check=True,
            timeout=120,
        )
    click.echo(f"  Reinstalling sddc-cli ({len(wheels)} wheels) into {_SDDC_VENV} ...")
    r = subprocess.run(
        [
            "sudo",
            str(pip),
            "install",
            "--no-index",
            f"--find-links={cache}",
            "--force-reinstall",
            "--no-deps",
            "sddc-cli",
        ],
        timeout=300,
        check=False,
    )
    if r.returncode != 0:
        raise SddcError("pip reinstall of sddc-cli failed")
    ver = subprocess.run(["sddc", "--version"], capture_output=True, text=True, timeout=30, check=False)
    click.secho(f"  ✓ sddc-cli refreshed: {ver.stdout.strip() or ver.stderr.strip()}", fg="green")


@gb10.command()
@click.option(
    "--check", "check_only", is_flag=True, help="Read-only preflight: is the GitHub update path wired? (no changes)"
)
@click.option("--no-pull", is_flag=True, help="Skip the release sync (redeploy the current on-disk source).")
@click.option("--no-validate", is_flag=True, help="Skip the post-upgrade validation gate.")
@click.option(
    "--enable-diarization",
    is_flag=True,
    help="Deploy pyannote diarization (requires HF_TOKEN / existing Secret).",
)
@click.option("--wait-timeout", default=600, show_default=True, type=int, help="Helm --wait timeout (seconds).")
def upgrade(check_only: bool, no_pull: bool, no_validate: bool, enable_diarization: bool, wait_timeout: int) -> None:
    """Self-upgrade to the latest public release (sync → venv → images → helm → validate).

    \b
    Steps:
      1. sync meeting-scribe + autosre to the latest PUBLIC release tag (fetch + reset)
      2. refresh host venvs from the synced source + restart the host service
      3. import container images into k3s containerd
      4. helm upgrade both stacks - applies chart changes, incl. NEW components
      5. validate (meeting-scribe validate --customer-flow)
    """
    if check_only:
        _run_check()
        return

    click.secho("\n=== sddc gb10 upgrade (self-upgrade to latest public release) ===", bold=True)

    # ── Step 1: sync source to latest release tag ────────────────────────────
    _step("1/5", "Sync source to latest public release (fetch + reset --hard)")
    synced: list[tuple[str, Path]] = []
    synced_tags: dict[str, str] = {}
    if no_pull:
        click.secho("  --no-pull: redeploying current on-disk source.", fg="yellow")
        for name, aliases in _STACKS:
            path = _repo_path(name, aliases)
            if path is not None:
                synced.append((name, path))
    else:
        for name, aliases in _STACKS:
            path = _repo_path(name, aliases)
            if path is None:
                click.secho(f"  WARNING: {name} checkout not found - skipping.", fg="yellow")
                continue
            synced_tags[name] = _sync_to_release(name, path)
            synced.append((name, path))
        if not synced:
            raise SddcError("no repo checkouts found to upgrade (expected ~/meetingscribe, ~/autosre)")

    # ── Step 2: refresh host venvs + restart host service ─────────────────────
    _step("2/5", "Refresh host venvs from synced source + restart host service")
    if no_pull:
        click.secho("  --no-pull: leaving host venvs as-is.", fg="yellow")
    else:
        for name, path in synced:
            _refresh_venv(name, path)
        _restart_host_meeting_scribe()

    # ── Step 3: import images ────────────────────────────────────────────────
    _step("3/5", "Import container images into k3s containerd")
    _sddc_run(["k3s", "import-images"])

    # ── Step 4: helm upgrade (applies new components) ────────────────────────
    # Deploy meeting-scribe + autosre explicitly, NOT --stack all - `all` also
    # includes autoswe (a separate product not provisioned here), which fails on
    # the missing chart.
    _step("4/5", "helm upgrade both stacks (applies new/changed components)")
    for stack in ("meeting-scribe", "autosre"):
        deploy = ["k3s", "deploy", "--stack", stack, "--wait-timeout", str(wait_timeout)]
        if enable_diarization and stack == "meeting-scribe":
            deploy.append("--enable-diarization")
        _sddc_run(deploy)

    # ── Step 4b: refresh the always-on fleet wiki ────────────────────────────
    # Git hooks do NOT fire on fetch/reset, so the wiki must be regenerated
    # explicitly after a sync. Best-effort: a wiki hiccup never fails the upgrade.
    _step("4b/5", "Regenerate + redeploy the fleet wiki (regen --all)")
    try:
        _sddc_run(["repo", "wiki", "regen", "--all"])
        _sddc_run(["k3s", "deploy", "--stack", "repo-wiki", "--wait-timeout", str(wait_timeout)])
    except (SddcError, subprocess.SubprocessError) as exc:
        click.secho(f"  wiki refresh failed (non-fatal): {exc}", fg="yellow")

    # ── Step 5: validate ─────────────────────────────────────────────────────
    if no_validate:
        click.secho("\n[5/5] --no-validate: skipping post-upgrade validation.", fg="yellow")
    else:
        _step("5/5", "Validate (meeting-scribe validate --customer-flow)")
        ms = _find_ms_cli()
        if not ms:
            raise SddcError("meeting-scribe CLI not found - cannot validate the upgrade")
        click.echo(f"  $ {ms} validate --customer-flow")
        r = subprocess.run([ms, "validate", "--customer-flow"], timeout=300, check=False)
        if r.returncode != 0:
            raise SddcError("post-upgrade validation failed. Inspect `sddc k3s status`.")

    # Stamp the validated running release ONLY on the full canonical path: a
    # `--no-pull` redeploy skips the host venv refresh + restart, and
    # `--no-validate` skips the proof gate, so neither records a running release.
    if not no_pull and not no_validate and synced_tags:
        _write_upgrade_stamp(synced_tags)
        click.secho(f"  recorded validated release: {synced_tags}", fg="green")

    click.secho("\n✓ upgrade complete - appliance is on the latest public release.", fg="green", bold=True)


@gb10.command("update-status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def update_status(as_json: bool) -> None:
    """Report whether the appliance is running the latest PUBLIC release.

    Read-only, safe to poll. For each release stack (meetingscribe, autosre)
    compares the running release (the last validated upgrade) to the latest
    public release tag. The :4443 "Updates & health" card reads this.
    """
    stamp = _read_upgrade_stamp()
    by_stack: dict[str, dict] = {}
    for name, aliases in _STACKS:
        by_stack[name] = _stack_update_info(name, aliases, stamp)
    state = _overall_update_state([c["state"] for c in by_stack.values()])
    summary = _update_summary(by_stack)
    payload = {
        "state": state,
        "summary": summary,
        "text": summary,
        "by_stack": by_stack,
        # sddc-cli updates via the offline wheelhouse (reinstall-cli), not this
        # release-tag path, so it is a read-only info line, not an updatable row.
        "sddc_cli": _sddc_cli_version(),
    }
    if as_json:
        click.echo(json.dumps(payload))
    else:
        click.secho(f"update status: {summary}", bold=True)
        for name, c in by_stack.items():
            running = c.get("running") or c.get("checkout") or "?"
            latest = c.get("latest") or "?"
            line = f"  {name}: running {running}, latest {latest} [{c['state']}]"
            if c.get("reason"):
                line += f" - {c['reason']}"
            click.echo(line)
    sys.exit(0 if state == "ok" else 1)


@gb10.command("healthcheck")
def healthcheck() -> None:
    """Run the live-stack end-to-end health check (meeting-scribe customer flow).

    The same gate ``upgrade`` runs as its final step, exposed standalone so an
    operator can confirm the appliance is healthy on demand (the :4443 console
    "Run health check" action launches this as a durable job). Non-destructive.
    """
    ms = _find_ms_cli()
    if not ms:
        raise SddcError("meeting-scribe CLI not found - cannot run the health check")
    click.echo(f"  $ {ms} validate --customer-flow")
    r = subprocess.run([ms, "validate", "--customer-flow"], timeout=600, check=False)
    if r.returncode != 0:
        raise SddcError("health check FAILED. Inspect `sddc k3s status`.")
    click.secho("✓ health check passed - the live stack is serving end-to-end.", fg="green", bold=True)
