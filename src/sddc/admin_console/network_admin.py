"""Grant / revoke NETWORK admin (NAT + SSH) for a client IP.

Proving admin on :4443 (the web-session cookie) should also let that client's IP
reach the WAN (NAT) and SSH, which the meeting-scribe net daemon governs via the
``ms-allowed-admins`` ipset. The daemon exposes loopback-only grant/revoke
endpoints on the same ``:4480`` wan-ops listener the console already proxies to
(loopback = the trust boundary on this single-tenant box, no token).

This is one-way and SEPARATE from the web session: the cookie stays the sole
web-session predicate (TTL / logout / rotation intact). The ipset is only a
NETWORK-access grant, added on authorize and dropped on logout / password
rotation. There is deliberately no ipset -> signed_in bridge.

Every call is best-effort: a grant must never fail a login, and a revoke must
never fail a logout. Failures are logged, not raised.
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_OPS_URL = "http://127.0.0.1:4480"
_TIMEOUT = httpx.Timeout(4.0, connect=2.0)


def _ops_base() -> str:
    # Same override the wan_proxy route honors, so both point at one net daemon.
    return os.environ.get("SDDC_ADMIN_WAN_OPS_URL", _DEFAULT_OPS_URL).rstrip("/")


def _is_routable(ip: str | None) -> bool:
    """Skip loopback / empty: granting network admin to 127.0.0.1 is meaningless
    (it is the proxy hop, not a real AP client) and just noise in the ipset."""
    return bool(ip) and ip not in ("127.0.0.1", "::1")


def grant(ip: str | None) -> bool:
    """Add ``ip`` to the network-admin ipset (NAT + SSH). Best-effort."""
    return _post("grant", ip)


def revoke(ip: str | None) -> bool:
    """Drop ``ip`` from the network-admin ipset. Best-effort."""
    return _post("revoke", ip)


def revoke_all() -> bool:
    """Flush every network-admin grant. Used on password rotation, which
    invalidates every web session, so no IP should keep network admin. Best-effort
    (a net daemon that predates this endpoint just 404s, which is harmless: the
    admin ipset also carries a TTL, so grants self-expire)."""
    url = f"{_ops_base()}/api/admin/network-admin/revoke-all"
    try:
        resp = httpx.post(url, timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        logger.warning("network-admin revoke-all failed: %s", str(exc)[:200])
        return False
    if resp.status_code >= 400:
        logger.warning("network-admin revoke-all returned %s", resp.status_code)
        return False
    return True


def _post(action: str, ip: str | None) -> bool:
    if not _is_routable(ip):
        return False
    url = f"{_ops_base()}/api/admin/network-admin/{action}"
    try:
        resp = httpx.post(url, json={"ip": ip}, timeout=_TIMEOUT)
    except httpx.HTTPError as exc:
        logger.warning("network-admin %s for %s failed: %s", action, ip, str(exc)[:200])
        return False
    if resp.status_code >= 400:
        logger.warning("network-admin %s for %s returned %s", action, ip, resp.status_code)
        return False
    return True
