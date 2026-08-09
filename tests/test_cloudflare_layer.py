"""Unit tests for the ported Cloudflare Zero Trust layer (no network)."""

from __future__ import annotations

import pytest

from sddc.cloudflare import AccessManager, CFClient, CloudflareError, TunnelManager
from sddc.cloudflare.models import InfraTarget, ServiceToken, Tunnel
from sddc.cloudflare.token_mint import select_groups

# ── CFClient auth selection ───────────────────────────────────────────────


def test_cfclient_prefers_scoped_token():
    c = CFClient(account_id="acct", api_token="tok123")
    assert c.is_global_api_key is False
    assert c.auth_method == "API Token"
    assert c.get_auth_headers() == {"Authorization": "Bearer tok123"}


def test_cfclient_global_key_fallback():
    c = CFClient(account_id="acct", api_key="cfk_xyz", api_email="a@b.c")
    assert c.is_global_api_key is True
    assert c.auth_method == "Global API Key"
    assert c.get_auth_headers() == {"X-Auth-Key": "cfk_xyz", "X-Auth-Email": "a@b.c"}


def test_cfclient_force_global_key_ignores_token(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "should_be_ignored")
    c = CFClient(account_id="acct", api_key="cfk_xyz", api_email="a@b.c", force_global_key=True)
    assert c.is_global_api_key is True
    assert "Authorization" not in c.get_auth_headers()


def test_cfclient_requires_some_credential(monkeypatch):
    for var in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(CloudflareError):
        CFClient(account_id="acct")


def test_cfclient_require_account_id():
    c = CFClient(api_token="tok")
    c.account_id = None
    with pytest.raises(CloudflareError):
        c.require_account_id()


# ── TunnelManager idempotency (mocked _request) ───────────────────────────


def _tm() -> TunnelManager:
    return TunnelManager(account_id="acct", api_token="tok")


def test_ensure_tunnel_creates_when_absent(monkeypatch):
    tm = _tm()
    calls: list[tuple] = []

    def fake_request(method, endpoint, json=None):
        calls.append((method, endpoint))
        if method == "GET" and endpoint.endswith("/cfd_tunnel"):
            return []  # none exist
        if method == "POST":
            return {"id": "tid", "name": "sddc-support-x"}
        if "/token" in endpoint:
            return {"token": "TKN"}
        if method == "PUT":
            return {"config": {"ingress": json["config"]["ingress"]}}
        return {}

    monkeypatch.setattr(tm, "_request", fake_request)
    tunnel, action, token = tm.ensure_tunnel("sddc-support-x", ingress=[{"service": "ssh://127.0.0.1:2222"}])
    assert action == "created"
    assert token == "TKN"
    assert tunnel["id"] == "tid"


def test_ensure_tunnel_unchanged_when_present_no_ingress(monkeypatch):
    tm = _tm()

    def fake_request(method, endpoint, json=None):
        if method == "GET" and endpoint.endswith("/cfd_tunnel"):
            return [{"id": "tid", "name": "sddc-support-x", "deleted_at": None}]
        raise AssertionError(f"unexpected call {method} {endpoint}")

    monkeypatch.setattr(tm, "_request", fake_request)
    tunnel, action, token = tm.ensure_tunnel("sddc-support-x")
    assert action == "unchanged"
    assert token is None
    assert tunnel["id"] == "tid"


def test_tunnelmanager_requires_auth():
    with pytest.raises(CloudflareError):
        TunnelManager(account_id="acct")


# ── token_mint group selection ────────────────────────────────────────────


def test_select_groups_matches_and_reports_missing():
    catalogue = [
        {"id": "g1", "name": "Cloudflare Tunnel Write"},
        {"id": "g2", "name": "Access: Apps and Policies Write"},
        {"id": "g3", "name": "Access: Service Tokens Write"},
        {"id": "g4", "name": "Access: Organizations, Identity Providers, and Groups Write"},
        {"id": "g5", "name": "Zero Trust Write"},
        # Device Posture intentionally absent → reported missing
    ]
    selected, missing = select_groups(catalogue)
    ids = {g["id"] for g in selected}
    assert {"g1", "g2", "g3", "g4", "g5"}.issubset(ids)
    assert any("Device Posture" in m for m in missing)


