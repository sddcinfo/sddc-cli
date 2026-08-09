"""Cloudflare Access (Zero Trust) manager.

Composes the per-area mixins (apps, identity, net, infrastructure) into one
``AccessManager``. Ported from a sibling CLI and split across modules to respect the
repo's 1000-line ceiling.
"""

from __future__ import annotations

from .access_apps import _AppsMixin
from .access_identity import _IdentityMixin
from .access_infra import _InfraMixin
from .access_net import _NetMixin
from .client import CFClient


class AccessManager(_AppsMixin, _IdentityMixin, _NetMixin, _InfraMixin):
    """Manage Cloudflare Access / Zero Trust resources for one account.

    Usage:
        from sddc.cloudflare import get_client, AccessManager
        mgr = AccessManager(get_client())
        mgr.list_applications()
    """

    def __init__(self, client: CFClient):
        self.client = client
        self.account_id = client.require_account_id()
