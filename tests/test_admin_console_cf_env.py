"""Tests for the admin-console Cloudflare env-file reconcile (device listing)."""

from __future__ import annotations

import stat

import pytest

from sddc.admin_console import cf_env


@pytest.fixture
def envfile(tmp_path, monkeypatch):
    p = tmp_path / "cloudflare.env"
    monkeypatch.setattr(cf_env, "env_file", lambda: p)
    monkeypatch.setattr(cf_env.systemd_user, "is_active", lambda _u: False)
    return p


def test_not_admin_removes_stale_file(envfile, monkeypatch):
    envfile.write_text("CLOUDFLARE_API_TOKEN=stale\n")
    monkeypatch.setattr(cf_env, "_role", lambda: "support")
    res = cf_env.reconcile(restart=False)
    assert res["reason"] == "not_admin" and res["written"] is False
    assert not envfile.exists()  # stale secret purged off a non-admin box


def test_incomplete_creds_writes_nothing(envfile, monkeypatch):
    envfile.write_text("x\n")
    monkeypatch.setattr(cf_env, "_role", lambda: "admin")
    monkeypatch.setattr(cf_env, "_resolve_creds", lambda: {"CLOUDFLARE_API_TOKEN": "t"})  # no account id
    res = cf_env.reconcile(restart=False)
    assert res["reason"] == "incomplete_creds"
    assert not envfile.exists()


def test_token_tuple_written_0600(envfile, monkeypatch):
    monkeypatch.setattr(cf_env, "_role", lambda: "admin")
    monkeypatch.setattr(cf_env, "_resolve_creds", lambda: {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"})
    res = cf_env.reconcile(restart=False)
    assert res["written"] and res["auth"] == "CLOUDFLARE_API_TOKEN"
    assert stat.S_IMODE(envfile.stat().st_mode) == 0o600
    body = envfile.read_text()
    assert "CLOUDFLARE_API_TOKEN=t" in body and "CLOUDFLARE_ACCOUNT_ID=a" in body
    assert "CLOUDFLARE_API_KEY" not in body


def test_global_key_tuple_written(envfile, monkeypatch):
    monkeypatch.setattr(cf_env, "_role", lambda: "admin")
    monkeypatch.setattr(
        cf_env,
        "_resolve_creds",
        lambda: {"CLOUDFLARE_API_KEY": "k", "CLOUDFLARE_EMAIL": "e", "CLOUDFLARE_ACCOUNT_ID": "a"},
    )
    res = cf_env.reconcile(restart=False)
    assert res["written"] and res["auth"] == "CLOUDFLARE_API_KEY"
    assert "CLOUDFLARE_EMAIL=e" in envfile.read_text()


def test_try_restart_only_when_active(envfile, monkeypatch):
    calls = []
    monkeypatch.setattr(cf_env, "_role", lambda: "admin")
    monkeypatch.setattr(cf_env, "_resolve_creds", lambda: {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"})
    monkeypatch.setattr(cf_env.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(cf_env.systemd_user, "systemctl", lambda *a: calls.append(a) or (0, "", ""))
    res = cf_env.reconcile(restart=True)
    assert res["restarted"] is True
    assert any(a[0] == "try-restart" for a in calls)
