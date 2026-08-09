"""WARP lifecycle hardening: autoconnect lock + down-deletes-connection.

These tests pin the two architectural guarantees that prevent the
"WARP auto-ups at boot, kills connectivity over a captive uplink"
failure mode:

1. ``sddc gb10 warp up`` writes ``connection.autoconnect=no`` AND
   ``connection.autoconnect-retries=0`` AND
   ``connection.autoconnect-priority=0`` on every invocation, so a
   stale ``autoconnect=yes`` from a prior session can't survive.

2. ``sddc gb10 warp down`` (default behavior) DELETES the NM
   connection so there's no surface for autoconnect to drift back.
   ``--keep-profile`` preserves the legacy "deactivate but keep"
   behavior with autoconnect forced off as a safety belt.

The subprocess fan-out is stubbed; no real nmcli is invoked.
"""

from __future__ import annotations

import subprocess

from click.testing import CliRunner

from sddc.cli import cli


def _proc(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def _stub_subprocess(monkeypatch, calls: list[list[str]], *, exists: bool = True):
    """Stub the warp module's two subprocess seams (``_run`` and
    bare ``subprocess.run``) so every nmcli invocation is recorded
    and returns success.
    """
    from sddc.commands import warp as warp_mod

    def _record_and_succeed(argv, **kwargs):
        calls.append(list(argv))
        # ``nmcli -t -f NAME con show`` is used by ``_nm_connection_exists``
        # return wgcf-profile if the test wants it to exist.
        if argv[:4] == ["nmcli", "-t", "-f", "NAME"]:
            stdout = "wgcf-profile\n" if exists else ""
            return _proc(0, stdout=stdout)
        return _proc(0, stdout="")

    monkeypatch.setattr(warp_mod.subprocess, "run", _record_and_succeed)

    # ``_run`` wraps subprocess.run too; redirect it.
    def _run_record(argv, check: bool = True, timeout: int = 30, input_text: str | None = None):
        calls.append(list(argv))
        if argv[:4] == ["nmcli", "-t", "-f", "NAME"]:
            stdout = "wgcf-profile\n" if exists else ""
            return (0, stdout, "")
        return (0, "", "")

    monkeypatch.setattr(warp_mod, "_run", _run_record)


# ─── up: autoconnect hard-lock ─────────────────────────────────


def test_up_locks_autoconnect_off_with_retries_zero(monkeypatch, tmp_path):
    """Every ``sddc gb10 warp up`` invocation sets connection.autoconnect=no
    AND autoconnect-retries=0 AND autoconnect-priority=0 on wgcf-profile
    BEFORE bringing it up. Regression guard against the
    "WARP auto-ups at boot" failure mode."""
    from sddc.commands import warp as warp_mod

    # Pretend the profile is on disk + the captive-portal gate passes.
    profile_path = tmp_path / "wgcf-profile.conf"
    profile_path.write_text("[Interface]\nPrivateKey = test\n[Peer]\n")
    monkeypatch.setattr(warp_mod, "PROFILE_CONF", profile_path)
    monkeypatch.setattr(warp_mod, "_assert_uplink_safe_for_warp", lambda: None)
    monkeypatch.setattr(warp_mod, "_ensure_warp_dir", lambda: None)
    monkeypatch.setattr(warp_mod, "_wait_for_warp_egress", lambda *a, **k: True)

    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    runner = CliRunner()
    result = runner.invoke(cli, ["gb10", "warp", "up"])
    assert result.exit_code == 0, result.output

    # Find the ``nmcli con modify wgcf-profile …`` invocation that sets
    # the autoconnect hard-lock.
    modify_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "modify"] and "wgcf-profile" in c]
    assert modify_calls, "expected `nmcli con modify wgcf-profile …` in up flow"
    mod = modify_calls[0]
    # All three guard flags must be present together.
    assert "connection.autoconnect" in mod
    assert mod[mod.index("connection.autoconnect") + 1] == "no"
    assert "connection.autoconnect-retries" in mod
    assert mod[mod.index("connection.autoconnect-retries") + 1] == "0"
    assert "connection.autoconnect-priority" in mod
    assert mod[mod.index("connection.autoconnect-priority") + 1] == "0"


# ─── down: deletes NM connection by default ─────────────────────


