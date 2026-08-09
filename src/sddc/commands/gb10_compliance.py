"""sddc gb10 compliance - is this GB10 at the firmware + apt baseline?

A single machine-readable verdict aggregating the two baseline surfaces:
  * host firmware (fwupd/LVFS pending upgrades - see ``gb10 firmware``)
  * Debian packages (drift below the committed baseline - see ``gb10 apt``)

Runs locally on the appliance by default (``--remote`` to inspect another GB10).
Designed to be consumed by meeting-scribe's pre-demo health gate, which raises
an operator-visible WARN when the baseline isn't met, so the ``--json`` output
is the contract:

    {
      "ok": false,
      "checked_at": "...",
      "firmware": {"ok": true,  "pending": 0, "items": []},
      "apt":      {"ok": false, "below": 12, "missing": 3,
                   "baseline_from": "example-gb10", "below_sample": [...]}
    }

Exit code: 0 = at baseline, 3 = drift detected, 1 = error. ``--json`` always
prints the verdict to stdout regardless of exit code so callers can parse it.
"""

from __future__ import annotations

import datetime
import json as _json

import click

from sddc.commands.gb10 import _connection_options, _target_desc, gb10
from sddc.commands.gb10_apt import _below_baseline, _installed_map, _load_baseline
from sddc.commands.gb10_firmware import _get_upgrades_json
from sddc.output import SddcError

_EXIT_DRIFT = 3


def _firmware_state(host, user, key) -> dict:
    """{ok, pending, items[]} from fwupd get-upgrades (no metadata refresh)."""
    _, devices = _get_upgrades_json(host, user, key)
    items = []
    for dev in devices:
        for rel in dev.get("Releases", []) or []:
            items.append(f"{dev.get('Name', '?')}: {dev.get('Version', '?')} → {rel.get('Version', '?')}")
    return {"ok": not devices, "pending": len(items), "items": items}


def _apt_state(host, user, key) -> dict:
    """{ok, below, missing, baseline_from, below_sample[]} vs the committed baseline."""
    data = _load_baseline()
    base_pkgs: dict[str, str] = data.get("packages", {})
    installed = _installed_map(host, user, key)
    missing: list[str] = []
    candidates: list[tuple[str, str, str]] = []
    for name, bver in base_pkgs.items():
        tver = installed.get(name)
        if tver is None:
            missing.append(name)
        elif tver != bver:
            candidates.append((name, tver, bver))
    below = sorted(_below_baseline(host, user, key, candidates))
    return {
        "ok": not below,
        "below": len(below),
        "missing": len(missing),
        "baseline_from": data.get("captured_from", "?"),
        "baseline_at": data.get("captured_at", "?"),
        "below_sample": below[:20],
    }


@gb10.command("compliance")
@_connection_options
@click.option(
    "--json", "as_json", is_flag=True, help="Emit the machine-readable verdict (the meeting-scribe contract)."
)
@click.option("--skip-apt", is_flag=True, help="Only check firmware (skip the apt baseline comparison).")
@click.option("--skip-firmware", is_flag=True, help="Only check the apt baseline (skip the fwupd query).")
def compliance(host, user, key, as_json, skip_apt, skip_firmware) -> None:
    """Report whether this GB10 meets the firmware + apt baseline minimum.

    Exit 0 = at baseline, 3 = drift detected, 1 = error.
    """
    verdict: dict = {
        "checked_at": datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat(),
        "target": _target_desc(host, user),
    }
    try:
        if not skip_firmware:
            verdict["firmware"] = _firmware_state(host, user, key)
        if not skip_apt:
            verdict["apt"] = _apt_state(host, user, key)
    except SddcError as e:
        if as_json:
            verdict["error"] = str(e)
            click.echo(_json.dumps(verdict))
            raise SystemExit(1) from e
        raise

    sub = [v for v in (verdict.get("firmware"), verdict.get("apt")) if v is not None]
    verdict["ok"] = all(s["ok"] for s in sub)

    if as_json:
        click.echo(_json.dumps(verdict))
        raise SystemExit(0 if verdict["ok"] else _EXIT_DRIFT)

    # Human-readable.
    click.secho(f"GB10 baseline compliance ({verdict['target']})", bold=True)
    fw = verdict.get("firmware")
    if fw is not None:
        tag = click.style("OK", fg="green") if fw["ok"] else click.style(f"{fw['pending']} pending", fg="yellow")
        click.echo(f"  firmware: {tag}")
        for it in fw["items"]:
            click.echo(f"     • {it}")
    apt = verdict.get("apt")
    if apt is not None:
        if apt["ok"]:
            tag = click.style("OK", fg="green")
        else:
            tag = click.style(f"{apt['below']} below baseline", fg="yellow")
        click.echo(f"  apt:      {tag}  (baseline {apt['baseline_from']}, {apt['missing']} missing)")
        for name in apt["below_sample"]:
            click.echo(f"     • {name}")
        if apt["below"] > len(apt["below_sample"]):
            click.echo(f"     … and {apt['below'] - len(apt['below_sample'])} more")

    if verdict["ok"]:
        click.secho("\n✓ at baseline.", fg="green", bold=True)
    else:
        click.secho(
            "\n✗ baseline drift - run `sddc gb10 firmware apply` / `sddc gb10 apt ensure --apply`.", fg="yellow"
        )
        raise SystemExit(_EXIT_DRIFT)
