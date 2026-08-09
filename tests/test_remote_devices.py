"""Tests for the admin-console remote device-list diagnostic (`_devices`)."""

from __future__ import annotations

import sddc.cloudflare as cf
from sddc.admin_console.routes import remote as rr


def test_no_credentials(monkeypatch):
    def boom():
        raise RuntimeError("No Cloudflare credentials")

    monkeypatch.setattr(cf, "get_client", boom)
    devices, error = rr._devices()
    assert devices == [] and error == "no_credentials"


def test_cf_api_error(monkeypatch):
    monkeypatch.setattr(cf, "get_client", lambda: object())
    monkeypatch.setattr(cf, "AccessManager", lambda _c: object())

    def boom(_mgr):
        raise RuntimeError("403 forbidden")

    monkeypatch.setattr(rr._admin, "list_boxes", boom)
    devices, error = rr._devices()
    assert devices == [] and error.startswith("cf_error")


def test_lists_boxes_on_success(monkeypatch):
    monkeypatch.setattr(cf, "get_client", lambda: object())
    monkeypatch.setattr(cf, "AccessManager", lambda _c: object())
    monkeypatch.setattr(rr._admin, "list_boxes", lambda _m: [{"tag": "33CXM94", "calling_in": True}])
    devices, error = rr._devices()
    assert error is None
    assert devices == [{"tag": "33CXM94", "calling_in": True}]
