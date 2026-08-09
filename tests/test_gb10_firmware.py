"""Tests for `sddc gb10 firmware` (host firmware/driver updates via fwupd + LVFS)."""

from __future__ import annotations

import json

from click.testing import CliRunner

import sddc.cli  # noqa: F401 - ensures the group is registered under `sddc gb10`
from sddc.commands import gb10_firmware

_UPGRADES_JSON = json.dumps(
    {
        "Devices": [
            {
                "Name": "Embedded Controller",
                "Version": "0x01000800",
                "Flags": ["updatable", "needs-reboot"],
                "Releases": [{"Version": "0x01000a00", "Urgency": "high"}],
            },
            {
                "Name": "UEFI Device Firmware",
                "Version": "2.1.0",
                "Flags": ["updatable", "needs-reboot"],
                "Releases": [{"Version": "3.0.0"}],
            },
        ]
    }
)


def _fake_runner(calls, *, upgrades_json=_UPGRADES_JSON, update_rc=0):
    """Build a fake `_run_remote` recording cmds and faking fwupd responses."""

    def _run(host, user, key, cmd, *, check=True, timeout=300):
        calls.append(cmd)
        if "command -v fwupdmgr" in cmd:
            return 0, "/usr/bin/fwupdmgr", ""
        if "refresh" in cmd:
            return 0, "Successfully downloaded new metadata", ""
        if "get-upgrades --json" in cmd:
            # rc=2 (nothing-to-do) is normalized to an empty device list.
            return (2, "", "") if not upgrades_json else (0, upgrades_json, "")
        if "get-upgrades" in cmd:
            return 0, "Embedded Controller ...", ""
        if "get-devices" in cmd:
            return 0, "Dell Inc. ...", ""
        if "fwupdmgr update" in cmd:
            return update_rc, "Successfully installed firmware", ""
        if "reboot" in cmd:
            return 0, "", ""
        return 0, "", ""

    return _run


def test_status_summarizes_pending_upgrades(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls))
    result = CliRunner().invoke(gb10_firmware.status, [])
    assert result.exit_code == 0, result.output
    assert "0x01000800 → 0x01000a00" in result.output
    assert "2.1.0 → 3.0.0" in result.output
    assert "[reboot]" in result.output
    # Read-only: status must never invoke an update or reboot.
    assert not any("fwupdmgr update" in c for c in calls)
    assert not any("systemctl reboot" in c for c in calls)


def test_status_refresh_opt_in(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls))
    # Without --refresh, no metadata refresh runs.
    CliRunner().invoke(gb10_firmware.status, [])
    assert not any("refresh" in c for c in calls)
    calls.clear()
    CliRunner().invoke(gb10_firmware.status, ["--refresh"])
    assert any("refresh" in c for c in calls)


def test_status_nothing_to_do(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls, upgrades_json=""))
    result = CliRunner().invoke(gb10_firmware.status, [])
    assert result.exit_code == 0, result.output
    assert "no pending firmware upgrades" in result.output.lower()


def test_apply_stages_without_reboot_by_default(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls))
    result = CliRunner().invoke(gb10_firmware.apply, [])
    assert result.exit_code == 0, result.output
    # Refresh runs, then a single staging update - and crucially NO reboot.
    assert any("refresh" in c for c in calls)
    assert any("fwupdmgr update --assume-yes --no-reboot-check" in c for c in calls)
    assert not any("systemctl reboot" in c for c in calls)
    assert "reboot is required" in result.output.lower()


def test_apply_reboot_flag_issues_reboot(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls))
    result = CliRunner().invoke(gb10_firmware.apply, ["--reboot"])
    assert result.exit_code == 0, result.output
    assert any("systemctl reboot" in c for c in calls)
    assert "reboot issued" in result.output.lower()


def test_apply_no_refresh_skips_metadata(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls))
    CliRunner().invoke(gb10_firmware.apply, ["--no-refresh"])
    assert not any("refresh" in c for c in calls)


def test_apply_nothing_to_do_skips_update(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls, upgrades_json=""))
    result = CliRunner().invoke(gb10_firmware.apply, [])
    assert result.exit_code == 0, result.output
    assert "already at the lvfs baseline" in result.output.lower()
    # Nothing pending → no update, no reboot.
    assert not any("fwupdmgr update" in c for c in calls)
    assert not any("systemctl reboot" in c for c in calls)


def test_apply_update_failure_errors(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_firmware, "_run_remote", _fake_runner(calls, update_rc=1))
    result = CliRunner().invoke(gb10_firmware.apply, [])
    assert result.exit_code != 0
    assert "failed" in result.output.lower()


def test_fwupd_ok_treats_nothing_to_do_as_success():
    assert gb10_firmware._fwupd_ok(0)
    assert gb10_firmware._fwupd_ok(2)  # EXIT_CODE_NOTHING_TO_DO
    assert not gb10_firmware._fwupd_ok(1)
    assert not gb10_firmware._fwupd_ok(3)
