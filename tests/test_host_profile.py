"""sddc-cli host-profile detection: identity-authoritative, fail-closed.

Hardware is faked by monkeypatching the identity primitives (the in-process
seam); no production env var can elevate a host to gb10. The reconciliation
logic mirrors meeting-scribe's host_profile module so the two services classify
the same box identically.
"""

from __future__ import annotations

import pytest

from sddc import host_profile as hp
from sddc.host_profile import GB10, LINUX_SERVER, MACOS, HostProfileError


@pytest.fixture(autouse=True)
def _clear_cache_and_env(monkeypatch):
    monkeypatch.delenv("SDDC_HOST_PROFILE", raising=False)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: None)
    hp.reset_host_profile_cache()
    yield
    hp.reset_host_profile_cache()


def _fake_identity(monkeypatch, name):
    monkeypatch.setattr(hp, "_identity_profile", lambda: name)
    hp.reset_host_profile_cache()


def test_identity_gb10(monkeypatch):
    _fake_identity(monkeypatch, GB10)
    assert hp.host_profile_name() == GB10
    assert hp.is_gb10() is True


def test_identity_linux_server(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    assert hp.host_profile_name() == LINUX_SERVER
    assert hp.is_gb10() is False


def test_env_may_reduce_gb10_to_linux_server(monkeypatch):
    _fake_identity(monkeypatch, GB10)
    monkeypatch.setenv("SDDC_HOST_PROFILE", LINUX_SERVER)
    hp.reset_host_profile_cache()
    assert hp.host_profile_name() == LINUX_SERVER


def test_env_cannot_elevate_to_gb10(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setenv("SDDC_HOST_PROFILE", GB10)
    hp.reset_host_profile_cache()
    with pytest.raises(HostProfileError, match="refusing to select gb10"):
        hp.host_profile_name()


def test_file_env_disagreement_is_hard_error(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: LINUX_SERVER)
    monkeypatch.setenv("SDDC_HOST_PROFILE", MACOS)
    hp.reset_host_profile_cache()
    with pytest.raises(HostProfileError, match="disagreement"):
        hp.host_profile_name()


def test_unknown_profile_value_rejected(monkeypatch):
    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setenv("SDDC_HOST_PROFILE", "raspberrypi")
    hp.reset_host_profile_cache()
    with pytest.raises(HostProfileError, match="unknown host profile"):
        hp.host_profile_name()


def test_require_host_allows_matching(monkeypatch):
    _fake_identity(monkeypatch, GB10)
    assert hp.require_host(GB10, feature="sddc gb10 provision") == GB10


def test_require_host_blocks_mismatch(monkeypatch):
    import click

    _fake_identity(monkeypatch, LINUX_SERVER)
    with pytest.raises(click.ClickException, match="requires host profile gb10"):
        hp.require_host(GB10, feature="sddc gb10 provision")


def test_require_host_surfaces_misconfig_as_clean_error(monkeypatch):
    import click

    _fake_identity(monkeypatch, LINUX_SERVER)
    monkeypatch.setenv("SDDC_HOST_PROFILE", GB10)  # elevation -> HostProfileError
    hp.reset_host_profile_cache()
    with pytest.raises(click.ClickException, match="refusing to select gb10"):
        hp.require_host(GB10, LINUX_SERVER)
