"""GB10 mode/port coherence: the one place that knows the port-ownership
contract and judges whether the live box matches it.

The contract (also in CLAUDE.md):

  :4443  the ``sddc gb10 admin`` console - ALWAYS, in every mode (the invariant).
  :443   the active mode's primary web UI: ``meeting-scribe.service`` in app
         modes (coder / dedicated / imagegen); the splatfarm viewer in splat mode.
  :80    the captive of whichever subsystem owns the shared MT7925 radio:
         exactly one of {meeting-scribe-net, splatfarm-captive}, never both.

Radio ownership is signalled by ``/run/splatfarm/radio-claimed`` (splatfarm sets
it while it holds the radio; meeting-scribe stands down then). The whole point is
that a correct splat-mode box - meeting-scribe units intentionally inactive,
splatfarm on :80 / :443 - reads as COHERENT here instead of looking broken.

``evaluate`` is pure (no I/O) so it unit-tests on literal signals; ``gather``
collects the live signals for the ``gb10 doctor`` command.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import asdict, dataclass

RADIO_CLAIM_FLAG = "/run/splatfarm/radio-claimed"
_MS_USER = "delladmin"  # the meeting-scribe units are delladmin --user units
# `sddc gb10 dev` writes this when its overlay is active; while present the
# editable mise-global tools (the :4443 console, CLI wrappers) run from
# /data/repos-dev, so a deploy to /data/repos does NOT reach them.
DEV_OVERLAY_MARKER = "/data/repos-dev/.active.json"


@dataclass
class Signals:
    radio_claimed: bool
    admin_surface: str | None  # :4443 /healthz "surface" field
    ms_main_active: bool  # meeting-scribe.service (:443 app UI)
    ms_net_active: bool  # meeting-scribe-net.service (:80 captive + AP)
    splat_captive_active: bool  # splatfarm-captive.service (:80 captive)
    splat_ap_active: bool  # splatfarm-field-ap.service (hostapd)
    dev_overlay: str | None = None  # `sddc gb10 dev` overlay summary if active, else None


@dataclass
class Issue:
    key: str
    detail: str
    fix: str


def evaluate(s: Signals) -> dict:
    """Judge the signals against the contract. Pure: no I/O, no clock."""
    issues: list[Issue] = []

    # Invariant: the :4443 admin console answers in EVERY mode.
    if s.admin_surface != "gb10-admin":
        issues.append(
            Issue(
                "admin-4443-down",
                ":4443 admin console is not answering (it must be up in every mode)",
                "sddc gb10 admin up",
            )
        )

    if s.radio_claimed:
        mode = "splat"
        # splatfarm owns the radio: it owns :80 (captive) and :443 (splat viewer);
        # meeting-scribe must be fully stood down.
        if s.ms_main_active:
            issues.append(
                Issue(
                    "scribe-main-in-splat",
                    "meeting-scribe.service is active while splatfarm owns the radio; "
                    ":443 must be the splat viewer, not meeting-scribe",
                    "sddc k3s mode coder   (or stop meeting-scribe.service)",
                )
            )
        if s.ms_net_active:
            issues.append(
                Issue(
                    "scribe-net-in-splat",
                    "meeting-scribe-net.service is active while splatfarm owns the radio; "
                    ":80 must be splatfarm-captive (this is the EADDRINUSE crash-loop)",
                    "sddc k3s mode coder   (or stop meeting-scribe-net.service)",
                )
            )
        if s.splat_ap_active and not s.splat_captive_active:
            issues.append(
                Issue(
                    "splat-captive-missing",
                    "splatfarm field AP is up but its captive :80 responder is down",
                    "sddc splatfarm captive up",
                )
            )
    else:
        mode = "meeting-scribe"
        # meeting-scribe owns the radio: splatfarm must not be squatting it.
        if s.splat_ap_active or s.splat_captive_active:
            issues.append(
                Issue(
                    "splat-running-outside-splat",
                    "splatfarm AP/captive is running but the radio is not claimed; it "
                    "squats :80 / the radio and blocks meeting-scribe's net daemon",
                    "sddc k3s mode splat   (or stop splatfarm-field-ap + splatfarm-captive)",
                )
            )

    # Advisory warnings: real but not a contract violation, so they do NOT flip
    # `coherent` (doctor exits 0). A dev overlay is an intentional state worth
    # surfacing because deploys to /data/repos silently miss the overlaid tools.
    warnings: list[Issue] = []
    if s.dev_overlay:
        warnings.append(
            Issue(
                "dev-overlay-active",
                f"the `sddc gb10 dev` overlay is active ({s.dev_overlay}); editable "
                "mise-global tools (e.g. the :4443 console) run from /data/repos-dev, not the "
                "published /data/repos, so a deploy to /data/repos will not reach them",
                "sddc gb10 dev restore   (exit the overlay), or `sddc gb10 dev deploy` to refresh it",
            )
        )

    return {"mode": mode, "coherent": not issues, "issues": issues, "warnings": warnings}


def _sys_unit_active(unit: str) -> bool:
    """``systemctl is-active`` for a system unit (best-effort, never raises)."""
    try:
        r = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return r.stdout.strip() == "active"


def _user_unit_active(unit: str) -> bool:
    """``systemctl is-active`` for a delladmin --user unit (best-effort)."""
    try:
        r = subprocess.run(
            ["sudo", "systemctl", "--user", "-M", f"{_MS_USER}@.host", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return r.stdout.strip() == "active"


def _dev_overlay_summary() -> str | None:
    """Short summary of the active ``sddc gb10 dev`` overlay, or None if inactive.

    Best-effort: a missing or unreadable marker reads as "no overlay" (None).
    """
    try:
        raw = open(DEV_OVERLAY_MARKER, encoding="utf-8").read()
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError, ValueError:
        data = {}
    if not isinstance(data, dict):
        return None
    stacks = data.get("stacks") or []
    when = data.get("deployed_at", "unknown")
    return f"stacks: {', '.join(stacks) if stacks else 'unknown'}, deployed {when}"


def gather() -> Signals:
    """Collect the live coherence signals from the running box."""
    from sddc.commands.gb10_admin import _probe_surface

    return Signals(
        radio_claimed=os.path.exists(RADIO_CLAIM_FLAG),
        admin_surface=_probe_surface("https://127.0.0.1:4443/healthz"),
        ms_main_active=_user_unit_active("meeting-scribe.service"),
        ms_net_active=_user_unit_active("meeting-scribe-net.service"),
        splat_captive_active=_sys_unit_active("splatfarm-captive.service"),
        splat_ap_active=_sys_unit_active("splatfarm-field-ap.service"),
        dev_overlay=_dev_overlay_summary(),
    )


def as_dict(s: Signals, verdict: dict) -> dict:
    """JSON-friendly merge of signals + verdict for ``gb10 doctor --json``."""
    return {
        "mode": verdict["mode"],
        "coherent": verdict["coherent"],
        "signals": asdict(s),
        "issues": [asdict(i) for i in verdict["issues"]],
        "warnings": [asdict(w) for w in verdict.get("warnings", [])],
    }
