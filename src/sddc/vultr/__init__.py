"""Vultr API access for the sddcinfo estate.

Ported from the Mac fleet CLI's `infra/vultr` rather than rewritten, because that code
already knows the things this API does not document: which fields the instance
endpoints actually return, that reinstall keeps the address, and that OS ids
drift so a template must name an OS rather than pin its number.

What is deliberately not carried over is the VPC surface. The sddcinfo estate
has one standalone node with no private network, and an unused abstraction is a
thing to keep working for no reason.
"""

from .accounts import (
    VultrAccountError,
    default_account,
    list_accounts,
    resolve_api_key,
)
from .client import (
    SnapshotNotRestorable,
    VultrClient,
    VultrError,
    get_client,
)

__all__ = [
    "SnapshotNotRestorable",
    "VultrAccountError",
    "VultrClient",
    "VultrError",
    "default_account",
    "get_client",
    "list_accounts",
    "resolve_api_key",
]
