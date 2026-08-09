"""sddc splatfarm field-status [--json] - one aggregated view of the field setup.

Backs the `:4443` admin console "Splat Field" card: a single call that rolls up
the whole autonomous field stack so the operator sees, at a glance, whether the
GB10 is ready for a phone to capture against:

  * mode      - is splat the active GPU mode (vs coding/imagegen/scribe)
  * ap        - the dedicated splatfarm-field AP state / band / clients
  * mdns      - the host Bonjour advertiser + the coordinator fingerprint it serves
  * pod       - splatfarm pod up + coordinator reachable
  * viewer    - the tokenized viewer link on :443 (when the secret exists)

``--json`` emits the structured object the admin card consumes (with a top-level
``state`` pill: ok / warn / error). Plain output is a human summary for the CLI.
"""

from __future__ import annotations

import json as _json

import click

from sddc.commands.splatfarm._group import splatfarm

_AP_IP = "10.42.0.1"
_VIEWER_PORT = 443


def _collect() -> dict:
    """Build the aggregated field-status object. Resilient: any sub-probe failure
    degrades that section rather than failing the whole card."""
    from sddc.commands.k3s import mode as mode_mod
    from sddc.commands.splatfarm import ap as ap_mod
    from sddc.commands.splatfarm import mdns as mdns_mod
    from sddc.commands.splatfarm._core import SPLATFARM_NAMESPACE, SPLATFARM_RELEASE, viewer_tokens

    out: dict = {}

    # --- mode -------------------------------------------------------------------
    try:
        active = mode_mod._active_mode()
        out["mode"] = {"active": active, "splat_active": active == "splat"}
    except Exception as e:  # pragma: no cover - defensive
        out["mode"] = {"error": str(e)[:120]}

    # --- ap (hostapd backend) ---------------------------------------------------
    if ap_mod.ap_managed_here():
        s = ap_mod.field_ap_status()
        active = s.get("active") == "yes"
        out["ap"] = {
            "managed": True,
            # keep "state" stable for the rollup/admin card ("activated" when the BSS is ENABLED)
            "state": "activated" if active else "inactive",
            "active": active,
            "ssid": s.get("ssid"),
            "band": s.get("band"),
            "channel": s.get("channel"),
            "security": s.get("security"),
            # security posture flag so the admin card can warn on the DEGRADED 5GHz-open fallback
            "degraded": "fallback" in (s.get("security") or ""),
            "scribe_state": ap_mod._con_state(ap_mod.SCRIBE_AP_CON),
            "clients": ap_mod._connected_clients(),
        }
    else:
        out["ap"] = {"managed": False}

    # --- mdns -------------------------------------------------------------------
    try:
        fp = mdns_mod.coordinator_fingerprint()
        out["mdns"] = {"unit_active": mdns_mod._unit_active(), "fingerprint": fp}
    except Exception as e:  # pragma: no cover - defensive
        out["mdns"] = {"error": str(e)[:120]}

    # --- pod / coordinator ------------------------------------------------------
    try:
        replicas = mode_mod._running_replicas(SPLATFARM_RELEASE, SPLATFARM_NAMESPACE)
        out["pod"] = {"running": replicas > 0, "ready_replicas": replicas}
    except Exception as e:  # pragma: no cover - defensive
        out["pod"] = {"error": str(e)[:120]}

    # --- viewer -----------------------------------------------------------------
    try:
        toks = viewer_tokens()
        if toks:
            out["viewer"] = {"url": f"https://{_AP_IP}:{_VIEWER_PORT}/?t={toks[0]}"}
        else:
            out["viewer"] = {"url": None}
    except Exception as e:  # pragma: no cover - defensive
        out["viewer"] = {"error": str(e)[:120]}

    out["pairing_host"] = _AP_IP
    out["state"] = _rollup(out)
    return out


def _rollup(out: dict) -> str:
    """Top-level pill: ok when fully field-ready, idle when splat is deliberately
    off (the normal coder / meeting-scribe mode, NOT a warning), warn on a
    partial / inconsistent posture, error on a probe failure."""
    ap = out.get("ap", {})
    pod = out.get("pod", {})
    mode = out.get("mode", {})
    if "error" in ap or "error" in pod:
        return "error"
    ap_up = bool(ap.get("managed") and ap.get("state") == "activated")
    pod_up = bool(pod.get("running"))
    splat = bool(mode.get("splat_active"))
    if splat and ap_up and pod_up:
        return "ok"
    # Nothing splat-related is running and we are not in splat mode: this is the
    # normal idle state (coder / meeting-scribe mode), not a problem to flag. This
    # is the fix for the panel reading alarmingly "warn" while in coder mode.
    if not splat and not ap_up and not pod_up:
        return "idle"
    # Otherwise the posture is half-up (splat on but AP/pod down, or AP/pod up
    # outside splat mode) - a genuine inconsistency worth a warn.
    return "warn"


@splatfarm.command("field-status")
@click.option("--json", "as_json", is_flag=True, help="Emit the structured object the admin card consumes.")
def field_status(as_json: bool) -> None:
    """Aggregated status of the autonomous field stack (mode/AP/mDNS/pod/viewer)."""
    data = _collect()
    if as_json:
        click.echo(_json.dumps(data))
        return
    ap = data.get("ap", {})
    mode = data.get("mode", {})
    pod = data.get("pod", {})
    mdns = data.get("mdns", {})
    click.secho(f"Splat field: {data['state'].upper()}", bold=True)
    # mode["active"] is the active-mode NAME (a string like "coder"), not a list:
    # do NOT ", ".join() it or "coder" renders char-by-char as "c, o, d, e, r".
    click.echo(
        f"  mode:    {'splat ACTIVE' if mode.get('splat_active') else 'splat NOT active'} "
        f"(active: {mode.get('active') or 'none'})"
    )
    if ap.get("managed"):
        click.echo(
            f"  AP:      {ap.get('ssid')} · {ap.get('band')}/{ap.get('channel')} · "
            f"{ap.get('security')} · {ap.get('state')} · clients={len(ap.get('clients', []))}"
        )
        if ap.get("degraded"):
            click.secho("           DEGRADED: running 5GHz-open fallback (wanted 6GHz OWE).", fg="yellow")
    else:
        click.echo("  AP:      not managed on this box")
    click.echo(f"  pod:     {'running' if pod.get('running') else 'stopped'}")
    fp = mdns.get("fingerprint")
    click.echo(
        f"  mDNS:    {'advertising' if mdns.get('unit_active') else 'off'} · fp={fp[:12] + '…' if fp else 'n/a'}"
    )
    v = data.get("viewer", {}).get("url")
    if v:
        click.echo(f"  viewer:  {v}")
