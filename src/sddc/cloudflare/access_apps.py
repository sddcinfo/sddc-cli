"""Access manager mixin: applications and policies.

Ported from the sibling AccessManager (apps + policies + round-trip update).
"""

from __future__ import annotations

import logging
from typing import Any

from .client import CFClient
from .models import AccessApplication, AccessPolicy

logger = logging.getLogger(__name__)


class _AppsMixin:
    """Access applications + their authorization policies."""

    client: CFClient
    account_id: str

    _STRIP_FIELDS = frozenset({"id", "aud", "created_at", "updated_at", "policies", "scim_config"})
    _CRITICAL_FIELDS = frozenset(
        {
            "name",
            "domain",
            "type",
            "session_duration",
            "allowed_idps",
            "auto_redirect_to_identity",
        }
    )

    def list_applications(self) -> list[AccessApplication]:
        apps = list(self.client.sdk.zero_trust.access.applications.list(account_id=self.account_id))
        return [AccessApplication.from_api(a) for a in apps]

    def get_application(self, app_id: str) -> AccessApplication | None:
        try:
            app = self.client.sdk.zero_trust.access.applications.get(account_id=self.account_id, app_id=app_id)
            return AccessApplication.from_api(app)
        except Exception:
            return None

    def get_application_by_domain(self, domain: str) -> AccessApplication | None:
        for app in self.list_applications():
            if app.domain == domain:
                return app
        return None

    def get_application_by_name(self, name: str) -> AccessApplication | None:
        for app in self.list_applications():
            if app.name == name:
                return app
        return None

    def create_application(
        self,
        name: str,
        domain: str,
        app_type: str = "self_hosted",
        session_duration: str = "24h",
        skip_interstitial: bool = True,
        auto_redirect_to_identity: bool = False,
        extra_body: dict[str, Any] | None = None,
    ) -> AccessApplication:
        result = self.client.sdk.zero_trust.access.applications.create(  # type: ignore[call-overload]
            account_id=self.account_id,
            name=name,
            domain=domain,
            type=app_type,
            session_duration=session_duration,
            skip_interstitial=skip_interstitial,
            auto_redirect_to_identity=auto_redirect_to_identity,
            service_auth_401_redirect=False,
            extra_body=extra_body or None,
        )
        return AccessApplication.from_api(result)

    def create_raw_application(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create an app from a fully-specified body (used for infrastructure apps).

        Driven via the raw API because infrastructure apps carry ``target_criteria``
        and inline ``policies`` that the typed SDK overloads do not cover cleanly.
        """
        import httpx

        base_url = str(self.client.sdk.base_url).rstrip("/")
        resp = httpx.post(
            f"{base_url}/accounts/{self.account_id}/access/apps",
            headers={**self.client.get_auth_headers(), "Content-Type": "application/json"},
            json=body,
            timeout=30.0,
        )
        data = resp.json()
        if not data.get("success", False):
            raise RuntimeError(f"CF API error creating app: {data.get('errors', [])}")
        result: dict[str, Any] = data.get("result", {})
        return result

    def delete_application(self, app_id: str) -> bool:
        self.client.sdk.zero_trust.access.applications.delete(account_id=self.account_id, app_id=app_id)
        return True

    def ensure_application(
        self,
        name: str,
        domain: str,
        app_type: str = "self_hosted",
        session_duration: str = "24h",
    ) -> tuple[AccessApplication, str]:
        existing = self.get_application_by_domain(domain)
        if existing:
            return existing, "exists"
        app = self.create_application(name, domain, app_type, session_duration)
        return app, "created"

    # ── Policies ──────────────────────────────────────────────────────────

    def list_policies(self, app_id: str) -> list[AccessPolicy]:
        policies = list(
            self.client.sdk.zero_trust.access.applications.policies.list(account_id=self.account_id, app_id=app_id)
        )
        return [AccessPolicy.from_api(p) for p in policies]

    def create_policy(
        self,
        app_id: str,
        name: str,
        include: list[dict[str, Any]],
        decision: str = "allow",
        require: list[dict[str, Any]] | None = None,
        exclude: list[dict[str, Any]] | None = None,
        precedence: int = 1,
        connection_rules: dict[str, Any] | None = None,
    ) -> AccessPolicy:
        body: dict[str, Any] = {"name": name, "decision": decision, "include": include}
        if require:
            body["require"] = require
        if exclude:
            body["exclude"] = exclude
        if connection_rules:
            body["connection_rules"] = connection_rules
        result = self.client.sdk.zero_trust.access.applications.policies.create(
            account_id=self.account_id, app_id=app_id, precedence=precedence, extra_body=body
        )
        return AccessPolicy.from_api(result)

    def create_service_token_policy(
        self, app_id: str, name: str, token_ids: list[str], precedence: int = 1
    ) -> AccessPolicy:
        include = [{"service_token": {"token_id": tid}} for tid in token_ids]
        return self.create_policy(app_id, name, include, decision="non_identity", precedence=precedence)

    def delete_policy(self, app_id: str, policy_id: str) -> bool:
        self.client.sdk.zero_trust.access.applications.policies.delete(
            account_id=self.account_id, app_id=app_id, policy_id=policy_id
        )
        return True
