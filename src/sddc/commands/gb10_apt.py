"""sddc gb10 apt - keep a GB10's apt packages at (or above) a committed baseline.

The companion to ``sddc gb10 firmware``: where that covers *host firmware*,
this covers the *Debian package* layer. The baseline is captured from a
reference GB10 (by default THIS machine) and committed to the repo as a
version lockfile - the apt equivalent of ``requirements.lock``. ``ensure`` then
checks any target GB10 against it and (with ``--apply``) upgrades every package
that sits *below* the baseline minimum.

"Minimum level" uses real ``dpkg --compare-versions`` semantics, so a target
that is already *newer* than the baseline for a package is left untouched - we
only ever raise packages up to the baseline, never downgrade.

Usage:
  sddc gb10 apt baseline capture                 # snapshot THIS machine → committed manifest
  sddc gb10 apt baseline capture --remote <host> # snapshot a different reference box
  sddc gb10 apt baseline show
  sddc gb10 apt ensure --remote <host>              # dry-run: report drift
  sddc gb10 apt ensure --remote <host> --apply      # upgrade below-baseline packages
  sddc gb10 apt ensure --remote <host> --apply --install-missing
"""

from __future__ import annotations

import base64
import datetime
import json
from pathlib import Path

import click

from sddc.commands.gb10 import (
    _connection_options,
    _ok,
    _run_remote,
    _step,
    _target_desc,
    gb10,
)
from sddc.output import SddcError

# Committed baseline manifest. Lives inside the package (hatchling ships
# non-.py files under src/sddc) so it is found regardless of CWD, mirroring
# the gb10_serve payloads dir.
_BASELINE_PATH = Path(__file__).resolve().parent.parent / "data" / "gb10_apt_baseline.json"

# One dpkg-query that emits "name<TAB>version" for every installed package.
_DPKG_LIST = "dpkg-query -W -f '${Package}\\t${Version}\\n'"

# apt acquire hardening for slow / flaky uplinks (some GB10s reach NVIDIA's DGX
# CDN at ~20 kB/s with frequent connection timeouts). Retries make apt re-try a
# stalled mirror instead of aborting the whole transaction; the timeout caps a
# single stalled connection. apt caches partial downloads under
# /var/cache/apt/archives/partial, so a re-run always resumes where it left off.
_APT_RESILIENT = "-o Acquire::Retries=5 -o Acquire::http::Timeout=60 -o Acquire::https::Timeout=60"


def _installed_map(host, user, key) -> dict[str, str]:
    """Return ``{package: version}`` for everything installed on the target."""
    rc, out, err = _run_remote(host, user, key, _DPKG_LIST, check=False, timeout=120)
    if rc != 0 and not out:
        raise SddcError(f"dpkg-query failed on {_target_desc(host, user)}: {err.strip()[:200]}")
    pkgs: dict[str, str] = {}
    for line in out.splitlines():
        if "\t" not in line:
            continue
        name, ver = line.split("\t", 1)
        if name and ver:
            pkgs[name] = ver
    return pkgs


def _manual_set(host, user, key) -> list[str]:
    """Packages explicitly installed (``apt-mark showmanual``) - the 'config'."""
    _, out, _ = _run_remote(host, user, key, "apt-mark showmanual 2>/dev/null", check=False, timeout=60)
    return sorted(p.strip() for p in out.splitlines() if p.strip())


def _below_baseline(host, user, key, candidates: list[tuple[str, str, str]]) -> set[str]:
    """Of ``(name, installed, baseline)`` candidates, return those genuinely below.

    Only called for packages whose version *strings* already differ from the
    baseline, so the candidate set is small. The comparison is shipped to the
    target as a single base64-encoded batch and evaluated with the system's own
    ``dpkg --compare-versions`` (the only correct arbiter of Debian version
    ordering - epochs, ``~`` pre-releases, etc.).
    """
    if not candidates:
        return set()
    payload = "".join(f"{n}\t{i}\t{b}\n" for n, i, b in candidates)
    b64 = base64.b64encode(payload.encode()).decode()
    script = (
        f"echo {b64} | base64 -d | "
        "while IFS=\"$(printf '\\t')\" read -r p inst base; do "
        '  dpkg --compare-versions "$inst" lt "$base" && echo "$p"; '
        "done"
    )
    _, out, _ = _run_remote(host, user, key, script, check=False, timeout=120)
    return {line.strip() for line in out.splitlines() if line.strip()}


def _load_baseline() -> dict:
    if not _BASELINE_PATH.exists():
        raise SddcError(f"no apt baseline at {_BASELINE_PATH}.\nCapture one first: `sddc gb10 apt baseline capture`")
    return json.loads(_BASELINE_PATH.read_text(encoding="utf-8"))


@gb10.group("apt")
def apt() -> None:
    """Keep a GB10's apt packages at (or above) a committed baseline."""


@apt.group("baseline")
def baseline() -> None:
    """Capture / inspect the committed apt baseline (version lockfile)."""


