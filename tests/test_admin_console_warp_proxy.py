"""Tests for the WARP reverse-proxy route.

WARP egress is wgcf, driven by the meeting-scribe net daemon. The console gates
with its own auth, then forwards ``/api/admin/warp/*`` to the daemon's loopback
ops listener (127.0.0.1, no token), exactly like ``wan_proxy``. Pins: auth gate,
path/method/body forwarding to 127.0.0.1 only, the WARP-specific slow read
timeout (up/license run a ~45s gated CLI), and a 502 (never a hang) when the
loopback listener is down.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from sddc.admin_console import jobs
from sddc.admin_console.app import build_app
from sddc.admin_console.routes import warp_proxy


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, gb10_host):
    # gb10_host pins the appliance profile: /api/admin/warp/* is gb10-only, so
    # off-box the host gate 403s ahead of the auth gate this file is pinning.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    monkeypatch.setattr(jobs, "_systemd_run", lambda unit, argv: (0, "", ""))
    monkeypatch.setattr(jobs.systemd_user, "show", lambda unit, *p: {"ActiveState": "active"})


@pytest.fixture
def client(admin_realm):
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    return c


def test_proxy_requires_auth():
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.get("/api/admin/warp/status").status_code == 401


class _FakeResp:
    def __init__(self, status, content, content_type="application/json"):
        self.status_code = status
        self.content = content
        self.headers = {"content-type": content_type}


class _FakeClient:
    """Records the forwarded request + the timeout, returns a canned response."""

    captured: dict = {}

    def __init__(self, *a, **k):
        _FakeClient.captured["timeout"] = k.get("timeout")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, method, url, params=None, content=None, headers=None):
        _FakeClient.captured.update(
            {
                "method": method,
                "url": url,
                "params": dict(params or {}),
                "content": content,
                "headers": headers or {},
            }
        )
        return _FakeResp(200, b'{"ok": true}')


def test_proxy_forwards_status_to_loopback(client, monkeypatch):
    monkeypatch.setattr(warp_proxy.httpx, "AsyncClient", _FakeClient)
    r = client.get("/api/admin/warp/status")
    assert r.status_code == 200 and r.json() == {"ok": True}
    cap = _FakeClient.captured
    assert cap["method"] == "GET"
    assert cap["url"] == "http://127.0.0.1:4480/api/admin/warp/status"
    # The console cookie is never forwarded (separate realm).
    assert "cookie" not in {k.lower() for k in cap["headers"]}


def test_proxy_forwards_license_body(client, monkeypatch):
    monkeypatch.setattr(warp_proxy.httpx, "AsyncClient", _FakeClient)
    r = client.post("/api/admin/warp/license", json={"license_key": "x"})
    assert r.status_code == 200
    cap = _FakeClient.captured
    assert cap["method"] == "POST"
    assert cap["url"].endswith("/api/admin/warp/license")
    assert b'"license_key"' in cap["content"]


def test_proxy_uses_slow_read_timeout(client, monkeypatch):
    """up/down/license run the gated CLI (~45s); the read timeout must cover it,
    not the short status timeout, or a real mutation 502s mid-flight."""
    monkeypatch.setattr(warp_proxy.httpx, "AsyncClient", _FakeClient)
    client.post("/api/admin/warp/up", json={"confirm": True})
    timeout = _FakeClient.captured["timeout"]
    assert timeout.read >= 45.0


def test_proxy_502_when_loopback_down(client, monkeypatch):
    class _Boom:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, *a, **k):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(warp_proxy.httpx, "AsyncClient", _Boom)
    r = client.get("/api/admin/warp/status")
    assert r.status_code == 502 and r.json()["error"] == "warp_ops_unreachable"


def test_proxy_target_override(monkeypatch):
    monkeypatch.setenv("SDDC_ADMIN_WAN_OPS_URL", "http://127.0.0.1:9999/")
    assert warp_proxy._ops_base() == "http://127.0.0.1:9999"