def test_down_deletes_nm_connection_by_default(monkeypatch):
    """Default ``sddc gb10 warp down`` runs ``nmcli con down`` THEN
    ``nmcli con delete`` so the wgcf-profile is gone from NM.
    Eliminates the surface for autoconnect-drift to auto-up at next
    boot.
    """
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    runner = CliRunner()
    result = runner.invoke(cli, ["gb10", "warp", "down"])
    assert result.exit_code == 0, result.output

    down_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "down"]]
    delete_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "delete"]]
    assert down_calls, "expected `nmcli con down`"
    assert delete_calls, "expected `nmcli con delete` (default down behavior)"
    assert "wgcf-profile" in delete_calls[0]
    # Confirm message reflects the deletion.
    assert "deleted" in result.output.lower()


def test_down_keep_profile_preserves_connection_but_locks_autoconnect(monkeypatch):
    """``--keep-profile`` preserves the legacy "deactivate but don't
    delete" behavior, while STILL forcing autoconnect=no as a safety
    belt against the connection getting auto-up'd if it survives.
    """
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    runner = CliRunner()
    result = runner.invoke(cli, ["gb10", "warp", "down", "--keep-profile"])
    assert result.exit_code == 0, result.output

    delete_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "delete"]]
    modify_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "modify"] and "wgcf-profile" in c]
    assert delete_calls == [], "--keep-profile must NOT delete the NM connection"
    assert modify_calls, "--keep-profile must still force autoconnect=no"
    mod = modify_calls[0]
    assert mod[mod.index("connection.autoconnect") + 1] == "no"
    assert mod[mod.index("connection.autoconnect-retries") + 1] == "0"


def test_down_is_no_op_when_nm_connection_absent(monkeypatch):
    """No wgcf-profile on disk → nothing to do. No subprocess calls
    after the existence probe.
    """
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=False)

    runner = CliRunner()
    result = runner.invoke(cli, ["gb10", "warp", "down"])
    assert result.exit_code == 0, result.output
    delete_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "delete"]]
    assert delete_calls == []


# ─── split-tunnel: keep LAN/private off the WARP tunnel ─────────


