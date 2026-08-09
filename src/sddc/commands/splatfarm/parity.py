"""sddc splatfarm parity - enforce amd-gaming(home) <-> GB10(gb10) k3s posture parity.

The two GPU boxes MUST run the SAME Helm chart with posture-identical overlays. The
ONLY sanctioned differences are the image arch tag (an arch-matched build of one
Dockerfile) and the host storage layout (the field GB10 has no NAS, so durable is
off and working lives on /data). ANY other divergence between the merged `home` and
`gb10` values is posture drift and FAILS this check.

Run it BEFORE any GB10 deploy work (plan M5.0) so the boxes can't silently diverge
and "identical setup" stay a fact instead of a hope. The diff is over the deep-merged
base+overlay values (what `helm -f` actually applies), so it catches drift introduced
in EITHER the overlay or the base.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click
import yaml

from sddc.commands.splatfarm._core import _chart_dir, _values_file
from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError

# Dotted value paths allowed to differ between the home and gb10 postures. Each is a REAL
# per-box axis (hardware / network role / k3s provider), NOT accidental drift:
#   image.tag      = arch-matched image (sm86-cuda128 vs sm121-cuda13) - the build, not posture.
#   storage.*      = host filesystem layout: amd-gaming has the NAS (durable on /mnt) + /scratch;
#                    the field GB10 has neither (durable off, working on /data).
#   reconcile.*    = the NAS-aggregate mirror CronJob runs only where the NAS exists (home);
#                    the offline field GB10 has no NAS so it's off (follows storage.durable).
#   service.*.type/hostPort = LB-provider axis: amd's k3s has klipper ServiceLB (LoadBalancer
#                    binds the node IP), the GB10's k3s has klipper DISABLED so it must use
#                    ClusterIP + hostPort to bind the AP iface. The *ports* (443/8443) stay
#                    IDENTICAL - only the Service type + the hostPort fallback differ.
#   viewer.sans    = per-node cert SANs: each box's AP IP (10.42.0.1 GB10 / 192.168.42.1 amd)
#                    is a secondary iface not covered by the downward-API status.hostIP.
# rendezvous.*     = network role: home registers to the cloud rendezvous (online); the field
#                    GB10 is offline-by-design so rendezvous is off. Wholly per-box.
SANCTIONED_DIVERGENCES: frozenset[str] = frozenset(
    {
        "image.tag",
        "storage.working.hostPath",
        "storage.durable.enabled",
        "storage.durable.hostPath",
        "viewer.sans",
        "reconcile.enabled",
        "reconcile.host",
        "service.coordinator.type",
        "service.coordinator.hostPort",
        "service.viewer.type",
        "service.viewer.hostPort",
    }
)

# Whole subtrees that are inherently per-box (every leaf under them is host/role-specific).
SANCTIONED_PREFIXES: tuple[str, ...] = (
    "rendezvous.",  # cloud-discovery is the online home path; the field GB10 is offline
)


def _is_sanctioned(key: str) -> bool:
    return key in SANCTIONED_DIVERGENCES or key.startswith(SANCTIONED_PREFIXES)


# Dotted paths ignored entirely (set per-deploy / per-build, never part of the posture).
IGNORED_KEYS: frozenset[str] = frozenset(
    {
        "gitCommitSha",
        "image.digest",
    }
)


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Helm-style merge: overlay onto base, recursing into dicts, replacing scalars/lists."""
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten a nested dict to dotted paths -> scalar/list leaves."""
    flat: dict[str, Any] = {}
    if isinstance(value, dict):
        for k, v in value.items():
            flat.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    else:
        flat[prefix] = value
    return flat


def merged_values(chart: Path, profile: str) -> dict:
    """The deep-merged base + overlay values for a profile (what `helm -f` applies)."""
    base = yaml.safe_load((chart / "values.yaml").read_text()) or {}
    overlay_path = _values_file(profile)  # None only for the 'local' base profile
    if overlay_path is None:
        return base
    overlay = yaml.safe_load(overlay_path.read_text()) or {}
    return _deep_merge(base, overlay)


def compute_parity(home: dict, gb10: dict) -> list[dict]:
    """Diff two merged value trees -> divergences, each tagged sanctioned/violation.

    Pure (no I/O) so it unit-tests on literals. A divergence is a posture VIOLATION
    unless its dotted key is in SANCTIONED_DIVERGENCES; IGNORED_KEYS are skipped."""
    fh, fg = _flatten(home), _flatten(gb10)
    out: list[dict] = []
    for key in sorted(set(fh) | set(fg)):
        if key in IGNORED_KEYS:
            continue
        hv = fh.get(key, "<absent>")
        gv = fg.get(key, "<absent>")
        if hv != gv:
            out.append(
                {
                    "key": key,
                    "home": hv,
                    "gb10": gv,
                    "sanctioned": _is_sanctioned(key),
                }
            )
    return out


@splatfarm.command()
@click.option("--quiet", is_flag=True, help="Print only the verdict line.")
def parity(quiet: bool) -> None:
    """Verify the home (amd-gaming) and gb10 overlays are posture-identical.

    FAILS (exit 1) on any divergence beyond the sanctioned arch-tag + host-storage
    axes, so the two GPU boxes can't silently drift. Plan M5.0 - run before GB10
    deploy work."""
    chart = _chart_dir()
    home = merged_values(chart, "home")
    gb10 = merged_values(chart, "gb10")
    diffs = compute_parity(home, gb10)
    sanctioned = [d for d in diffs if d["sanctioned"]]
    violations = [d for d in diffs if not d["sanctioned"]]

    if not quiet:
        click.echo("splatfarm k3s parity - home (amd-gaming) vs gb10\n")
        click.echo(f"Sanctioned differences ({len(sanctioned)} - arch tag + host storage):")
        for d in sanctioned:
            click.echo(f"  ✓ {d['key']:32s} home={d['home']!r}  gb10={d['gb10']!r}")
        if violations:
            click.echo("\nPOSTURE DRIFT (these must match):")
            for d in violations:
                click.secho(
                    f"  ✗ {d['key']:32s} home={d['home']!r}  gb10={d['gb10']!r}",
                    fg="red",
                )
        click.echo("")

    if violations:
        raise SddcError(
            f"k3s parity FAILED: {len(violations)} posture divergence(s) between home "
            "and gb10 beyond the sanctioned arch-tag/host-storage axes. Reconcile the "
            "overlays so the two GPU boxes deploy identically."
        )
    click.secho(
        f"✓ parity OK - {len(sanctioned)} sanctioned difference(s), 0 drift",
        fg="green",
        bold=True,
    )
