"""WARP profile resolution: system path, no age-store dependency.

Pins the de-aged model: `warp up` resolves the profile from the root-owned
SYSTEM path (falling back to the legacy per-user home), never the age vault, and
`warp setup` repairs a partial/failed provisioning state onto the system path.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from sddc.cli import cli
from sddc.commands import warp as warp_mod


def _paths(monkeypatch, tmp_path):
    """Point the module's SYSTEM + home profile paths at tmp dirs."""
    sysdir = tmp_path / "etc-sddc-warp"
    home = tmp_path / "home-warp"
    monkeypatch.setattr(warp_mod, "SYSTEM_WARP_DIR", sysdir)
    monkeypatch.setattr(warp_mod, "SYSTEM_PROFILE_CONF", sysdir / "wgcf-profile.conf")
    monkeypatch.setattr(warp_mod, "WARP_DIR", home)
    monkeypatch.setattr(warp_mod, "PROFILE_CONF", home / "wgcf-profile.conf")
    monkeypatch.setattr(warp_mod, "ACCOUNT_TOML", home / "wgcf-account.toml")
    monkeypatch.setattr(warp_mod, "_ensure_warp_dir", lambda: home.mkdir(parents=True, exist_ok=True))
    return sysdir, home


_PROFILE = "[Interface]\nPrivateKey = SECRETKEY123\nAddress = 172.16.0.2/32\n[Peer]\nEndpoint = e:2408\n"


# ─── resolve_profile_conf ──────────────────────────────────────


def test_resolve_prefers_system_over_home(monkeypatch, tmp_path):
    _sys, home = _paths(monkeypatch, tmp_path)
    warp_mod.SYSTEM_PROFILE_CONF.parent.mkdir(parents=True)
    warp_mod.SYSTEM_PROFILE_CONF.write_text(_PROFILE)
    home.mkdir(parents=True)
    warp_mod.PROFILE_CONF.write_text("home\n")
    assert warp_mod.resolve_profile_conf() == warp_mod.SYSTEM_PROFILE_CONF


def test_resolve_falls_back_to_home(monkeypatch, tmp_path):
    _sys, home = _paths(monkeypatch, tmp_path)
    home.mkdir(parents=True)
    warp_mod.PROFILE_CONF.write_text(_PROFILE)
    assert warp_mod.resolve_profile_conf() == warp_mod.PROFILE_CONF


