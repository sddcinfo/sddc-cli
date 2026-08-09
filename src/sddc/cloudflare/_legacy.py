"""Legacy sddc.info Cloudflare client (Global API Key, DNS/Turnstile/Workers).

This is the original ``sddc.cloudflare`` module, preserved verbatim except that
it now shares the package's ``CloudflareError``. New code should prefer
``CFClient`` + ``AccessManager`` + ``TunnelManager``; this stays for the existing
``sddc cloudflare`` dns/turnstile/workers commands and ``sddc website deploy``.
"""

from __future__ import annotations

import os
import warnings
from functools import cached_property
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudflare import Cloudflare

warnings.filterwarnings(
    "ignore",
    message="Core Pydantic V1 functionality isn't compatible with Python 3.14",
    category=UserWarning,
)

from .client import CloudflareError


class CloudflareClient:
    """Cloudflare API client for sddc.info (Global API Key auth)."""

    def __init__(self, email: str, api_key: str, account_id: str, domain: str | None = None):
        self.email = email
        self.api_key = api_key
        self.account_id = account_id
        self.domain: str = domain or self._load_domain()
        self._zone_id: str | None = None

    @staticmethod
    def _load_domain():
        try:
            from sddc.config import load_cluster_config

            config = load_cluster_config()
            return config.get("cluster", {}).get("domain", "sddc.info")
        except Exception:
            return "sddc.info"

    @cached_property
    def sdk(self) -> Cloudflare:
        # Deferred: importing the Cloudflare SDK is ~83ms (pydantic V1 compat),
        # paid only when an actual CF call builds the client, never at CLI import.
        from cloudflare import Cloudflare

        saved_env = {}
        for var in ("CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL", "CLOUDFLARE_API_TOKEN"):
            if var in os.environ:
                saved_env[var] = os.environ.pop(var)
        try:
            return Cloudflare(api_key=self.api_key, api_email=self.email)
        finally:
            for var, value in saved_env.items():
                os.environ[var] = value

    @property
    def zone_id(self) -> str:
        if self._zone_id is None:
            zones = list(self.sdk.zones.list(name=self.domain))
            if not zones:
                raise CloudflareError(f"Zone not found: {self.domain}")
            zid = zones[0].id
            if not zid:
                raise CloudflareError(f"Zone has no id: {self.domain}")
            self._zone_id = zid
        return self._zone_id

    def verify(self) -> dict:
        try:
            result = self.sdk.user.get()
            return {
                "email": getattr(result, "email", str(result)),
                "id": getattr(result, "id", ""),
            }
        except Exception as e:
            raise CloudflareError(f"Credential verification failed: {e}")

    def get_zone_info(self) -> dict:
        try:
            zone = self.sdk.zones.get(zone_id=self.zone_id)
            return {
                "id": getattr(zone, "id", ""),
                "name": getattr(zone, "name", ""),
                "status": getattr(zone, "status", ""),
                "name_servers": getattr(zone, "name_servers", []),
                "plan": getattr(getattr(zone, "plan", None), "name", "unknown"),
            }
        except Exception as e:
            raise CloudflareError(f"Failed to get zone info: {e}")

    def list_dns_records(self, type=None, name=None) -> list:
        try:
            kwargs = {}
            if type:
                kwargs["type"] = type
            if name:
                kwargs["name"] = name
            records = list(self.sdk.dns.records.list(zone_id=self.zone_id, **kwargs))
            return [
                {
                    "id": getattr(r, "id", ""),
                    "type": getattr(r, "type", ""),
                    "name": getattr(r, "name", ""),
                    "content": getattr(r, "content", ""),
                    "proxied": getattr(r, "proxied", False),
                    "ttl": getattr(r, "ttl", 0),
                }
                for r in records
            ]
        except Exception as e:
            raise CloudflareError(f"Failed to list DNS records: {e}")

    def create_dns_record(self, type: str, name: str, content: str, proxied: bool = True, ttl: int = 1) -> dict:
        try:
            r = self.sdk.dns.records.create(  # type: ignore[call-overload]
                zone_id=self.zone_id,
                type=type,
                name=name,
                content=content,
                proxied=proxied,
                ttl=ttl,
            )
            return {
                "id": getattr(r, "id", ""),
                "type": getattr(r, "type", ""),
                "name": getattr(r, "name", ""),
                "content": getattr(r, "content", ""),
                "proxied": getattr(r, "proxied", False),
                "ttl": getattr(r, "ttl", 0),
            }
        except Exception as e:
            raise CloudflareError(f"Failed to create DNS record: {e}")

    def update_dns_record(self, record_id: str, **kwargs) -> dict:
        try:
            r = self.sdk.dns.records.update(dns_record_id=record_id, zone_id=self.zone_id, **kwargs)
            return {
                "id": getattr(r, "id", ""),
                "type": getattr(r, "type", ""),
                "name": getattr(r, "name", ""),
                "content": getattr(r, "content", ""),
                "proxied": getattr(r, "proxied", False),
                "ttl": getattr(r, "ttl", 0),
            }
        except Exception as e:
            raise CloudflareError(f"Failed to update DNS record: {e}")

    def delete_dns_record(self, record_id: str) -> dict:
        try:
            self.sdk.dns.records.delete(dns_record_id=record_id, zone_id=self.zone_id)
            return {"deleted": record_id}
        except Exception as e:
            raise CloudflareError(f"Failed to delete DNS record: {e}")

    # ── Turnstile ─────────────────────────────────────────────────────────

    def list_turnstile_widgets(self) -> list:
        try:
            widgets = list(self.sdk.turnstile.widgets.list(account_id=self.account_id))
            return [
                {
                    "sitekey": getattr(w, "sitekey", ""),
                    "name": getattr(w, "name", ""),
                    "mode": getattr(w, "mode", ""),
                    "domains": getattr(w, "domains", []),
                    "created_on": str(getattr(w, "created_on", "")),
                    "modified_on": str(getattr(w, "modified_on", "")),
                }
                for w in widgets
            ]
        except Exception as e:
            raise CloudflareError(f"Failed to list Turnstile widgets: {e}")

    def create_turnstile_widget(self, name: str, domains: list[str], mode: str = "managed") -> dict:
        try:
            w = self.sdk.turnstile.widgets.create(
                account_id=self.account_id,
                name=name,
                domains=domains,
                mode=mode,  # type: ignore[arg-type]
            )
            return {
                "sitekey": getattr(w, "sitekey", ""),
                "secret": getattr(w, "secret", ""),
                "name": getattr(w, "name", ""),
                "mode": getattr(w, "mode", ""),
                "domains": getattr(w, "domains", []),
            }
        except Exception as e:
            raise CloudflareError(f"Failed to create Turnstile widget: {e}")

    def get_turnstile_widget(self, sitekey: str) -> dict:
        try:
            w = self.sdk.turnstile.widgets.get(sitekey=sitekey, account_id=self.account_id)
            return {
                "sitekey": getattr(w, "sitekey", ""),
                "name": getattr(w, "name", ""),
                "mode": getattr(w, "mode", ""),
                "domains": getattr(w, "domains", []),
                "created_on": str(getattr(w, "created_on", "")),
                "modified_on": str(getattr(w, "modified_on", "")),
            }
        except Exception as e:
            raise CloudflareError(f"Failed to get Turnstile widget: {e}")

    def rotate_turnstile_secret(self, sitekey: str, invalidate_immediately: bool = True) -> dict:
        try:
            w = self.sdk.turnstile.widgets.rotate_secret(
                sitekey=sitekey,
                account_id=self.account_id,
                invalidate_immediately=invalidate_immediately,
            )
            return {
                "sitekey": getattr(w, "sitekey", ""),
                "secret": getattr(w, "secret", ""),
                "name": getattr(w, "name", ""),
            }
        except Exception as e:
            raise CloudflareError(f"Failed to rotate Turnstile secret: {e}")

    def delete_turnstile_widget(self, sitekey: str) -> dict:
        try:
            self.sdk.turnstile.widgets.delete(sitekey=sitekey, account_id=self.account_id)
            return {"deleted": sitekey}
        except Exception as e:
            raise CloudflareError(f"Failed to delete Turnstile widget: {e}")

    # ── Workers ───────────────────────────────────────────────────────────

    def list_workers(self) -> list:
        try:
            workers = list(self.sdk.workers.scripts.list(account_id=self.account_id))
            return [
                {
                    "id": getattr(w, "id", ""),
                    "created_on": str(getattr(w, "created_on", "")),
                    "modified_on": str(getattr(w, "modified_on", "")),
                }
                for w in workers
            ]
        except Exception as e:
            raise CloudflareError(f"Failed to list workers: {e}")


def get_cloudflare_client() -> CloudflareClient:
    """Factory: reads CLOUDFLARE_EMAIL/API_KEY/ACCOUNT_ID from env."""
    missing = []
    email = os.environ.get("CLOUDFLARE_EMAIL")
    api_key = os.environ.get("CLOUDFLARE_API_KEY")
    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not email:
        missing.append("CLOUDFLARE_EMAIL")
    if not api_key:
        missing.append("CLOUDFLARE_API_KEY")
    if not account_id:
        missing.append("CLOUDFLARE_ACCOUNT_ID")
    if missing:
        raise CloudflareError(
            f"Missing environment variable(s): {', '.join(missing)}. "
            "Set them in your shell or use 'sddc creds set' to configure."
        )
    assert email and api_key and account_id
    return CloudflareClient(email=email, api_key=api_key, account_id=account_id)
