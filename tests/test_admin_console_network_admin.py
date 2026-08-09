"""Tests for the network-admin grant/revoke client (the :4443 -> :4480 hop that
turns a console login into NAT + SSH for the caller's IP)."""

from __future__ import annotations

import httpx
import pytest

from sddc.admin_console import network_admin


class _Resp:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code


@pytest.fixture(autouse=True)
def _default_ops(monkeypatch):
    monkeypatch.delenv("SDDC_ADMIN_WAN_OPS_URL", raising=False)


def test_grant_posts_ip_to_loopback(monkeypatch):
    seen: dict = {}

    def _post(url, json=None, timeout=None):
        seen["url"] = url
        seen["json"] = json
        return _Resp(200)

    monkeypatch.setattr(network_admin.httpx, "post", _post)
    assert network_admin.grant("10.42.0.55") is True
    assert seen["url"] == "http://127.0.0.1:4480/api/admin/network-admin/grant"
    assert seen["json"] == {"ip": "10.42.0.55"}


def test_revoke_posts_ip(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(
        network_admin.httpx,
        "post",
        lambda url, json=None, timeout=None: (seen.update(url=url, json=json), _Resp(200))[1],
    )
    assert network_admin.revoke("10.42.0.55") is True
    assert seen["url"].endswith("/api/admin/network-admin/revoke")
    assert seen["json"] == {"ip": "10.42.0.55"}


def test_loopback_and_empty_ip_are_skipped(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(
        network_admin.httpx,
        "post",
        lambda *a, **k: called.__setitem__("n", called["n"] + 1) or _Resp(200),
    )
    assert network_admin.grant("127.0.0.1") is False
    assert network_admin.grant(None) is False
    assert network_admin.grant("") is False
    assert called["n"] == 0  # never hit the daemon for a non-routable IP


def test_grant_swallows_transport_error(monkeypatch):
    def _boom(*a, **k):
        raise httpx.ConnectError("net daemon down")

    monkeypatch.setattr(network_admin.httpx, "post", _boom)
    assert network_admin.grant("10.42.0.55") is False  # logged, not raised


def test_grant_treats_4xx_as_failure(monkeypatch):
    monkeypatch.setattr(network_admin.httpx, "post", lambda *a, **k: _Resp(404))
    assert network_admin.grant("10.42.0.55") is False


def test_revoke_all_posts_no_body(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(
        network_admin.httpx,
        "post",
        lambda url, timeout=None: (seen.update(url=url), _Resp(200))[1],
    )
    assert network_admin.revoke_all() is True
    assert seen["url"].endswith("/api/admin/network-admin/revoke-all")


def test_ops_base_honors_override(monkeypatch):
    monkeypatch.setenv("SDDC_ADMIN_WAN_OPS_URL", "http://127.0.0.1:9999/")
    seen: dict = {}
    monkeypatch.setattr(
        network_admin.httpx,
        "post",
        lambda url, json=None, timeout=None: (seen.update(url=url), _Resp(200))[1],
    )
    network_admin.grant("10.42.0.55")
    assert seen["url"] == "http://127.0.0.1:9999/api/admin/network-admin/grant"
