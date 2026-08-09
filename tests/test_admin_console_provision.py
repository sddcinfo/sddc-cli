"""Tests for the provision routes (sddc gb10 serve surface).

Pins the status adapter (serve-status JSON -> the card's
``{up, lan_iface, staged_artifacts}`` view), the clients passthrough, the
streamed-action sentinel contract, and backend-failure handling.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sddc.admin_console import jobs, probes, stream
from sddc.admin_console.app import build_app
from sddc.admin_console.routes import provision


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, gb10_host):
    # gb10_host pins the appliance profile: /api/admin/provision/* is gb10-only,
    # so off-box the host gate 403s it before auth and every shape assertion
    # below would be reading a refusal envelope instead of the card's view.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    monkeypatch.setattr(jobs, "_systemd_run", lambda unit, argv: (0, "", ""))
    monkeypatch.setattr(jobs.systemd_user, "show", lambda unit, *p: {"ActiveState": "active"})


@pytest.fixture
def client(admin_realm):
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    return c


_SERVE_STATUS = (
    '{"up": true, "lan": {"iface": "enP7s7", "ip": "10.88.0.1"}, '
    '"pods": [], "artifacts": {"images": 11, "iso_staged": true}}'
)


def test_status_adapts_serve_shape(client, monkeypatch):
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (0, _SERVE_STATUS, ""))
    d = client.get("/api/admin/provision/status").json()
    assert d["up"] is True
    assert d["lan_iface"] == "enP7s7"
    # iso_staged true -> truthy iso object the card reads as "ISO staged".
    assert d["staged_artifacts"]["iso"] == {}


def test_status_iso_not_staged_is_null(client, monkeypatch):
    monkeypatch.setattr(
        probes, "run_text", lambda argv, **k: (0, '{"up": false, "artifacts": {"iso_staged": false}}', "")
    )
    d = client.get("/api/admin/provision/status").json()
    assert d["up"] is False and d["staged_artifacts"]["iso"] is None


def test_status_backend_failure_is_502(client, monkeypatch):
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (1, "", "boom"))
    assert client.get("/api/admin/provision/status").status_code == 502


def test_clients_passthrough(client, monkeypatch):
    monkeypatch.setattr(
        probes, "run_text", lambda argv, **k: (0, '{"clients": [{"mac": "aa:bb", "current_stage": "models"}]}', "")
    )
    d = client.get("/api/admin/provision/clients").json()
    assert d["clients"][0]["mac"] == "aa:bb"


def test_clients_failure_is_empty(client, monkeypatch):
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (1, "", "refused"))
    assert client.get("/api/admin/provision/clients").json() == {"clients": []}


def test_unknown_action_404(client):
    assert client.post("/api/admin/provision/frobnicate").status_code == 404


@pytest.mark.parametrize("action", ["up", "down", "build-images"])
def test_action_streams_with_sentinel(client, monkeypatch, action):
    async def fake_stream(argv):
        assert argv == provision._STREAM_ACTIONS[action]
        yield "staging artifacts...\n"
        yield f"{stream.EXIT_SENTINEL} 0\n"

    monkeypatch.setattr(provision.stream, "stream_readonly", fake_stream)
    r = client.post(f"/api/admin/provision/{action}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "staging artifacts" in r.text
    assert f"{stream.EXIT_SENTINEL} 0" in r.text
