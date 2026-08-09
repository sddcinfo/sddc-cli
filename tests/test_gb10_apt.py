"""Tests for `sddc gb10 apt` (update every package to latest + capture a manifest)."""

from __future__ import annotations

import json

from click.testing import CliRunner

import sddc.cli  # noqa: F401 - registers the group under `sddc gb10`
from sddc.commands import gb10_apt


def _runner(calls, *, installed, arch="arm64"):
    """Fake `_run_remote` driving dpkg/apt-mark responses off `installed`."""

    def _run(host, user, key, cmd, *, check=True, timeout=300):
        calls.append(cmd)
        if cmd.startswith("dpkg-query -W"):
            return 0, "".join(f"{n}\t{v}\n" for n, v in installed.items()), ""
        if "apt-mark showmanual" in cmd:
            return 0, "pkg-a\n", ""
        if cmd == "hostname":
            return 0, "example-gb10", ""
        if "dpkg --print-architecture" in cmd:
            return 0, arch, ""
        if "apt-get" in cmd:
            return 0, "done", ""
        return 0, "", ""

    return _run


def _ensure_runner(calls, *, upgradable):
    """Fake `_run_remote` for the rewritten `ensure` (a plain full-upgrade).

    The only query `ensure` makes is `apt-get -s full-upgrade`; answer it with one
    `Inst ` line per upgradable package and treat every other apt call as ok.
    """
    sim = "".join(f"Inst {n} [1.0] (1.1 Ubuntu:24.04 [arm64])\n" for n in upgradable)

    def _run(host, user, key, cmd, *, check=True, timeout=300):
        calls.append(cmd)
        if "-s full-upgrade" in cmd:
            return 0, sim, ""
        if "apt-get" in cmd:
            return 0, "done", ""
        return 0, "", ""

    return _run


def test_ensure_dry_run_lists_upgrades(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_apt, "_run_remote", _ensure_runner(calls, upgradable=["pkg-a", "pkg-b"]))
    result = CliRunner().invoke(gb10_apt.ensure, ["--remote", "h"])
    assert result.exit_code == 0, result.output
    assert "2 package(s) have an upgrade available" in result.output
    assert "pkg-a" in result.output and "pkg-b" in result.output
    assert "Dry-run" in result.output
    # Dry-run never mutates: it stops before any `full-upgrade -y` apply.
    assert not any("full-upgrade -y" in c for c in calls)


def test_ensure_dry_run_up_to_date(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_apt, "_run_remote", _ensure_runner(calls, upgradable=[]))
    result = CliRunner().invoke(gb10_apt.ensure, ["--remote", "h"])
    assert result.exit_code == 0, result.output
    assert "up to date" in result.output.lower()


def test_ensure_apply_runs_full_upgrade(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gb10_apt, "_run_remote", _ensure_runner(calls, upgradable=["pkg-a", "pkg-b"]))
    result = CliRunner().invoke(gb10_apt.ensure, ["--remote", "h", "--apply"])
    assert result.exit_code == 0, result.output
    # Download phase (resilient, -d) then install phase, both unpinned full-upgrade.
    assert any("full-upgrade -y -d" in c for c in calls)
    # The install phase keeps existing config on conflict so it never blocks.
    assert any("force-confold" in c and "full-upgrade -y" in c for c in calls)
    # Unpinned: no explicit package names ever land on the apt command line.
    assert not any("pkg-a" in c for c in calls)
    assert "every package upgraded" in result.output.lower()


def test_ensure_apply_install_failure_is_reported(monkeypatch):
    calls: list[str] = []

    def _run(host, user, key, cmd, *, check=True, timeout=300):
        calls.append(cmd)
        if "-s full-upgrade" in cmd:
            return 0, "Inst pkg-a [1.0] (1.1 Ubuntu:24.04 [arm64])\n", ""
        if "full-upgrade -y -d" in cmd:  # download succeeds
            return 0, "", ""
        if "full-upgrade -y" in cmd:  # install fails
            return 1, "", "E: dpkg was interrupted"
        return 0, "", ""

    monkeypatch.setattr(gb10_apt, "_run_remote", _run)
    result = CliRunner().invoke(gb10_apt.ensure, ["--remote", "h", "--apply"])
    assert result.exit_code != 0
    assert "full-upgrade failed" in result.output.lower()


def test_capture_writes_manifest(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(gb10_apt, "_run_remote", _runner(calls, installed={"pkg-a": "2.0", "pkg-b": "1.0"}))
    out = tmp_path / "baseline.json"
    result = CliRunner().invoke(gb10_apt.baseline_capture, ["--remote", "h", "--out", str(out)])
    assert result.exit_code == 0, result.output
    data = json.loads(out.read_text())
    assert data["package_count"] == 2
    assert data["packages"]["pkg-a"] == "2.0"
    assert data["arch"] == "arm64"
    assert data["scope"] == "all-installed"


def test_capture_manual_only(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(gb10_apt, "_run_remote", _runner(calls, installed={"pkg-a": "2.0", "pkg-b": "1.0"}))
    out = tmp_path / "baseline.json"
    result = CliRunner().invoke(gb10_apt.baseline_capture, ["--remote", "h", "--manual-only", "--out", str(out)])
    assert result.exit_code == 0, result.output
    data = json.loads(out.read_text())
    # apt-mark showmanual → only pkg-a.
    assert list(data["packages"]) == ["pkg-a"]
    assert data["scope"] == "manual"