def test_resolve_returns_system_when_neither_exists(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    assert warp_mod.resolve_profile_conf() == warp_mod.SYSTEM_PROFILE_CONF


# ─── up: no vault, clear setup hint ────────────────────────────


def test_up_errors_with_setup_hint_when_no_profile(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    monkeypatch.setattr(warp_mod, "_assert_uplink_safe_for_warp", lambda: None)
    monkeypatch.setattr(warp_mod, "_nm_connection_active", lambda _n: False)
    # If up ever reached into the age store, this would blow up loudly.
    import sddc.creds as creds

    def _boom(*_a, **_k):
        raise AssertionError("warp up must not read the age credential store")

    monkeypatch.setattr(creds, "get_credential", _boom)

    result = CliRunner().invoke(cli, ["gb10", "warp", "up"])
    assert result.exit_code != 0
    assert "warp setup" in result.output


# ─── setup: idempotency + repair ladder ────────────────────────


def _fake_install(monkeypatch):
    """Stub _install_system_profile to write straight to the SYSTEM path
    (the real one shells `sudo install`)."""

    def _install(text: str) -> None:
        warp_mod.SYSTEM_PROFILE_CONF.parent.mkdir(parents=True, exist_ok=True)
        warp_mod.SYSTEM_PROFILE_CONF.write_text(text)

    monkeypatch.setattr(warp_mod, "_install_system_profile", _install)


def _fake_wgcf(monkeypatch, calls: list[list[str]]):
    def _wgcf(args, *, check=True, input_text=None):
        calls.append(list(args))
        if args[:1] == ["generate"]:
            warp_mod.PROFILE_CONF.parent.mkdir(parents=True, exist_ok=True)
            warp_mod.PROFILE_CONF.write_text(_PROFILE)
        return (0, "", "")

    monkeypatch.setattr(warp_mod, "_wgcf", _wgcf)


def test_setup_noop_when_system_profile_exists(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    warp_mod.SYSTEM_PROFILE_CONF.parent.mkdir(parents=True)
    warp_mod.SYSTEM_PROFILE_CONF.write_text(_PROFILE)
    calls: list[list[str]] = []
    _fake_wgcf(monkeypatch, calls)
    _fake_install(monkeypatch)

    result = CliRunner().invoke(cli, ["gb10", "warp", "setup"])
    assert result.exit_code == 0, result.output
    assert "already configured" in result.output
    assert calls == []  # no register/generate


def test_setup_migrates_legacy_home_profile(monkeypatch, tmp_path):
    _sys, home = _paths(monkeypatch, tmp_path)
    home.mkdir(parents=True)
    warp_mod.PROFILE_CONF.write_text(_PROFILE)
    calls: list[list[str]] = []
    _fake_wgcf(monkeypatch, calls)
    _fake_install(monkeypatch)

    result = CliRunner().invoke(cli, ["gb10", "warp", "setup"])
    assert result.exit_code == 0, result.output
    assert "migrated" in result.output
    assert warp_mod.SYSTEM_PROFILE_CONF.read_text() == _PROFILE
    assert calls == []  # migration, not a fresh generate


def test_setup_account_only_generates_and_installs(monkeypatch, tmp_path):
    _sys, home = _paths(monkeypatch, tmp_path)
    home.mkdir(parents=True)
    warp_mod.ACCOUNT_TOML.write_text("account\n")  # account, but no profile anywhere
    calls: list[list[str]] = []
    _fake_wgcf(monkeypatch, calls)
    _fake_install(monkeypatch)

    result = CliRunner().invoke(cli, ["gb10", "warp", "setup"])
    assert result.exit_code == 0, result.output
    # Repairs the account-only state: generate (NOT register), then install.
    assert ["generate"] in calls
    assert ["register"] not in calls
    assert warp_mod.SYSTEM_PROFILE_CONF.read_text() == _PROFILE


def test_setup_full_register_and_generate(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    calls: list[list[str]] = []
    _fake_wgcf(monkeypatch, calls)
    _fake_install(monkeypatch)

    result = CliRunner().invoke(cli, ["gb10", "warp", "setup"])
    assert result.exit_code == 0, result.output
    assert ["register"] in calls and ["generate"] in calls
    assert warp_mod.SYSTEM_PROFILE_CONF.exists()


# ─── status: private key redaction ─────────────────────────────


def _stub_status_probes(monkeypatch):
    """Silence status's nmcli/curl probes so only the config-print path matters."""

    def _run(argv, check=True, timeout=30, input_text=None):
        return (1, "", "")  # NM absent / no trace; status still prints the config

    monkeypatch.setattr(warp_mod, "_run", _run)


def test_status_redacts_private_key_by_default(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    warp_mod.SYSTEM_PROFILE_CONF.parent.mkdir(parents=True)
    warp_mod.SYSTEM_PROFILE_CONF.write_text(_PROFILE)
    _stub_status_probes(monkeypatch)

    result = CliRunner().invoke(cli, ["gb10", "warp", "status"])
    assert result.exit_code == 0, result.output
    assert "[REDACTED]" in result.output
    assert "SECRETKEY123" not in result.output


def test_status_show_secrets_reveals_key(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    warp_mod.SYSTEM_PROFILE_CONF.parent.mkdir(parents=True)
    warp_mod.SYSTEM_PROFILE_CONF.write_text(_PROFILE)
    _stub_status_probes(monkeypatch)

    result = CliRunner().invoke(cli, ["gb10", "warp", "status", "--show-secrets"])
    assert result.exit_code == 0, result.output
    assert "SECRETKEY123" in result.output
    assert "[REDACTED]" not in result.output


def test_redact_profile_masks_only_private_key():
    redacted = warp_mod._redact_profile(_PROFILE)
    assert "SECRETKEY123" not in redacted
    assert "Address = 172.16.0.2/32" in redacted  # non-secret fields survive
    assert "Endpoint = e:2408" in redacted


def test_read_profile_text_reads_plain_file(tmp_path):
    p = tmp_path / "wgcf-profile.conf"
    p.write_text(_PROFILE)
    assert warp_mod._read_profile_text(p) == _PROFILE
    assert warp_mod._read_profile_text(Path(tmp_path / "missing.conf")) is None