def test_up_installs_split_tunnel_rules(monkeypatch, tmp_path):
    """``warp up`` adds RFC1918 + link-local -> main `ip rule`s (priority
    band 1000+) so the wired-LAN admin path survives WARP being up."""
    from sddc.commands import warp as warp_mod

    profile_path = tmp_path / "wgcf-profile.conf"
    profile_path.write_text("[Interface]\nPrivateKey = test\n[Peer]\n")
    monkeypatch.setattr(warp_mod, "PROFILE_CONF", profile_path)
    monkeypatch.setattr(warp_mod, "_assert_uplink_safe_for_warp", lambda: None)
    monkeypatch.setattr(warp_mod, "_ensure_warp_dir", lambda: None)
    monkeypatch.setattr(warp_mod, "_wait_for_warp_egress", lambda *a, **k: True)

    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    result = CliRunner().invoke(cli, ["gb10", "warp", "up"])
    assert result.exit_code == 0, result.output

    adds = [c for c in calls if c[:5] == ["sudo", "ip", "rule", "add", "to"] and "table" in c and "main" in c]
    cidrs = {c[c.index("to") + 1] for c in adds}
    prios = {c[c.index("priority") + 1] for c in adds}
    assert {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"} <= cidrs
    assert {"1000", "1001", "1002", "1003"} == prios


def test_down_removes_split_tunnel_rules(monkeypatch):
    """``warp down`` deletes the split-tunnel rules by priority so they
    never outlive the tunnel."""
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    result = CliRunner().invoke(cli, ["gb10", "warp", "down"])
    assert result.exit_code == 0, result.output

    del_prios = {
        c[c.index("priority") + 1] for c in calls if c[:4] == ["sudo", "ip", "rule", "del"] and "priority" in c
    }
    assert {"1000", "1001", "1002", "1003"} <= del_prios


# ─── up: readiness gate (egress must actually ride WARP) ────────


def _prep_up(monkeypatch, tmp_path):
    from sddc.commands import warp as warp_mod

    profile_path = tmp_path / "wgcf-profile.conf"
    profile_path.write_text("[Interface]\nPrivateKey = test\n[Peer]\n")
    monkeypatch.setattr(warp_mod, "PROFILE_CONF", profile_path)
    monkeypatch.setattr(warp_mod, "_assert_uplink_safe_for_warp", lambda: None)
    monkeypatch.setattr(warp_mod, "_ensure_warp_dir", lambda: None)
    return warp_mod


def test_warp_egress_active_accepts_on_and_plus(monkeypatch):
    """Readiness accepts BOTH warp=on (WARP) and warp=plus (WARP+); a WARP+
    tunnel passes traffic and must never be mistaken for a black-hole."""
    from sddc.commands import warp as warp_mod

    monkeypatch.setattr(warp_mod, "_warp_trace_fields", lambda **_k: {"warp": "on"})
    assert warp_mod._warp_egress_active() is True
    monkeypatch.setattr(warp_mod, "_warp_trace_fields", lambda **_k: {"warp": "plus"})
    assert warp_mod._warp_egress_active() is True
    monkeypatch.setattr(warp_mod, "_warp_trace_fields", lambda **_k: {"warp": "off"})
    assert warp_mod._warp_egress_active() is False
    monkeypatch.setattr(warp_mod, "_warp_trace_fields", lambda **_k: None)
    assert warp_mod._warp_egress_active() is False


def test_up_flushes_dns_when_egress_ready(monkeypatch, tmp_path):
    """On a confirmed-ready tunnel, up flushes the resolver and reports success."""
    warp_mod = _prep_up(monkeypatch, tmp_path)
    monkeypatch.setattr(warp_mod, "_wait_for_warp_egress", lambda *a, **k: True)
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    result = CliRunner().invoke(cli, ["gb10", "warp", "up"])
    assert result.exit_code == 0, result.output
    assert ["resolvectl", "flush-caches"] in calls
    assert "egress confirmed via WARP" in result.output


def test_up_rolls_back_when_egress_never_ready(monkeypatch, tmp_path):
    """A fresh up that never confirms egress = black-hole: tear down what this
    call created (con delete) and exit non-zero. Only THIS invocation's tunnel."""
    warp_mod = _prep_up(monkeypatch, tmp_path)
    monkeypatch.setattr(warp_mod, "_wait_for_warp_egress", lambda *a, **k: False)
    monkeypatch.setattr(warp_mod, "_nm_connection_active", lambda _n: False)  # fresh
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    result = CliRunner().invoke(cli, ["gb10", "warp", "up"])
    assert result.exit_code != 0
    assert "no egress" in result.output.lower()
    delete_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "delete"]]
    assert delete_calls, "a black-holed fresh tunnel must be torn down"


def test_up_leaves_preexisting_tunnel_when_probe_fails(monkeypatch, tmp_path):
    """If the tunnel was already active before this call, a transient trace
    failure must NOT delete it (idempotent re-up)."""
    warp_mod = _prep_up(monkeypatch, tmp_path)
    monkeypatch.setattr(warp_mod, "_wait_for_warp_egress", lambda *a, **k: False)
    monkeypatch.setattr(warp_mod, "_nm_connection_active", lambda _n: True)  # already up
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    result = CliRunner().invoke(cli, ["gb10", "warp", "up"])
    assert result.exit_code == 0, result.output
    delete_calls = [c for c in calls if c[:4] == ["sudo", "nmcli", "con", "delete"]]
    assert delete_calls == [], "must not delete a pre-existing active tunnel"
    assert "leaving the existing tunnel" in result.output


def test_up_no_wait_skips_readiness(monkeypatch, tmp_path):
    """--no-wait returns as soon as the tunnel is activated, no egress probe."""
    warp_mod = _prep_up(monkeypatch, tmp_path)

    def _boom(*_a, **_k):
        raise AssertionError("readiness gate must not run under --no-wait")

    monkeypatch.setattr(warp_mod, "_wait_for_warp_egress", _boom)
    calls: list[list[str]] = []
    _stub_subprocess(monkeypatch, calls, exists=True)

    result = CliRunner().invoke(cli, ["gb10", "warp", "up", "--no-wait"])
    assert result.exit_code == 0, result.output
    assert "readiness gate skipped" in result.output
    assert ["resolvectl", "flush-caches"] not in calls
