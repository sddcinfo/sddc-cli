"""Console host-applicability gate: appliance-only routes 403 off gb10.

Server-side enforcement, not just app.js hiding, since a hidden card is still a
reachable URL. The committed GB10_ONLY_PREFIXES matrix is matched segment-aware
so the host-neutral /api/admin/host-profile endpoint is never caught by the
/api/admin/host prefix. Hardware is faked via the host_profile identity seam.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sddc import host_profile as hp
from sddc.admin_console import host_gate, jobs
from sddc.admin_console.app import build_app
from tests.conftest import pin_host_profile as _force_profile


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    monkeypatch.setattr(jobs, "_systemd_run", lambda unit, argv: (0, "", ""))
    monkeypatch.setattr(jobs.systemd_user, "show", lambda unit, *p: {"ActiveState": "active"})


GB10_ONLY = [
    "/api/admin/gpu/status",
    "/api/admin/gpu/mode",
    "/api/admin/imagegen/status",
    "/api/admin/host/status",
    "/api/admin/splat/status",
    "/api/admin/radio",
    "/api/admin/provision/status",
    "/api/admin/remote/status",
    "/api/admin/versions/status",
    "/api/admin/update/status",
    "/api/admin/wan/state",
    "/api/admin/warp/status",
]
HOST_NEUTRAL = [
    "/api/admin/host-profile",
    "/api/admin/system/status",
    "/api/admin/security/status",
    "/api/admin/ppt/status",
    "/api/admin/k3s/topology",
    "/api/admin/jobs",
]


@pytest.mark.parametrize("path", GB10_ONLY)
def test_gb10_only_paths_classified(path):
    assert host_gate.is_gb10_only_path(path) is True


@pytest.mark.parametrize("path", HOST_NEUTRAL)
def test_host_neutral_paths_not_gated(path):
    assert host_gate.is_gb10_only_path(path) is False


def test_host_prefix_is_segment_aware():
    # /api/admin/host gates itself and sub-paths, but NOT /api/admin/host-profile.
    assert host_gate.is_gb10_only_path("/api/admin/host") is True
    assert host_gate.is_gb10_only_path("/api/admin/host/apt-ensure") is True
    assert host_gate.is_gb10_only_path("/api/admin/host-profile") is False


@pytest.mark.parametrize("path", GB10_ONLY)
def test_gb10_only_403_on_linux_server_even_when_authed(monkeypatch, admin_realm, path):
    # An appliance-only route is refused server-side off gb10 even for a
    # signed-in admin: host-applicability beats auth, so a hidden card cannot be
    # reached by direct HTTP.
    _force_profile(monkeypatch, hp.LINUX_SERVER)
    client = TestClient(build_app(), base_url="https://testserver")
    assert client.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    resp = client.get(path)
    assert resp.status_code == 403
    assert resp.json().get("error") == "host_unavailable"
    assert resp.json().get("profile") == "linux-server"


@pytest.mark.parametrize("path", GB10_ONLY)
def test_gb10_only_reachable_on_gb10(monkeypatch, path):
    # On gb10 the middleware passes; the route's own gate then answers (401
    # without a cookie for GETs, 405 for the POST-only mode route). The
    # invariant: never a host_unavailable 403 on the appliance.
    _force_profile(monkeypatch, hp.GB10)
    client = TestClient(build_app(), base_url="https://testserver")
    resp = client.get(path)
    assert resp.status_code != 403


def test_host_profile_endpoint_reports_profile(monkeypatch, admin_realm):
    _force_profile(monkeypatch, hp.LINUX_SERVER)
    client = TestClient(build_app(), base_url="https://testserver")
    assert client.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    body = client.get("/api/admin/host-profile").json()
    assert body["profile"] == "linux-server"
    assert body["is_gb10"] is False
    assert "/api/admin/radio" in body["gb10_only_prefixes"]


def test_host_profile_endpoint_needs_auth_not_host(monkeypatch):
    # host-profile is auth-gated but NOT host-gated: 401 without a cookie off
    # gb10, never a host_unavailable 403 (the frontend needs it to decide cards).
    _force_profile(monkeypatch, hp.LINUX_SERVER)
    client = TestClient(build_app(), base_url="https://testserver")
    resp = client.get("/api/admin/host-profile")
    assert resp.status_code == 401
