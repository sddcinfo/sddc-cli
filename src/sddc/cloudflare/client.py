"""Dual-auth Cloudflare SDK client (API token preferred, Global API Key fallback).

Ported from a sibling CLI and adapted to sddc-cli's credential model: values come
from the process environment (which `.envrc` / `creds.load_credentials_to_env`
populate from the age store), not from a keyring.

Auth selection:
- If ``CLOUDFLARE_API_TOKEN`` is set, use Bearer-token auth (scoped token, preferred).
- Else fall back to the Global API Key pair (``CLOUDFLARE_API_KEY`` +
  ``CLOUDFLARE_EMAIL``). The supplied key may be a ``cfk_``-style value; it is
  still passed as the Global API Key (X-Auth-Key/X-Auth-Email), matching how the
  existing ``sddc cloudflare`` commands authenticate.
"""

from __future__ import annotations

import os
import warnings
from functools import cached_property
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudflare import Cloudflare

# Suppress the Pydantic V1 compatibility warning the cloudflare SDK emits.
warnings.filterwarnings(
    "ignore",
    message="Core Pydantic V1 functionality isn't compatible with Python 3.14",
    category=UserWarning,
)


class CloudflareError(Exception):
    """Cloudflare API / configuration error."""


class CFClient:
    """Authenticated Cloudflare SDK wrapper used by the tunnel + access managers."""

    def __init__(
        self,
        account_id: str | None = None,
        api_token: str | None = None,
        api_key: str | None = None,
        api_email: str | None = None,
        force_global_key: bool = False,
    ):
        self.account_id = account_id or os.environ.get("CLOUDFLARE_ACCOUNT_ID")
        # force_global_key ignores any scoped token (used by `token mint-support`,
        # which must authenticate with the Global key even when a token exists).
        self._api_token = None if force_global_key else (api_token or os.environ.get("CLOUDFLARE_API_TOKEN"))
        self._api_key = api_key or os.environ.get("CLOUDFLARE_API_KEY")
        self._api_email = api_email or os.environ.get("CLOUDFLARE_EMAIL")
        self._zone_cache: dict[str, str] = {}

        if not self._api_token and not (self._api_key and self._api_email):
            raise CloudflareError(
                "No Cloudflare credentials. Set CLOUDFLARE_API_TOKEN, or "
                "CLOUDFLARE_API_KEY + CLOUDFLARE_EMAIL (run 'sddc creds set')."
            )

    @property
    def is_global_api_key(self) -> bool:
        """True when authenticating with the Global API Key (no scoped token)."""
        return not self._api_token

    @property
    def auth_method(self) -> str:
        return "Global API Key" if self.is_global_api_key else "API Token"

    @cached_property
    def sdk(self) -> Cloudflare:
        """Build the SDK client, shielding it from ambient env auto-pickup."""
        # Deferred: importing the Cloudflare SDK is ~83ms (pydantic V1 compat),
        # paid only when an actual CF call builds the client, never at CLI import.
        from cloudflare import Cloudflare

        saved_env = {}
        for var in ("CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL", "CLOUDFLARE_API_TOKEN"):
            if var in os.environ:
                saved_env[var] = os.environ.pop(var)
        try:
            if self._api_token:
                return Cloudflare(api_token=self._api_token)
            return Cloudflare(api_key=self._api_key, api_email=self._api_email)
        finally:
            for var, value in saved_env.items():
                os.environ[var] = value

    def get_auth_headers(self) -> dict[str, str]:
        """Headers for raw httpx calls that bypass the SDK."""
        if self._api_token:
            return {"Authorization": f"Bearer {self._api_token}"}
        return {
            "X-Auth-Key": self._api_key or "",
            "X-Auth-Email": self._api_email or "",
        }

    def require_account_id(self) -> str:
        if not self.account_id:
            raise CloudflareError("CLOUDFLARE_ACCOUNT_ID not set (run 'sddc creds set').")
        return self.account_id

    def get_zone_id(self, zone_name: str) -> str:
        if zone_name in self._zone_cache:
            return self._zone_cache[zone_name]
        zones = list(self.sdk.zones.list(name=zone_name))
        if not zones:
            raise CloudflareError(f"Zone not found: {zone_name}")
        zid = zones[0].id
        if not zid:
            raise CloudflareError(f"Zone has no id: {zone_name}")
        self._zone_cache[zone_name] = zid
        return zid

    def verify(self) -> bool:
        """Cheap credential check (lists one zone)."""
        try:
            list(self.sdk.zones.list(per_page=1))
            return True
        except Exception:
            return False


_client: CFClient | None = None


def get_client() -> CFClient:
    """Process-wide CFClient singleton for CLI commands."""
    global _client
    if _client is None:
        _client = CFClient()
    return _client


def reset_client() -> None:
    """Drop the singleton (tests)."""
    global _client
    _client = None
