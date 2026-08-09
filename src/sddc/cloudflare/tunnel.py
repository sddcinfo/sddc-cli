"""Cloudflare Tunnel management via the raw REST API.

Ported from a sibling CLI (cloudflare/tunnel.py). Uses httpx directly (not the SDK)
because the tunnel token + configuration endpoints are simpler to drive raw,
and adapted to sddc-cli's env-based credentials.
"""

from __future__ import annotations

import base64
import os
import secrets
from typing import Any

import httpx

from .client import CFClient, CloudflareError


class TunnelManager:
    """Manage cloudflared tunnels (create, configure ingress, token, delete)."""

    def __init__(
        self,
        account_id: str,
        api_token: str | None = None,
        api_key: str | None = None,
        api_email: str | None = None,
    ):
        self.account_id = account_id
        self.base_url = "https://api.cloudflare.com/client/v4"
        if api_token:
            self.headers = {
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            }
        elif api_key and api_email:
            self.headers = {
                "X-Auth-Key": api_key,
                "X-Auth-Email": api_email,
                "Content-Type": "application/json",
            }
        else:
            raise CloudflareError("Either api_token or (api_key + api_email) is required")

    def _request(self, method: str, endpoint: str, json: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}{endpoint}"
        with httpx.Client() as client:
            resp = client.request(method, url, headers=self.headers, json=json, timeout=30.0)
            data: dict[str, Any] = resp.json()
            if not data.get("success", False):
                errors = data.get("errors", [])
                msg = "; ".join(e.get("message", str(e)) for e in errors) or resp.text
                raise CloudflareError(f"Cloudflare API error: {msg}")
            return data.get("result", {})

    def list_tunnels(self) -> list[dict[str, Any]]:
        result = self._request("GET", f"/accounts/{self.account_id}/cfd_tunnel")
        return result if isinstance(result, list) else []

    def get_tunnel(self, tunnel_name: str) -> dict[str, Any] | None:
        for tunnel in self.list_tunnels():
            if tunnel.get("name") == tunnel_name and not tunnel.get("deleted_at"):
                return tunnel
        return None

    def get_tunnel_by_id(self, tunnel_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}")
        except CloudflareError:
            return None

    def create_tunnel(self, name: str, config_src: str = "cloudflare") -> dict[str, Any]:
        tunnel_secret = base64.b64encode(secrets.token_bytes(32)).decode()
        return self._request(
            "POST",
            f"/accounts/{self.account_id}/cfd_tunnel",
            json={"name": name, "config_src": config_src, "tunnel_secret": tunnel_secret},
        )

    def cleanup_tunnel_connections(self, tunnel_id: str) -> bool:
        try:
            self._request("DELETE", f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/connections")
            return True
        except CloudflareError:
            return False

    def delete_tunnel(self, tunnel_id: str, force: bool = False) -> bool:
        try:
            if force:
                self.cleanup_tunnel_connections(tunnel_id)
            self._request("DELETE", f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}")
            return True
        except CloudflareError:
            return False

    def get_tunnel_token(self, tunnel_id: str) -> str:
        result = self._request("GET", f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/token")
        if isinstance(result, str):
            return result
        return result.get("token", "") if isinstance(result, dict) else ""

    def get_tunnel_config(self, tunnel_id: str) -> dict[str, Any]:
        return self._request("GET", f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations")

    def update_tunnel_config(
        self,
        tunnel_id: str,
        ingress: list[dict[str, Any]] | None = None,
        warp_routing: bool | None = None,
    ) -> dict[str, Any]:
        config: dict[str, Any] = {}
        if ingress is not None:
            config["ingress"] = ingress
        if warp_routing is not None:
            config["warp-routing"] = {"enabled": warp_routing}
        return self._request(
            "PUT",
            f"/accounts/{self.account_id}/cfd_tunnel/{tunnel_id}/configurations",
            json={"config": config},
        )

    def ensure_tunnel(
        self,
        name: str,
        ingress: list[dict[str, Any]] | None = None,
        warp_routing: bool | None = None,
    ) -> tuple[dict[str, Any], str, str | None]:
        """Idempotent: return (tunnel, action, token). token only on create."""
        existing = self.get_tunnel(name)
        if existing:
            tunnel_id = existing["id"]
            action = "unchanged"
            if ingress is not None or warp_routing is not None:
                self.update_tunnel_config(tunnel_id, ingress=ingress, warp_routing=warp_routing)
                action = "updated"
            return existing, action, None
        tunnel = self.create_tunnel(name)
        tunnel_id = tunnel["id"]
        token = self.get_tunnel_token(tunnel_id)
        if ingress is not None or warp_routing is not None:
            self.update_tunnel_config(tunnel_id, ingress=ingress, warp_routing=warp_routing)
        return tunnel, "created", token


def get_tunnel_manager(client: CFClient | None = None) -> TunnelManager:
    """Build a TunnelManager from a CFClient (or the env-based singleton)."""
    if client is None:
        from .client import get_client

        client = get_client()
    account_id = client.require_account_id()
    if client.is_global_api_key:
        return TunnelManager(
            account_id=account_id,
            api_key=os.environ.get("CLOUDFLARE_API_KEY"),
            api_email=os.environ.get("CLOUDFLARE_EMAIL"),
        )
    return TunnelManager(account_id=account_id, api_token=os.environ.get("CLOUDFLARE_API_TOKEN"))
