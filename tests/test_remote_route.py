"""Tests for the remote-support console route (enable PIN / status / disable)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sddc.admin_console.app import build_app
from sddc.remote import paths


@pytest.fixture(autouse=True)
def _appliance_host(gb10_host):
    """Every /api/admin/remote/* route is gb10-only, and the console's host gate
    403s those before the auth dependency runs. Without this pin the whole file
    reads refusal envelopes off the appliance, and the "not admin -> 403" case
    below would pass for the wrong reason on any non-gb10 host."""


def _paths_into(tmp_path, monkeypatch, *, registered: bool):
    """Redirect the box-side paths into tmp_path; optionally lay registration."""
    state = tmp_path / "run"
    ssh = tmp_path / "ssh"
    cfg = tmp_path / "cfg"
    monkeypatch.setattr(paths, "TEST_MODE", True)
    monkeypatch.setattr(paths, "STATE_DIR", state)
    monkeypatch.setattr(paths, "SESSION_FILE", state / "session.json")
    monkeypatch.setattr(paths, "LOCK_FILE", state / "ctl.lock")
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "AUTHORIZED_KEYS", ssh / "authorized_keys")
    monkeypatch.setattr(paths, "HOST_KEY", ssh / "host_key")
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg)
    monkeypatch.setattr(paths, "ENROLL_META", cfg / "enroll.json")
    monkeypatch.setattr(paths, "TUNNEL_TOKEN_FILE", cfg / "tunnel-token")
    monkeypatch.setattr(paths, "ADMIN_PUBKEY", cfg / "admin_pubkey")
    if registered:
        cfg.mkdir(parents=True, exist_ok=True)
        ssh.mkdir(parents=True, exist_ok=True)
        (cfg / "enroll.json").write_text('{"hostname": "abc-rs.sddc.info"}\n')
        (cfg / "tunnel-token").write_text("TKN\n")
        (cfg / "admin_pubkey").write_text("ssh-ed25519 ADMINKEY\n")
        (ssh / "host_key").write_text("HOSTKEY\n")


@pytest.fixture
def client(tmp_path, monkeypatch, admin_realm):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    # Route ctl runs in-process against a tmp state dir (TEST_MODE), with the
    # box fully registered (enable refuses an unregistered box by design).
    _paths_into(tmp_path, monkeypatch, registered=True)
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    return c


@pytest.fixture
def unregistered_client(tmp_path, monkeypatch, admin_realm):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    _paths_into(tmp_path, monkeypatch, registered=False)
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    return c


def test_status_inactive_initially(client):
    r = client.get("/api/admin/remote/status")
    assert r.status_code == 200
    assert r.json()["support"]["active"] is False


def test_enable_returns_pin_and_activates(client):
    r = client.post("/api/admin/remote/enable", json={"ttl": 600})
    assert r.status_code == 200
    pin = r.json()["pin"]
    assert pin.isdigit() and len(pin) == 6
    st = client.get("/api/admin/remote/status").json()
    assert st["support"]["active"] is True


def test_disable_clears(client):
    client.post("/api/admin/remote/enable", json={})
    client.post("/api/admin/remote/disable", json={})
    st = client.get("/api/admin/remote/status").json()
    assert st["support"]["active"] is False


def test_enable_refuses_unregistered_box(unregistered_client):
    """The field bug: enable minted a PIN for a box with no tunnel behind it.
    The route must refuse with a customer-facing reason instead."""
    r = unregistered_client.post("/api/admin/remote/enable", json={})
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "not_enrolled"
    assert "bootstrap.sh" in body["detail"]
    assert "pin" not in body
    # and nothing was armed
    st = unregistered_client.get("/api/admin/remote/status").json()
    assert st["support"]["active"] is False


def test_status_reports_registration_health(client):
    """The card can explain WHY support is off: status carries enrolled +
    units_installed alongside the session snapshot."""
    st = client.get("/api/admin/remote/status").json()
    assert st["support"]["enrolled"] is True
    assert st["support"]["units_installed"] is True
    assert st["support"]["hostname"] == "abc-rs.sddc.info"


def test_connect_command_admin_only(client, tmp_path, monkeypatch):
    from sddc.remote import admin

    # not admin -> 403 (override BOTH role sources: per-user dir + system marker)
    monkeypatch.setattr(admin, "ADMIN_DIR", tmp_path / "noadmin")
    monkeypatch.setattr(paths, "ROLE_FILE", tmp_path / "no-system-role")
    r = client.post("/api/admin/remote/connect-command", json={"tag": "ABC", "pin": "1234"})
    assert r.status_code == 403
    # Pin WHY it refused: the route's own role check, not the host gate.
    assert r.json()["error"] == "not_admin"
    # admin role -> returns the connect command + the PIN echoed back
    adir = tmp_path / "admin"
    adir.mkdir()
    (adir / "role").write_text("admin\n")
    monkeypatch.setattr(admin, "ADMIN_DIR", adir)
    r = client.post("/api/admin/remote/connect-command", json={"tag": "ABC", "pin": "1234"})
    assert r.status_code == 200
    body = r.json()
    assert body["command"] == "sddc remote admin connect ABC"
    assert body["pin"] == "1234"
    assert body["hostname"] == "abc-rs.sddc.info"


def test_routes_require_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    monkeypatch.setattr(paths, "TEST_MODE", True)
    c = TestClient(build_app(), base_url="https://testserver")
    # no auth cookie -> 401
    assert c.get("/api/admin/remote/status").status_code == 401
