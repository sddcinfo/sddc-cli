"""Tests for `sddc gb10 ensure-lifeline` (console-first, non-fatal lifeline)."""

from __future__ import annotations

from click.testing import CliRunner

from sddc.commands import gb10_lifeline


def _which_all(monkeypatch):
    # cloudflared + sddc "present" AND a modern cloudflared so
    # _ensure_cloudflared short-circuits without an apt round-trip.
    monkeypatch.setattr(gb10_lifeline.shutil, "which", lambda c: f"/usr/bin/{c}")
    monkeypatch.setattr(gb10_lifeline, "_cloudflared_supports_token_file", lambda: True)


def test_stale_cloudflared_is_upgraded_not_skipped(monkeypatch):
    """A present-but-too-old cloudflared (no --token-file) must be upgraded, not
    skipped: leaving it would crashloop the connector forever."""
    monkeypatch.setattr(gb10_lifeline.shutil, "which", lambda c: f"/usr/bin/{c}")
    monkeypatch.setattr(gb10_lifeline, "_cloudflared_supports_token_file", lambda: False)
    ran: list[str] = []
    monkeypatch.setattr(gb10_lifeline, "_sh", lambda cmd, *, timeout: ran.append(cmd) or True)
    assert gb10_lifeline._ensure_cloudflared() is True
    assert any("apt-get install -y cloudflared" in c for c in ran)


def test_modern_cloudflared_short_circuits(monkeypatch):
    monkeypatch.setattr(gb10_lifeline.shutil, "which", lambda c: f"/usr/bin/{c}")
    monkeypatch.setattr(gb10_lifeline, "_cloudflared_supports_token_file", lambda: True)
    ran: list[str] = []
    monkeypatch.setattr(gb10_lifeline, "_sh", lambda cmd, *, timeout: ran.append(cmd) or True)
    assert gb10_lifeline._ensure_cloudflared() is True
    assert ran == []  # no apt work when a modern cloudflared is already present


def test_console_installed_before_remote_and_nonfatal(monkeypatch):
    calls: list[str] = []

    def fake_sh(cmd, *, timeout):
        calls.append(cmd)
        if "remote bootstrap" in cmd:
            return False  # best-effort step fails; must NOT fail the lifeline
        return True  # admin install + healthz succeed

    _which_all(monkeypatch)
    monkeypatch.setattr(gb10_lifeline, "_sh", fake_sh)
    r = CliRunner().invoke(gb10_lifeline.ensure_lifeline, [])
    assert r.exit_code == 0, r.output
    ai = next(i for i, c in enumerate(calls) if "admin install" in c)
    rb = next(i for i, c in enumerate(calls) if "remote bootstrap" in c)
    assert ai < rb  # the priority console install goes first


def test_degraded_exit_when_console_down(monkeypatch):
    def fake_sh(cmd, *, timeout):
        if "admin install" in cmd or "healthz" in cmd:
            return False  # console never comes up
        return True

    _which_all(monkeypatch)
    monkeypatch.setattr(gb10_lifeline, "_sh", fake_sh)
    r = CliRunner().invoke(gb10_lifeline.ensure_lifeline, [])
    assert r.exit_code != 0
    assert "degraded" in r.output.lower()
