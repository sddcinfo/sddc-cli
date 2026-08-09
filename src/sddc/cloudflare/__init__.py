"""Cloudflare integration for sddc-cli.

Two layers live here:
- Legacy (Global API Key, sddc.info DNS/Turnstile/Workers): ``CloudflareClient``
  + ``get_cloudflare_client``, used by ``sddc cloudflare`` and ``sddc website``.
- Zero Trust (ported from a sibling CLI): ``CFClient`` (dual auth) plus
  ``TunnelManager`` and ``AccessManager`` for tunnels, Access apps/policies,
  service tokens, groups, identity providers, WARP routing, and Access for
  Infrastructure (targets, SSH gateway CA, serial-number posture).
"""

# `_legacy` provides the back-compat re-exports (`from sddc.cloudflare import ...`).
from ._legacy import CloudflareClient, get_cloudflare_client
from .access import AccessManager
from .client import CFClient, CloudflareError, get_client, reset_client
from .tunnel import TunnelManager, get_tunnel_manager

__all__ = [
    "AccessManager",
    "CFClient",
    "CloudflareClient",
    "CloudflareError",
    "TunnelManager",
    "get_client",
    "get_cloudflare_client",
    "get_tunnel_manager",
    "reset_client",
]
