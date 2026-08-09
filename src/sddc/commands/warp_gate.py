"""Captive-portal / connectivity gate for ``sddc gb10 warp up``.

Free-tier wgcf WARP has no client-side captive-portal detection (that feature
lives in the Cloudflare Zero-Trust client). Starting the tunnel over a captive
uplink claims the default route and overrides DNS to 1.1.1.1, which the hotel
intercept then blocks, leaving the whole appliance offline. This module is the
gate that prevents that failure mode: it refuses to start WARP unless the
current uplink reports ``connectivity=full``.

Split out of ``warp.py`` to keep that command module under the size ceiling;
the logic and the ``_``-prefixed names are unchanged so the existing tests keep
patching the same symbols (now on this module).
"""

from __future__ import annotations

import subprocess

import click

# Connectivity-gate constants. Mirrors meeting_scribe.wifi_wan: the
# probe URL is NM's stock connectivity check, which captive portals are
# guaranteed to intercept (it's the same URL the OS captive sheet uses).
_CAPTIVE_PROBE_URL = "http://nmcheck.gnome.org/check_network_status.txt"
_CAPTIVE_PROBE_EXPECTED = "NetworkManager is online"
_CAPTIVE_PROBE_TIMEOUT = 6


def _default_route_iface() -> str | None:
    """Return the interface carrying the lowest-metric IPv4 default route.

    Mirrors :func:`meeting_scribe.wifi_wan._default_route_iface` so the
    WARP gate can probe the right iface dynamically. ``None`` when no
    default route exists at all (operator-disconnected box).
    """
    proc = subprocess.run(
        ["ip", "-4", "route", "show", "default"],
        capture_output=True,
        text=True,
        check=False,
    )
    best_iface: str | None = None
    best_metric: int | None = None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if "dev" not in parts:
            continue
        try:
            iface = parts[parts.index("dev") + 1]
        except IndexError:
            continue
        metric: int | None = None
        if "metric" in parts:
            try:
                metric = int(parts[parts.index("metric") + 1])
            except ValueError, IndexError:
                metric = None
        if metric is None:
            metric = 0
        if best_metric is None or metric < best_metric:
            best_metric = metric
            best_iface = iface
    return best_iface


def _probe_upstream(iface: str) -> tuple[str, str | None]:
    """Probe ``iface`` for upstream connectivity. Returns (state, portal_url).

    States:
      ``"full"``    - NM connectivity-check returns the expected body.
      ``"portal"``  - 30x with a Location pointing somewhere else =
                      captive portal interception.
      ``"limited"`` - link up, but probe failed (DNS / TCP / unexpected
                      body).
      ``"none"``    - could not even run curl bound to ``iface``.
    """
    proc = subprocess.run(
        [
            "curl",
            "--interface",
            iface,
            "-m",
            str(_CAPTIVE_PROBE_TIMEOUT),
            "-s",
            "-o",
            "-",
            "-w",
            "\\n%{http_code}\\n%{redirect_url}\\n",
            _CAPTIVE_PROBE_URL,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=_CAPTIVE_PROBE_TIMEOUT + 2,
    )
    if proc.returncode == 6:
        return "limited", None  # DNS failure - classic captive symptom too
    if proc.returncode == 7:
        return "limited", None  # connection refused
    if proc.returncode != 0:
        return "none", None
    lines = (proc.stdout or "").splitlines()
    if len(lines) < 2:
        return "limited", None
    http_code = lines[-2].strip()
    redirect_url = lines[-1].strip()
    body = "\n".join(lines[:-2])
    if http_code == "200" and _CAPTIVE_PROBE_EXPECTED in body:
        return "full", None
    if http_code and http_code[:1] == "3" and redirect_url:
        return "portal", redirect_url
    # 200 to an unexpected body - most captives transparent-proxy instead
    # of redirecting. Treat as portal so we don't pretend we're online.
    if http_code == "200":
        return "portal", None
    return "limited", None


def _assert_uplink_safe_for_warp() -> None:
    """Refuse to start WARP unless the current uplink is `connectivity=full`.

    Free-tier wgcf WARP has no client-side captive-portal detection (the
    feature lives in the Cloudflare Zero-Trust client). Starting the
    tunnel over a captive uplink claims the default route and overrides
    DNS to 1.1.1.1, which the hotel intercept then blocks - leaving the
    whole appliance offline. The gate here is the only thing that
    prevents that failure mode.
    """
    iface = _default_route_iface()
    if iface is None:
        raise click.ClickException(
            "no IPv4 default route - bring an uplink (wired or `meeting-scribe wifi wan up`) before starting WARP."
        )
    state, portal_url = _probe_upstream(iface)
    if state == "full":
        return
    portal_hint = f"\n  Portal URL: {portal_url}" if portal_url else ""
    raise click.ClickException(
        f"refusing to start WARP - uplink iface {iface!r} reports "
        f"connectivity={state!r}.{portal_hint}\n"
        "  Finish the hotel / corporate sign-in from a device on the AP, "
        "wait for `meeting-scribe wifi wan status` to show "
        "`connectivity=full`, then re-run `sddc gb10 warp up`."
    )
