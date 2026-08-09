"""Auth/gating tests for the admin-console app (minimal auth) + the CLI unit."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sddc.admin_console import auth
from sddc.admin_console.app import build_app


@pytest.fixture(autouse=True)
def _console_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))


@pytest.fixture
def client():
    # https so the Secure session cookie is sent back.
    return TestClient(build_app(), base_url="https://testserver")


def test_healthz_no_auth(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_root_unauth_shows_signin_panel(client):
    r = client.get("/")
    assert r.status_code == 200 and "Sign in" in r.text


def test_session_endpoint_reports_unauth(client):
    assert client.get("/api/admin/session").json()["signed_in"] is False


def test_authorize_bad_password_401(client):
    assert client.post("/api/admin/authorize", json={"password": "wrong"}).status_code == 401


def test_form_login_then_shell(client, admin_realm):
    secret = admin_realm
    # Browser-style urlencoded form POST.
    r = client.post("/api/admin/authorize", data={"password": secret})
    assert r.status_code == 200
    assert auth.SESSION_COOKIE in client.cookies
    assert client.get("/api/admin/session").json()["signed_in"] is True
    assert "GB10 Admin" in client.get("/").text


def test_json_login_and_logout(client, admin_realm):
    secret = admin_realm
    assert client.post("/api/admin/authorize", json={"password": secret}).status_code == 200
    assert client.get("/api/admin/session").json()["signed_in"] is True
    assert client.post("/api/admin/logout").status_code == 200
    assert client.get("/api/admin/session").json()["signed_in"] is False


def test_authorize_grants_network_admin(monkeypatch, tmp_path, admin_realm):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    granted: list = []
    revoked: list = []
    from sddc.admin_console import network_admin

    monkeypatch.setattr(network_admin, "grant", lambda ip: granted.append(ip) or True)
    monkeypatch.setattr(network_admin, "revoke", lambda ip: revoked.append(ip) or True)

    c = TestClient(build_app(), base_url="https://testserver")
    secret = admin_realm
    assert c.post("/api/admin/authorize", json={"password": secret}).status_code == 200
    assert len(granted) == 1  # the caller's IP was granted network admin
    # A bad password must NOT grant network admin.
    assert c.post("/api/admin/authorize", json={"password": "wrong"}).status_code == 401
    assert len(granted) == 1
    # Logout revokes the grant.
    assert c.post("/api/admin/logout").status_code == 200
    assert len(revoked) == 1


def test_signed_in_does_not_trust_ipset(monkeypatch, tmp_path):
    # Security guard (P1b): the ipset is a NETWORK grant only; it must never make
    # signed_in() return True. auth.signed_in reads ONLY the cookie.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    import inspect

    src = inspect.getsource(auth.signed_in)
    assert "ipset" not in src and "network_admin" not in src


# ─── CLI unit render ─────────────────────────────────────────────


def test_admin_unit_is_non_reexecing():
    from sddc.commands.gb10_admin import _render_unit

    body = _render_unit()
    assert "gb10 admin _serve" in body
    assert "Type=simple" in body
    assert "sudo -u" not in body


def test_admin_group_registered():
    from click.testing import CliRunner

    import sddc.cli  # noqa: F401
    from sddc.cli import cli

    result = CliRunner().invoke(cli, ["gb10", "admin", "--help"])
    assert result.exit_code == 0
    for verb in ("install", "uninstall", "up", "down", "restart", "status", "logs", "password"):
        assert verb in result.output
