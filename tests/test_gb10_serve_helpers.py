"""Tests for gb10_serve helpers: repo resolution, isolation preflight, ISO detect.

Hermetic: monkeypatches Path.home / subprocess; no real network or hardware.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import sddc.cli  # noqa: F401  (resolve circular import per repo convention)
from sddc.commands import gb10_serve_common, gb10_serve_iso, gb10_serve_net
from sddc.output import SddcError

# ── _find_repo ───────────────────────────────────────────────────────────────


def test_find_repo_resolves_monorepo_repos_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    ms = tmp_path / "sddcinfo" / "repos" / "meeting-scribe"
    ms.mkdir(parents=True)
    (ms / "pyproject.toml").write_text("[project]\nname='meeting-scribe'\n")
    assert gb10_serve_common._find_repo("meeting-scribe") == ms


def test_find_repo_resolves_sddc_cli_at_monorepo_toplevel(tmp_path, monkeypatch):
    # sddc-cli lives at ~/sddcinfo/sddc-cli (NOT under repos/), with no own .git.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    # /data/repos exists on a GB10 appliance; neutralize it so the monorepo
    # toplevel path is exercised in isolation.
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "no-appliance"))
    cli = tmp_path / "sddcinfo" / "sddc-cli"
    cli.mkdir(parents=True)
    (cli / "pyproject.toml").write_text("[project]\nname='sddc-cli'\n")
    assert gb10_serve_common._find_repo("sddc-cli") == cli


def test_find_repo_honors_dir_alias_for_autosre(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "no-appliance"))
    repo = tmp_path / "sddcinfo" / "repos" / "auto-sre"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='autosre'\n")
    assert gb10_serve_common._find_repo("autosre", dir_aliases=("auto-sre",)) == repo


def test_find_repo_raises_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(SddcError):
        gb10_serve_common._find_repo("nonexistent-repo")


def test_find_repo_resolves_appliance_data_repos(tmp_path, monkeypatch):
    # On the GB10 appliance the bootstrap clones siblings into /data/repos/<n>;
    # a venv-only sddc staging wheelhouses must resolve them there first.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "nohome"))
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "data" / "repos"))
    repo = tmp_path / "data" / "repos" / "meetingscribe"
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='meetingscribe'\n")
    assert gb10_serve_common._find_repo("meetingscribe") == repo


def test_repos_base_defaults_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv("MEETING_SCRIBE_REPO_ROOT", raising=False)
    assert gb10_serve_common._repos_base() == Path("/data/repos")
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
    assert gb10_serve_common._repos_base() == tmp_path


def test_chart_candidates_prefers_data_repos(monkeypatch, tmp_path):
    monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
    first = gb10_serve_common._chart_candidates()[0]
    assert first == tmp_path / "provisioning" / "helm" / "gb10-provision"


# ── _assert_lan_isolated ─────────────────────────────────────────────────────


def _fake_run_factory(default_route_iface="", bridge_out="", dhcp_offer=False):
    def fake_run(args, timeout=120, check=True):
        import subprocess as sp

        cmd = " ".join(args)
        out = ""
        if cmd.startswith("ip route show default"):
            out = f"default via 1.2.3.4 dev {default_route_iface}" if default_route_iface else ""
        elif "broadcast-dhcp-discover" in cmd:
            out = "DHCPOFFER" if dhcp_offer else ""
        elif cmd.startswith("bridge link show"):
            out = bridge_out
        return sp.CompletedProcess(args, 0, out, "")

    return fake_run


def test_direct_mode_refuses_default_route_iface(tmp_path, monkeypatch):
    monkeypatch.setattr(gb10_serve_net, "_iface_has_carrier", lambda iface: None)
    monkeypatch.setattr(gb10_serve_net, "_run", _fake_run_factory(default_route_iface="eth1"))
    with pytest.raises(SddcError, match="default route"):
        gb10_serve_net._preflight_iface("eth1", "direct")


def test_direct_mode_refuses_rogue_dhcp(tmp_path, monkeypatch):
    monkeypatch.setattr(gb10_serve_net, "_iface_has_carrier", lambda iface: None)
    monkeypatch.setattr(gb10_serve_net.shutil, "which", lambda name: "/usr/bin/nmap" if name == "nmap" else None)
    monkeypatch.setattr(gb10_serve_net, "_run", _fake_run_factory(dhcp_offer=True))
    with pytest.raises(SddcError, match="conflict"):
        gb10_serve_net._preflight_iface("eth1", "direct")


def test_proxy_mode_requires_existing_ip(tmp_path, monkeypatch):
    monkeypatch.setattr(gb10_serve_net, "_iface_has_carrier", lambda iface: None)
    monkeypatch.setattr(gb10_serve_net, "_run", _fake_run_factory())
    monkeypatch.setattr(gb10_serve_net, "_iface_ipv4", lambda iface: (None, None))
    with pytest.raises(SddcError, match="proxy"):
        gb10_serve_net._preflight_iface("eth1", "proxy")


# ── python standardization + codename detection ───────────────────────────────


def test_stack_python_is_314():
    # The whole stack is standardized on mise python 3.14, not the ISO's 3.12.
    assert gb10_serve_common._STACK_PYTHON == "3.14"


def test_detect_iso_codename_reads_noble(tmp_path):
    casper = tmp_path / "casper"
    casper.mkdir()
    (casper / "install-sources.yaml").write_text(
        "- id: ubuntu-server\n  path: casper/ubuntu-server-minimal.squashfs\n  variant: noble\n"
    )
    assert gb10_serve_iso._detect_iso_codename(casper) == "noble"


def test_detect_iso_codename_defaults_noble(tmp_path):
    casper = tmp_path / "casper"
    casper.mkdir()
    assert gb10_serve_iso._detect_iso_codename(casper) == "noble"


# ── direct-mode LAN NM profile lifecycle ──────────────────────────────────────


def _nmcli_recorder(profile_present: bool):
    """Fake _run that records every command and simulates `nmcli con show`."""
    calls: list[list[str]] = []

    def fake_run(args, timeout=120, check=True):
        import subprocess as sp

        calls.append(args)
        out = ""
        if args[:4] == ["nmcli", "-t", "-f", "NAME"]:
            out = (
                f"Wired connection 3\n{gb10_serve_common._LAN_NM_PROFILE}\n"
                if profile_present
                else "Wired connection 3\n"
            )
        return sp.CompletedProcess(args, 0, out, "")

    return fake_run, calls


def test_ensure_direct_lan_profile_adds_when_absent(monkeypatch):
    fake, calls = _nmcli_recorder(profile_present=False)
    monkeypatch.setattr(gb10_serve_net, "_run", fake)
    gb10_serve_net._ensure_direct_lan_profile("enP7s7")
    add = next(c for c in calls if c[:4] == ["sudo", "nmcli", "connection", "add"])
    assert "sddc-gb10-lan" in add and "enP7s7" in add and gb10_serve_common._LAN_PREFIX in add
    assert any(c[:4] == ["sudo", "nmcli", "connection", "up"] for c in calls)


def test_ensure_direct_lan_profile_modifies_when_present(monkeypatch):
    fake, calls = _nmcli_recorder(profile_present=True)
    monkeypatch.setattr(gb10_serve_net, "_run", fake)
    gb10_serve_net._ensure_direct_lan_profile("enP7s7")
    assert any(c[:4] == ["sudo", "nmcli", "connection", "modify"] for c in calls)
    assert not any(c[:4] == ["sudo", "nmcli", "connection", "add"] for c in calls)


def test_clear_direct_lan_profile_deletes_and_flushes(monkeypatch):
    fake, calls = _nmcli_recorder(profile_present=True)
    monkeypatch.setattr(gb10_serve_net, "_run", fake)
    gb10_serve_net._clear_direct_lan_profile("enP7s7")
    assert any(c[:4] == ["sudo", "nmcli", "connection", "delete"] for c in calls)
    # Stale static 10.88.0.1 is flushed from the iface too.
    assert any(c[:4] == ["sudo", "ip", "addr", "del"] and "enP7s7" in c for c in calls)


def test_clear_direct_lan_profile_noop_when_absent(monkeypatch):
    fake, calls = _nmcli_recorder(profile_present=False)
    monkeypatch.setattr(gb10_serve_net, "_run", fake)
    gb10_serve_net._clear_direct_lan_profile("enP7s7")
    assert not any("delete" in c for c in calls)
    # Still flushes any stray static address (idempotent del).
    assert any(c[:4] == ["sudo", "ip", "addr", "del"] for c in calls)