# ── AccessManager composition ─────────────────────────────────────────────


def test_ensure_device_enrollment_creates_non_identity_policy(monkeypatch):
    c = CFClient(account_id="acct", api_token="tok")
    mgr = AccessManager(c)
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET" and path.endswith("/access/policies"):
            return []
        if method == "POST" and path.endswith("/access/policies"):
            return {"id": "pol1", **(body or {})}
        if method == "GET" and path.endswith("/access/apps"):
            return []
        if method == "POST" and path.endswith("/access/apps"):
            return {"id": "app1", **(body or {})}
        return {}

    monkeypatch.setattr(mgr, "_api", fake_api)
    result = mgr.ensure_device_enrollment("tokid")
    assert result == {"policy_id": "pol1", "app_id": "app1"}
    # the enrollment policy MUST be non_identity (Service Auth), not allow
    pol_post = next(c for c in calls if c[0] == "POST" and c[1].endswith("/access/policies"))
    assert pol_post[2]["decision"] == "non_identity"
    assert pol_post[2]["include"] == [{"service_token": {"token_id": "tokid"}}]
    # attached to the reserved type=warp app
    app_post = next(c for c in calls if c[0] == "POST" and c[1].endswith("/access/apps"))
    assert app_post[2]["type"] == "warp"


def test_access_manager_exposes_all_mixins():
    c = CFClient(account_id="acct", api_token="tok")
    mgr = AccessManager(c)
    # one representative method from each mixin must be present
    for method in (
        "list_applications",  # apps
        "list_identity_providers",  # identity
        "list_service_tokens",  # net
        "ensure_infra_target",  # infra
        "ensure_ssh_gateway_ca",  # infra
        "set_serial_list_items",  # infra
    ):
        assert callable(getattr(mgr, method))


# ── models round-trips ────────────────────────────────────────────────────


def test_tunnel_from_api_counts_active_connections():
    class _Conn:
        def __init__(self, pending):
            self.is_pending_reconnect = pending

    class _Raw:
        id = "tid"
        name = "n"
        status = "healthy"
        created_at = None
        deleted_at = None
        connections = [_Conn(False), _Conn(True), _Conn(False)]

    t = Tunnel.from_api(_Raw())
    assert t.conns_active == 2


def test_service_token_from_api_dict_like():
    class _Raw:
        id = "sid"
        name = "admin"
        client_id = "cid"
        client_secret = "secret"
        duration = "8760h"
        expires_at = None

    st = ServiceToken.from_api(_Raw())
    assert st.client_id == "cid"
    assert st.client_secret == "secret"


def test_infra_target_from_api_dict_ip():
    from sddc.cloudflare.access_infra import _Obj

    raw = _Obj({"id": "t1", "hostname": "abc123", "ip": {"ipv4": {"ip_addr": "10.9.9.9"}}})
    it = InfraTarget.from_api(raw)
    assert it.hostname == "abc123"
    assert it.ip["ipv4"]["ip_addr"] == "10.9.9.9"


# ── SDK surface (catches a 4->5 resource rename) ──────────────────────────


def test_sdk_zero_trust_surface_resolves():
    """Every SDK attribute chain the managers call must resolve on the pinned SDK.

    These are lazy resource accessors, so reading them makes no network call;
    an AttributeError here means the installed cloudflare SDK renamed something.
    """
    c = CFClient(account_id="acct", api_token="tok")
    sdk = c.sdk
    chains = [
        "zones.list",
        "dns.records.list",
        "turnstile.widgets.list",
        "workers.scripts.list",
        "zero_trust.access.service_tokens.list",
        "zero_trust.access.applications.list",
        "zero_trust.access.applications.policies.list",
        "zero_trust.access.groups.list",
        "zero_trust.identity_providers.list",
        "zero_trust.tunnels.cloudflared.list",
        "zero_trust.tunnels.cloudflared.token.get",
        "zero_trust.tunnels.cloudflared.configurations.update",
        "zero_trust.networks.routes.list",
        "zero_trust.access.logs.access_requests.list",
    ]
    missing = []
    for chain in chains:
        obj = sdk
        try:
            for attr in chain.split("."):
                obj = getattr(obj, attr)
        except AttributeError:
            missing.append(chain)
    assert not missing, f"SDK is missing expected resource paths: {missing}"
