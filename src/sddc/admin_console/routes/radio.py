"""Radio-ownership route (native): which AP profile owns the single MT7925 radio.

One radio serves either the standard appliance hotspot (the fixed
``Dell Meeting <pin>`` profile: coder, aidp, dedicated, imagegen) or the
splatfarm field AP (splat mode only). The claim marker is the same tmpfs file
the scribe/splat units condition on, so the console renders the truth the
services act on. The expected scribe SSID is derived from the Service Tag
convention (fixed, never operator-editable), so the cards can name the right
profile even while the net daemon is intentionally down (splat mode).
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

RADIO_CLAIM = Path("/run/splatfarm/radio-claimed")
_SSID_BASE = "Dell Meeting"


def scribe_ssid() -> str:
    from sddc.tools.appliance_identity import express_pin

    try:
        return f"{_SSID_BASE} {express_pin()}"
    except Exception:
        # Off-box / unreadable tag: the base name still tells the operator
        # which profile family serves; never a 500 for a display string.
        return _SSID_BASE


def splat_owns_radio() -> bool:
    """True while the splat field AP holds the radio (tmpfs claim marker)."""
    return RADIO_CLAIM.exists()


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/radio")
    async def _radio(request: Request, _s=Depends(require)) -> JSONResponse:
        owner = "splat" if splat_owns_radio() else "scribe"
        return JSONResponse({"owner": owner, "scribe_ssid": scribe_ssid()})
