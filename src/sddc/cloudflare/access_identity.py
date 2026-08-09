"""Access manager mixin: identity providers, groups, access logs.

Ported from the sibling AccessManager.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .client import CFClient
from .models import AccessGroup, AccessLogEntry, IdentityProvider

logger = logging.getLogger(__name__)


class _IdentityMixin:
    """Identity providers + access groups + access request logs."""

    client: CFClient
    account_id: str

    # ── Identity providers ────────────────────────────────────────────────

    def list_identity_providers(self) -> list[IdentityProvider]:
        idps = list(self.client.sdk.zero_trust.identity_providers.list(account_id=self.account_id))
        return [IdentityProvider.from_api(i) for i in idps]

    def get_identity_provider(self, idp_id: str) -> IdentityProvider | None:
        try:
            idp = self.client.sdk.zero_trust.identity_providers.get(
                identity_provider_id=idp_id, account_id=self.account_id
            )
            return IdentityProvider.from_api(idp)
        except Exception as e:
            if "not found" in str(e).lower() or "404" in str(e):
                return None
            raise

    def create_oidc_identity_provider(
        self,
        name: str,
        client_id: str,
        client_secret: str,
        auth_url: str,
        token_url: str,
        certs_url: str,
        scopes: list[str] | None = None,
        email_claim_name: str = "email",
        pkce_enabled: bool = True,
    ) -> IdentityProvider:
        result = self.client.sdk.zero_trust.identity_providers.create(
            account_id=self.account_id,
            name=name,
            type="oidc",
            config={
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_url": auth_url,
                "token_url": token_url,
                "certs_url": certs_url,
                "scopes": scopes or ["openid", "email", "profile"],
                "email_claim_name": email_claim_name,
                "pkce_enabled": pkce_enabled,
            },
        )
        return IdentityProvider.from_api(result)

    def delete_identity_provider(self, idp_id: str) -> bool:
        self.client.sdk.zero_trust.identity_providers.delete(identity_provider_id=idp_id, account_id=self.account_id)
        return True

    def list_identity_providers_raw(self) -> list[dict[str, Any]]:
        """Raw list, bypassing the SDK's union parsing (catches 'onetimepin')."""
        import httpx

        base_url = str(self.client.sdk.base_url).rstrip("/")
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = httpx.get(
                    f"{base_url}/accounts/{self.account_id}/access/identity_providers",
                    headers=self.client.get_auth_headers(),
                    timeout=30.0,
                )
                resp.raise_for_status()
                body = resp.json()
                if not body.get("success", False):
                    raise RuntimeError(f"CF API error: {body.get('errors', [])}")
                result: list[dict[str, Any]] = body.get("result", [])
                return result
            except (httpx.HTTPStatusError, httpx.TimeoutException) as e:
                last_err = e
                if attempt < 2:
                    time.sleep(2**attempt)
        raise RuntimeError(f"Failed to list identity providers after 3 attempts: {last_err}")

    # ── Access groups ─────────────────────────────────────────────────────

    def list_groups(self) -> list[AccessGroup]:
        groups = list(self.client.sdk.zero_trust.access.groups.list(account_id=self.account_id))
        return [AccessGroup.from_api(g) for g in groups]

    def get_group(self, group_id: str) -> AccessGroup | None:
        try:
            group = self.client.sdk.zero_trust.access.groups.get(account_id=self.account_id, group_id=group_id)
            return AccessGroup.from_api(group)
        except Exception:
            return None

    def create_group(
        self,
        name: str,
        include: list[dict[str, Any]],
        exclude: list[dict[str, Any]] | None = None,
        require: list[dict[str, Any]] | None = None,
    ) -> AccessGroup:
        kwargs: dict[str, Any] = {
            "account_id": self.account_id,
            "name": name,
            "include": include,
        }
        if exclude:
            kwargs["exclude"] = exclude
        if require:
            kwargs["require"] = require
        result = self.client.sdk.zero_trust.access.groups.create(**kwargs)
        return AccessGroup.from_api(result)

    def update_group(
        self,
        group_id: str,
        name: str,
        include: list[dict[str, Any]],
        exclude: list[dict[str, Any]] | None = None,
        require: list[dict[str, Any]] | None = None,
    ) -> AccessGroup:
        kwargs: dict[str, Any] = {
            "account_id": self.account_id,
            "group_id": group_id,
            "name": name,
            "include": include,
        }
        if exclude is not None:
            kwargs["exclude"] = exclude
        if require is not None:
            kwargs["require"] = require
        result = self.client.sdk.zero_trust.access.groups.update(**kwargs)
        return AccessGroup.from_api(result)

    def delete_group(self, group_id: str) -> bool:
        self.client.sdk.zero_trust.access.groups.delete(account_id=self.account_id, group_id=group_id)
        return True

    def ensure_group(self, name: str, include: list[dict[str, Any]]) -> tuple[AccessGroup, str]:
        for group in self.list_groups():
            if group.name == name:
                return group, "exists"
        return self.create_group(name, include), "created"

    # ── Access logs ───────────────────────────────────────────────────────

    def list_access_requests(
        self, since: str | None = None, until: str | None = None, limit: int | None = None
    ) -> list[AccessLogEntry]:
        kwargs: dict[str, Any] = {"account_id": self.account_id}
        if since is not None:
            kwargs["since"] = since
        if until is not None:
            kwargs["until"] = until
        raw = self.client.sdk.zero_trust.access.logs.access_requests.list(**kwargs)
        entries = [AccessLogEntry.from_api(r) for r in (list(raw) if raw else [])]
        return entries[:limit] if limit else entries
