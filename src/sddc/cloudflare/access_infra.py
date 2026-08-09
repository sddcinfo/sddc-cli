"""Access manager mixin: Access for Infrastructure primitives.

New surface (not in a sibling CLI): infrastructure targets, the SSH gateway CA, and
the serial-number device-posture list used to scope access to one admin device.
Driven via the raw API because the typed SDK overloads do not cover these cleanly.

The singleton / fail-closed policy for the serial list lives in the remote-support
engine (sddc remote admin init/rotate); this layer is plain CRUD.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .client import CFClient
from .models import InfraTarget

logger = logging.getLogger(__name__)


class _InfraMixin:
    """Infrastructure targets + SSH gateway CA + serial-number posture list."""

    client: CFClient
    account_id: str

    def _api(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        base_url = str(self.client.sdk.base_url).rstrip("/")
        headers = {**self.client.get_auth_headers(), "Content-Type": "application/json"}
        resp = httpx.request(method, f"{base_url}{path}", headers=headers, json=body, timeout=30.0)
        data = resp.json()
        if not data.get("success", False):
            raise RuntimeError(f"CF API {method} {path} error: {data.get('errors', [])}")
        return data.get("result")

    # ── Virtual networks ──────────────────────────────────────────────────

    def default_virtual_network_id(self) -> str:
        """Account's default WARP virtual network id (Infra targets need one)."""
        nets = self._api("GET", f"/accounts/{self.account_id}/teamnet/virtual_networks") or []
        for n in nets:
            if n.get("is_default_network") or n.get("is_default"):
                return n.get("id", "")
        return nets[0].get("id", "") if nets else ""

    # ── Infrastructure targets ────────────────────────────────────────────

    def list_infra_targets(self, hostname: str | None = None) -> list[InfraTarget]:
        path = f"/accounts/{self.account_id}/infrastructure/targets"
        if hostname:
            path += f"?hostname={hostname}"
        result = self._api("GET", path) or []
        return [InfraTarget.from_api(_Obj(t)) for t in result]

    def create_infra_target(self, hostname: str, ipv4: str, virtual_network_id: str) -> InfraTarget:
        result = self._api(
            "POST",
            f"/accounts/{self.account_id}/infrastructure/targets",
            {
                "hostname": hostname,
                "ip": {"ipv4": {"ip_addr": ipv4, "virtual_network_id": virtual_network_id}},
            },
        )
        return InfraTarget.from_api(_Obj(result))

    def delete_infra_target(self, target_id: str) -> bool:
        self._api("DELETE", f"/accounts/{self.account_id}/infrastructure/targets/{target_id}")
        return True

    def ensure_infra_target(self, hostname: str, ipv4: str, virtual_network_id: str) -> tuple[InfraTarget, str]:
        for t in self.list_infra_targets(hostname=hostname):
            if t.hostname == hostname:
                return t, "exists"
        return self.create_infra_target(hostname, ipv4, virtual_network_id), "created"

    # ── SSH gateway CA (short-lived user certs) ───────────────────────────

    def get_ssh_gateway_ca(self) -> str | None:
        """Return the account SSH CA public key, or None if not yet minted."""
        try:
            result = self._api("GET", f"/accounts/{self.account_id}/access/gateway_ca")
        except RuntimeError:
            return None
        if isinstance(result, list) and result:
            return result[0].get("public_key")
        if isinstance(result, dict):
            return result.get("public_key")
        return None

    def ensure_ssh_gateway_ca(self) -> str:
        """Return the SSH CA public key, minting it once if absent."""
        existing = self.get_ssh_gateway_ca()
        if existing:
            return existing
        result = self._api("POST", f"/accounts/{self.account_id}/access/gateway_ca")
        pub = result.get("public_key") if isinstance(result, dict) else None
        if not pub:
            raise RuntimeError("gateway_ca POST returned no public_key")
        return pub

    # ── Headless WARP device enrollment (service-token / non_identity) ────

    def ensure_device_enrollment(self, service_token_id: str) -> dict[str, Any]:
        """Allow a service token to enroll WARP devices headlessly (no browser).

        Creates a reusable Access policy with decision=non_identity (Service
        Auth; 'allow' silently fails for tokens) including the token, and
        attaches it to the reserved type='warp' device-enrollment app. Idempotent.
        Returns {policy_id, app_id}.
        """
        acct = self.account_id
        policies = self._api("GET", f"/accounts/{acct}/access/policies") or []
        pol = next((p for p in policies if p.get("name") == "sddc-warp-enroll"), None)
        if pol is None:
            pol = self._api(
                "POST",
                f"/accounts/{acct}/access/policies",
                {
                    "name": "sddc-warp-enroll",
                    "decision": "non_identity",
                    "include": [{"service_token": {"token_id": service_token_id}}],
                },
            )
        policy_id = pol.get("id", "")
        apps = self._api("GET", f"/accounts/{acct}/access/apps") or []
        warp_app = next((a for a in apps if a.get("type") == "warp"), None)
        if warp_app is None:
            warp_app = self._api(
                "POST",
                f"/accounts/{acct}/access/apps",
                {
                    "name": "Warp Login App",
                    "type": "warp",
                    "session_duration": "24h",
                    "policies": [policy_id],
                },
            )
        return {"policy_id": policy_id, "app_id": warp_app.get("id", "")}

    # ── Serial-number device-posture list (single admin device) ───────────

    def get_serial_list(self, name: str) -> dict[str, Any] | None:
        lists = self._api("GET", f"/accounts/{self.account_id}/gateway/lists") or []
        for lst in lists:
            if lst.get("name") == name and lst.get("type") == "SERIAL":
                return lst
        return None

    def create_serial_list(self, name: str, serials: list[str]) -> dict[str, Any]:
        return self._api(
            "POST",
            f"/accounts/{self.account_id}/gateway/lists",
            {
                "name": name,
                "type": "SERIAL",
                "items": [{"value": s} for s in serials],
            },
        )

    def set_serial_list_items(self, list_id: str, serials: list[str]) -> dict[str, Any]:
        """Replace the list contents with exactly ``serials`` (singleton-friendly)."""
        return self._api(
            "PUT",
            f"/accounts/{self.account_id}/gateway/lists/{list_id}",
            {"items": [{"value": s} for s in serials]},
        )

    def get_serial_list_items(self, list_id: str) -> list[str]:
        items = self._api("GET", f"/accounts/{self.account_id}/gateway/lists/{list_id}/items") or []
        return [it.get("value", "") for it in items if it.get("value")]


class _Obj:
    """Wrap a raw dict so ``from_api`` (getattr-based) reads it like an SDK model."""

    def __init__(self, data: dict[str, Any] | None):
        self._data = data or {}

    def __getattr__(self, name: str) -> Any:
        return self._data.get(name)