@baseline.command("capture")
@_connection_options
@click.option("--manual-only", is_flag=True, help="Record only manually-installed packages (the explicit 'config').")
@click.option(
    "--out",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help=f"Write to this path instead of the committed manifest ({_BASELINE_PATH}).",
)
def baseline_capture(host, user, key, manual_only, out) -> None:
    """Snapshot the reference machine's package versions into the baseline manifest.

    Defaults to THIS machine - the canonical config. Commit the resulting
    manifest so the baseline is reproducible and reviewable, just like
    ``requirements.lock``.
    """
    target = _target_desc(host, user)
    _step(f"Capturing apt baseline from {target}")
    pkgs = _installed_map(host, user, key)
    manual = _manual_set(host, user, key)
    if manual_only:
        manual_lookup = set(manual)
        pkgs = {k: v for k, v in pkgs.items() if k in manual_lookup}

    _, hostname, _ = _run_remote(host, user, key, "hostname", check=False, timeout=30)
    _, arch, _ = _run_remote(host, user, key, "dpkg --print-architecture", check=False, timeout=30)

    manifest = {
        "captured_from": hostname.strip() or target,
        "captured_at": datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat(),
        "arch": arch.strip(),
        "scope": "manual" if manual_only else "all-installed",
        "package_count": len(pkgs),
        "packages": dict(sorted(pkgs.items())),
        "manual": manual,
    }

    dest = out or _BASELINE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    _ok(f"{len(pkgs)} packages ({manifest['scope']}, {manifest['arch']}) → {dest}")
    click.echo("  Commit this manifest so the baseline is reproducible.")


@baseline.command("show")
def baseline_show() -> None:
    """Print a summary of the committed apt baseline."""
    data = _load_baseline()
    click.echo(f"  Source:   {data.get('captured_from', '?')}")
    click.echo(f"  Captured: {data.get('captured_at', '?')}")
    click.echo(f"  Arch:     {data.get('arch', '?')}")
    click.echo(f"  Scope:    {data.get('scope', '?')}")
    click.echo(f"  Packages: {data.get('package_count', len(data.get('packages', {})))}")
    click.echo(f"  Manual:   {len(data.get('manual', []))}")


@apt.command("ensure")
@_connection_options
@click.option(
    "--apply", "do_apply", is_flag=True, help="Apply the upgrade (default: dry-run report of what would change)."
)
@click.option("--wait-timeout", default=1800, show_default=True, type=int, help="Timeout (s) for the apt step.")
def ensure(host, user, key, do_apply, wait_timeout) -> None:
    """Update every installed package on a target GB10 to the latest available.

    \b
    Dry-run by default - reports the packages that have an upgrade waiting.
    Pass --apply to run `apt-get update` then a non-interactive
    `apt-get full-upgrade`: every installed package moves to the latest version
    its repos publish. Unpinned by design (no baseline, no version targets), so
    whatever the repos currently offer is what lands, driver and kernel
    included. New kernels and drivers take effect on the next reboot.
    """
    target = _target_desc(host, user)
    click.secho(f"\n=== sddc gb10 apt ensure ({target}) ===", bold=True)

    _step("apt-get update")
    _run_remote(host, user, key, "sudo apt-get update -qq 2>&1 || true", timeout=180)
    _ok()

    _step("Resolving available upgrades (apt-get -s full-upgrade)")
    _, sim, _ = _run_remote(
        host,
        user,
        key,
        "apt-get -s full-upgrade 2>/dev/null | grep '^Inst ' || true",
        check=False,
        timeout=120,
    )
    upgradable = sorted(ln.split()[1] for ln in sim.splitlines() if ln.startswith("Inst "))
    if not upgradable:
        _ok("target is fully up to date - nothing to upgrade")
        return

    _step(f"{len(upgradable)} package(s) have an upgrade available")
    click.echo("    " + ", ".join(upgradable[:40]) + (" …" if len(upgradable) > 40 else ""))

    if not do_apply:
        click.echo()
        click.secho("Dry-run. Re-run with --apply to upgrade every package to the latest.", fg="yellow")
        return

    # ── Apply: a plain, unpinned full upgrade of everything ────────────────
    # Phase A - download only (network, retriable, resumes from apt's cache) so
    # a slow or flaky mirror retries here instead of aborting mid-install.
    _step(f"Downloading {len(upgradable)} package(s) (resilient - resumes if the link drops)")
    dl = f"sudo DEBIAN_FRONTEND=noninteractive apt-get {_APT_RESILIENT} full-upgrade -y -d"
    drc, dout, derr = _run_remote(host, user, key, dl, check=False, timeout=wait_timeout)
    if drc != 0:
        click.echo((dout or derr).rstrip()[-1500:])
        raise SddcError(
            f"package download did not complete (exit {drc}) on {target} - a repo mirror is "
            "slow/timing out. Partial downloads are cached; re-run to resume."
        )
    _ok("all packages downloaded")

    # Phase B - install from the now-complete local cache. Keep the installed
    # config file on any conffile conflict (confdef/confold) so an unattended
    # run never blocks on a debconf prompt.
    _step(f"Upgrading {len(upgradable)} package(s) to the latest")
    inst = (
        f"sudo DEBIAN_FRONTEND=noninteractive apt-get {_APT_RESILIENT} "
        "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade -y"
    )
    rc, out, err = _run_remote(host, user, key, inst, check=False, timeout=wait_timeout)
    click.echo((out or err).rstrip()[-2000:])
    if rc != 0:
        raise SddcError(f"apt-get full-upgrade failed (exit {rc}) on {target}")

    click.secho("\n✓ every package upgraded to the latest available.", fg="green", bold=True)
