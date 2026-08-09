"""Mint a scoped Zero Trust API token from the Global API Key.

One-time helper for the admin box: it uses the Global API Key to create a
narrowly-scoped account token (Tunnel + Access + Zero Trust edit) that the
remote-support provisioning then uses, so day-to-day operations never carry the
all-powerful Global key. The minted secret is stored in the age credential store
as ``CLOUDFLARE_API_TOKEN``.
"""

from __future__ import annotations

from typing import Any

import httpx

from .client import CFClient, CloudflareError

# Permission groups the remote-support control plane needs. We match Cloudflare's
# permission-group catalogue by name (the "edit"/"write" variants) because the
# group UUIDs are account-catalogue-specific and must be resolved at runtime.
REQUIRED_GROUP_KEYWORDS: list[str] = [
    "Cloudflare Tunnel Write",
    "Access: Apps and Policies Write",
    "Access: Service Tokens Write",
    "Access: Organizations, Identity Providers, and Groups Write",
    "Zero Trust Write",
    "Access: Device Posture Write",
]

TOKEN_NAME = "sddc-remote-support"  # noqa: S105 - a token NAME (identifier), not a secret

# Zone-level group, added (scoped to one zone) only when a zone_id is supplied,
# so the onboarding Worker can write the per-box CNAME + host-key TXT.
DNS_GROUP_KEYWORD = "DNS Write"


def _find_group(catalogue: list[dict[str, Any]], keyword: str) -> dict[str, Any] | None:
    by_name = {g.get("name", ""): g for g in catalogue}
    match = by_name.get(keyword) or next((g for g in catalogue if keyword.lower() in g.get("name", "").lower()), None)
    return match if (match and match.get("id")) else None


def _api_base(client: CFClient) -> str:
    return str(client.sdk.base_url).rstrip("/")


def list_permission_groups(client: CFClient) -> list[dict[str, Any]]:
    """Fetch the account-scoped permission-group catalogue."""
    resp = httpx.get(
        f"{_api_base(client)}/user/tokens/permission_groups",
        headers=client.get_auth_headers(),
        timeout=30.0,
    )
    data = resp.json()
    if not data.get("success", False):
        raise CloudflareError(f"Failed to list permission groups: {data.get('errors', [])}")
    return data.get("result", [])


def select_groups(catalogue: list[dict[str, Any]]) -> tuple[list[dict[str, str]], list[str]]:
    """Pick the required groups by name. Returns (selected, missing_keywords)."""
    selected: list[dict[str, str]] = []
    missing: list[str] = []
    by_name = {g.get("name", ""): g for g in catalogue}
    for keyword in REQUIRED_GROUP_KEYWORDS:
        match = by_name.get(keyword)
        if match is None:
            # loose contains-match fallback
            match = next((g for g in catalogue if keyword.lower() in g.get("name", "").lower()), None)
        if match and match.get("id"):
            selected.append({"id": match["id"], "name": match.get("name", keyword)})
        else:
            missing.append(keyword)
    return selected, missing


def mint_support_token(client: CFClient, zone_id: str | None = None) -> dict[str, Any]:
    """Create the scoped token. Returns {id, name, value, expires_on?}.

    When ``zone_id`` is given, a second policy grants ``DNS Write`` scoped to that
    one zone (the onboarding Worker needs it to write the per-box CNAME + host-key
    TXT); without it the token has no DNS access at all.

    Raises CloudflareError if the auth is already a scoped token (the Global key
    is required to mint), or if required permission groups are unavailable.
    """
    if not client.is_global_api_key:
        raise CloudflareError(
            "Token minting requires the Global API Key (CLOUDFLARE_API_KEY + EMAIL); "
            "the current auth is already a scoped token."
        )
    account_id = client.require_account_id()
    catalogue = list_permission_groups(client)
    selected, missing = select_groups(catalogue)
    if missing:
        raise CloudflareError("Missing required permission groups in this account's catalogue: " + ", ".join(missing))

    policies = [
        {
            "effect": "allow",
            "resources": {f"com.cloudflare.api.account.{account_id}": "*"},
            "permission_groups": [{"id": g["id"]} for g in selected],
        }
    ]
    group_names = [g["name"] for g in selected]
    if zone_id:
        dns_group = _find_group(catalogue, DNS_GROUP_KEYWORD)
        if not dns_group:
            raise CloudflareError("Missing the 'DNS Write' permission group; cannot scope onboarding DNS.")
        policies.append(
            {
                "effect": "allow",
                "resources": {f"com.cloudflare.api.account.zone.{zone_id}": "*"},
                "permission_groups": [{"id": dns_group["id"]}],
            }
        )
        group_names.append(dns_group.get("name", DNS_GROUP_KEYWORD))

    body = {"name": TOKEN_NAME, "policies": policies}
    resp = httpx.post(
        f"{_api_base(client)}/user/tokens",
        headers={**client.get_auth_headers(), "Content-Type": "application/json"},
        json=body,
        timeout=30.0,
    )
    data = resp.json()
    if not data.get("success", False):
        raise CloudflareError(f"Failed to create token: {data.get('errors', [])}")
    result = data.get("result", {})
    return {
        "id": result.get("id", ""),
        "name": result.get("name", TOKEN_NAME),
        "value": result.get("value", ""),
        "expires_on": result.get("expires_on"),
        "groups": group_names,
    }
