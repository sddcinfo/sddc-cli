"""Access manager mixin: service tokens, tunnels, WARP routing, IP routes.

Ported from the sibling AccessManager. Split across mixin modules so no file
crosses the 1000-line ceiling; AccessManager composes them in access.py.
"""

from __future__ import annotations

import logging
from typing import Any

from .client import CFClient
from .models import IpRoute, ServiceToken, Tunnel

logger = logging.getLogger(__name__)


class _NetMixin:
    """Service tokens + cloudflared tunnels + WARP private-network routing."""

    client: CFClient
    account_id: str

    # ── Service tokens ────────────────────────────────────────────────────

    def list_service_tokens(self) -> list[ServiceToken]:
        tokens = list(self.client.sdk.zero_trust.access.service_tokens.list(account_id=self.account_id))
        return [ServiceToken.from_api(t) for t in tokens]

    def get_service_token_by_name(self, name: str) -> ServiceToken | None:
        for token in self.list_service_tokens():
            if token.name == name:
                return token
        return None

    def create_service_token(self, name: str, duration: str = "8760h") -> ServiceToken:
        result = self.client.sdk.zero_trust.access.service_tokens.create(
            account_id=self.account_id, name=name, duration=duration
        )
        return ServiceToken.from_api(result)

    def rotate_service_token(self, token_id: str) -> ServiceToken:
        result = self.client.sdk.zero_trust.access.service_tokens.rotate(
            account_id=self.account_id, service_token_id=token_id
        )
        return ServiceToken.from_api(result)

    def delete_service_token(self, token_id: str) -> bool:
        self.client.sdk.zero_trust.access.service_tokens.delete(account_id=self.account_id, service_token_id=token_id)
        return True

    def ensure_service_token(self, name: str, duration: str = "8760h") -> tuple[ServiceToken, str]:
        existing = self.get_service_token_by_name(name)
        if existing:
            return existing, "exists"
        return self.create_service_token(name, duration), "created"

    # ── Tunnels (SDK) ─────────────────────────────────────────────────────

    def list_tunnels(self, include_deleted: bool = False) -> list[Tunnel]:
        tunnels = list(self.client.sdk.zero_trust.tunnels.cloudflared.list(account_id=self.account_id))
        result = [Tunnel.from_api(t) for t in tunnels]
        if not include_deleted:
            result = [t for t in result if not t.deleted_at]
        return result

    def get_tunnel_by_name(self, name: str) -> Tunnel | None:
        for tunnel in self.list_tunnels():
            if tunnel.name == name:
                return tunnel
        return None

    def get_tunnel(self, tunnel_id: str) -> Tunnel | None:
        try:
            tunnel = self.client.sdk.zero_trust.tunnels.cloudflared.get(account_id=self.account_id, tunnel_id=tunnel_id)
            return Tunnel.from_api(tunnel)
        except Exception:
            return None

    def create_tunnel(self, name: str, config_src: str = "cloudflare") -> Tunnel:
        """Create a remotely-managed cloudflared tunnel. Returns it with an id."""
        import base64
        import secrets

        secret = base64.b64encode(secrets.token_bytes(32)).decode()
        result = self.client.sdk.zero_trust.tunnels.cloudflared.create(
            account_id=self.account_id,
            name=name,
            config_src=config_src,
            tunnel_secret=secret,
        )
        return Tunnel.from_api(result)

    def delete_tunnel(self, tunnel_id: str) -> bool:
        self.client.sdk.zero_trust.tunnels.cloudflared.delete(account_id=self.account_id, tunnel_id=tunnel_id)
        return True

    def get_tunnel_token(self, tunnel_id: str) -> str:
        result = self.client.sdk.zero_trust.tunnels.cloudflared.token.get(
            account_id=self.account_id, tunnel_id=tunnel_id
        )
        return str(result)

    # ── WARP routing + private network IP routes ──────────────────────────

    def set_tunnel_ingress(self, tunnel_id: str, ingress: list[dict[str, Any]]) -> dict[str, Any]:
        """Set the tunnel's ingress rules (e.g. hostname -> ssh://localhost:2222)."""
        result = self.client.sdk.zero_trust.tunnels.cloudflared.configurations.update(
            account_id=self.account_id,
            tunnel_id=tunnel_id,
            config={"ingress": ingress},  # type: ignore[arg-type]
        )
        return dict(result) if result else {}

    def enable_warp_routing(self, tunnel_id: str) -> dict[str, Any]:
        result = self.client.sdk.zero_trust.tunnels.cloudflared.configurations.update(
            account_id=self.account_id,
            tunnel_id=tunnel_id,
            config={
                "warp-routing": {"enabled": True},
                "ingress": [{"service": "http_status:404"}],
            },  # type: ignore[arg-type]
        )
        return dict(result) if result else {}

    def list_ip_routes(self) -> list[IpRoute]:
        try:
            result = self.client.sdk.zero_trust.networks.routes.list(account_id=self.account_id)
            routes = list(result) if result else []
        except Exception:
            logger.exception("Failed to list IP routes")
            return []
        return [IpRoute.from_api(r) for r in routes]

    def create_ip_route(
        self,
        network: str,
        tunnel_id: str,
        comment: str = "",
        virtual_network_id: str | None = None,
    ) -> IpRoute:
        kwargs: dict[str, Any] = {
            "account_id": self.account_id,
            "network": network,
            "tunnel_id": tunnel_id,
            "comment": comment,
        }
        if virtual_network_id:
            kwargs["virtual_network_id"] = virtual_network_id
        result = self.client.sdk.zero_trust.networks.routes.create(**kwargs)
        return IpRoute.from_api(result)

    def delete_ip_route(self, route_id: str) -> bool:
        self.client.sdk.zero_trust.networks.routes.delete(account_id=self.account_id, route_id=route_id)
        return True

    def ensure_ip_route(
        self,
        network: str,
        tunnel_id: str,
        comment: str = "",
        virtual_network_id: str | None = None,
    ) -> tuple[IpRoute, str]:
        for route in self.list_ip_routes():
            if route.network == network and route.tunnel_id == tunnel_id:
                return route, "exists"
        route = self.create_ip_route(network, tunnel_id, comment, virtual_network_id)
        return route, "created"
