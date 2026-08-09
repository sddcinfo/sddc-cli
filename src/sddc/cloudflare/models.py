"""Typed dataclasses for Cloudflare Zero Trust resources.

Ported from a sibling CLI (cloudflare/resources/access.py). Kept separate from the
manager methods so no single module crosses the repo's 1000-line ceiling.
Each ``from_api`` tolerates both SDK Pydantic models and raw dicts/objects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def _iso(val: Any) -> str | None:
    """Normalize a timestamp-ish value to a string (or None)."""
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        val = val.isoformat()
    return str(val)


@dataclass
class ServiceToken:
    """Service token for machine-to-machine authentication."""

    id: str
    name: str
    client_id: str
    client_secret: str | None = None  # only present at creation time
    duration: str | None = None
    expires_at: str | None = None

    @classmethod
    def from_api(cls, data: Any) -> ServiceToken:
        return cls(
            id=getattr(data, "id", "") or "",
            name=getattr(data, "name", "") or "",
            client_id=getattr(data, "client_id", "") or "",
            client_secret=getattr(data, "client_secret", None),
            duration=getattr(data, "duration", None),
            expires_at=_iso(getattr(data, "expires_at", None)),
        )


@dataclass
class AccessApplication:
    """Access application protecting an endpoint."""

    id: str
    name: str
    domain: str
    type: str
    session_duration: str | None = None
    aud: str | None = None
    allowed_idps: list[str] = field(default_factory=list)
    auto_redirect_to_identity: bool = False
    self_hosted_domains: list[str] = field(default_factory=list)

    @classmethod
    def from_api(cls, data: Any) -> AccessApplication:
        return cls(
            id=getattr(data, "id", "") or "",
            name=getattr(data, "name", "") or "",
            domain=getattr(data, "domain", "") or "",
            type=getattr(data, "type", "self_hosted") or "self_hosted",
            session_duration=getattr(data, "session_duration", None),
            aud=getattr(data, "aud", None),
            allowed_idps=getattr(data, "allowed_idps", None) or [],
            auto_redirect_to_identity=bool(getattr(data, "auto_redirect_to_identity", False)),
            self_hosted_domains=getattr(data, "self_hosted_domains", None) or [],
        )


@dataclass
class AccessPolicy:
    """Access policy for an application."""

    id: str
    name: str
    decision: str
    precedence: int
    include: list[dict[str, Any]] = field(default_factory=list)
    exclude: list[dict[str, Any]] = field(default_factory=list)
    require: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_api(cls, data: Any) -> AccessPolicy:
        return cls(
            id=getattr(data, "id", "") or "",
            name=getattr(data, "name", "") or "",
            decision=getattr(data, "decision", "") or "",
            precedence=getattr(data, "precedence", 0) or 0,
            include=getattr(data, "include", []) or [],
            exclude=getattr(data, "exclude", []) or [],
            require=getattr(data, "require", []) or [],
        )


@dataclass
class IdentityProvider:
    """Cloudflare Access identity provider."""

    id: str
    name: str
    type: str  # "oidc", "onetimepin", "saml", etc.
    config: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api(cls, data: Any) -> IdentityProvider:
        config_obj = getattr(data, "config", None)
        config_dict: dict[str, Any] = {}
        if config_obj:
            for key in (
                "auth_url",
                "token_url",
                "certs_url",
                "client_id",
                "scopes",
                "pkce_enabled",
                "email_claim_name",
            ):
                val = getattr(config_obj, key, None)
                if val is not None:
                    config_dict[key] = val
        return cls(
            id=getattr(data, "id", "") or "",
            name=getattr(data, "name", "") or "",
            type=getattr(data, "type", "") or "",
            config=config_dict,
        )


@dataclass
class Tunnel:
    """Cloudflare Tunnel (cloudflared connector)."""

    id: str
    name: str
    status: str | None = None
    created_at: str | None = None
    deleted_at: str | None = None
    conns_active: int = 0
    token: str | None = None  # only present at creation time

    @classmethod
    def from_api(cls, data: Any) -> Tunnel:
        conns = getattr(data, "connections", None) or []
        active = 0
        try:
            active = sum(1 for c in conns if not getattr(c, "is_pending_reconnect", False))
        except TypeError:
            active = 0
        return cls(
            id=getattr(data, "id", "") or "",
            name=getattr(data, "name", "") or "",
            status=getattr(data, "status", None),
            created_at=_iso(getattr(data, "created_at", None)),
            deleted_at=_iso(getattr(data, "deleted_at", None)),
            conns_active=active,
        )


@dataclass
class IpRoute:
    """Private network IP route for WARP traffic."""

    id: str
    network: str
    tunnel_id: str
    tunnel_name: str | None = None
    comment: str | None = None
    virtual_network_id: str | None = None
    created_at: str | None = None
    deleted_at: str | None = None

    @classmethod
    def from_api(cls, data: Any) -> IpRoute:
        tunnel = getattr(data, "tunnel", None)
        return cls(
            id=getattr(data, "id", "") or "",
            network=getattr(data, "network", "") or "",
            tunnel_id=getattr(data, "tunnel_id", "") or "",
            tunnel_name=getattr(tunnel, "name", None) if tunnel else None,
            comment=getattr(data, "comment", None),
            virtual_network_id=getattr(data, "virtual_network_id", None),
            created_at=_iso(getattr(data, "created_at", None)),
            deleted_at=_iso(getattr(data, "deleted_at", None)),
        )


@dataclass
class AccessGroup:
    """Access group (reusable set of include/exclude/require rules)."""

    id: str
    name: str
    include: list[dict[str, Any]] = field(default_factory=list)
    exclude: list[dict[str, Any]] = field(default_factory=list)
    require: list[dict[str, Any]] = field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None

    @classmethod
    def from_api(cls, data: Any) -> AccessGroup:
        return cls(
            id=getattr(data, "id", "") or "",
            name=getattr(data, "name", "") or "",
            include=getattr(data, "include", []) or [],
            exclude=getattr(data, "exclude", []) or [],
            require=getattr(data, "require", []) or [],
            created_at=_iso(getattr(data, "created_at", None)),
            updated_at=_iso(getattr(data, "updated_at", None)),
        )


@dataclass
class InfraTarget:
    """Infrastructure target (binds a hostname to an IP + virtual network)."""

    id: str
    hostname: str
    created_at: str | None = None
    ip: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api(cls, data: Any) -> InfraTarget:
        ip_obj = getattr(data, "ip", None)
        ip_dict: dict[str, Any] = {}
        if ip_obj is not None and hasattr(ip_obj, "model_dump"):
            ip_dict = ip_obj.model_dump(mode="json", exclude_none=True)
        elif isinstance(ip_obj, dict):
            ip_dict = ip_obj
        return cls(
            id=getattr(data, "id", "") or "",
            hostname=getattr(data, "hostname", "") or "",
            created_at=_iso(getattr(data, "created_at", None)),
            ip=ip_dict,
        )


@dataclass
class AccessLogEntry:
    """Access request log entry."""

    id: str
    user_email: str = ""
    ip_address: str = ""
    action: str = ""
    allowed: bool = False
    created_at: str | None = None
    connection: str = ""  # app domain

    @classmethod
    def from_api(cls, data: Any) -> AccessLogEntry:
        return cls(
            id=getattr(data, "id", "") or "",
            user_email=getattr(data, "user_email", "") or "",
            ip_address=getattr(data, "ip_address", "") or "",
            action=getattr(data, "action", "") or "",
            allowed=bool(getattr(data, "allowed", False)),
            created_at=_iso(getattr(data, "created_at", None)),
            connection=getattr(data, "connection", "") or "",
        )
