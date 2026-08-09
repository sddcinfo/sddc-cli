"""Tests for the nv-monitor host-metrics exporter unit managed by
``sddc gb10 admin`` (render, binary staging, install path, status line)."""

from __future__ import annotations

from click.testing import CliRunner

from sddc.commands import gb10_admin


def test_render_nvmon_unit():
    u = gb10_admin._render_nvmon_unit()
    # ExecStart is the headless Prometheus exporter on the well-known :9100.
    assert "ExecStart=/usr/local/bin/nv-monitor -n -p 9100" in u
    assert "Restart=always" in u
    assert "RestartSec=5" in u
    assert "Type=simple" in u
    # Always-on across boots/modes, and the description names the box-wide role.
    assert "WantedBy=multi-user.target" in u
    assert ":9100" in u
    assert "host metrics exporter" in u.lower()


def test_stage_skips_when_source_and_target_absent(monkeypatch, tmp_path, capsys):
    # No source build and no prior install: a clean skip, never a failure, and
    # no sudo copy attempted.
    monkeypatch.setattr(gb10_admin, "_nvmon_src", lambda: tmp_path / "missing")
    monkeypatch.setattr(gb10_admin, "_NVMON_BIN", tmp_path / "absent-target")
    sudo_calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, **k: sudo_calls.append((a, k)) or (0, ""))

    assert gb10_admin._stage_nvmon_binary(quiet=True) is False
    assert sudo_calls == []
    assert "nv-monitor binary not found" in capsys.readouterr().out


def test_stage_manages_existing_target_when_source_absent(monkeypatch, tmp_path):
    # No source to refresh from, but a prior install left the binary: keep
    # managing the unit against it (return True), no sudo copy.
    target = tmp_path / "nv-monitor"
    target.write_bytes(b"old")
    monkeypatch.setattr(gb10_admin, "_nvmon_src", lambda: tmp_path / "missing")
    monkeypatch.setattr(gb10_admin, "_NVMON_BIN", target)
    sudo_calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, **k: sudo_calls.append((a, k)) or (0, ""))

    assert gb10_admin._stage_nvmon_binary(quiet=True) is True
    assert sudo_calls == []


def test_stage_copies_when_target_absent(monkeypatch, tmp_path):
    src = tmp_path / "src" / "nv-monitor"
    src.parent.mkdir()
    src.write_bytes(b"binary-v1")
    target = tmp_path / "usr-local-bin" / "nv-monitor"  # absent
    monkeypatch.setattr(gb10_admin, "_nvmon_src", lambda: src)
    monkeypatch.setattr(gb10_admin, "_NVMON_BIN", target)
    sudo_calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, **k: sudo_calls.append(a) or (0, ""))

    assert gb10_admin._stage_nvmon_binary(quiet=True) is True
    assert sudo_calls == [("install", "-m", "0755", str(src), str(target))]


def test_stage_noop_when_checksum_matches(monkeypatch, tmp_path):
    # Identical bytes at source and target: no sudo copy (re-install is a no-op).
    content = b"binary-identical"
    src = tmp_path / "src" / "nv-monitor"
    src.parent.mkdir()
    src.write_bytes(content)
    target = tmp_path / "nv-monitor"
    target.write_bytes(content)
    monkeypatch.setattr(gb10_admin, "_nvmon_src", lambda: src)
    monkeypatch.setattr(gb10_admin, "_NVMON_BIN", target)
    sudo_calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, **k: sudo_calls.append(a) or (0, ""))

    assert gb10_admin._stage_nvmon_binary(quiet=True) is True
    assert sudo_calls == []


def test_stage_restages_when_checksum_differs(monkeypatch, tmp_path):
    src = tmp_path / "src" / "nv-monitor"
    src.parent.mkdir()
    src.write_bytes(b"binary-v2-longer")
    target = tmp_path / "nv-monitor"
    target.write_bytes(b"binary-v1")  # present but different
    monkeypatch.setattr(gb10_admin, "_nvmon_src", lambda: src)
    monkeypatch.setattr(gb10_admin, "_NVMON_BIN", target)
    sudo_calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, **k: sudo_calls.append(a) or (0, ""))

    assert gb10_admin._stage_nvmon_binary(quiet=True) is True
    assert sudo_calls == [("install", "-m", "0755", str(src), str(target))]


def test_install_nvmon_unit_writes_and_enables(monkeypatch):
    # Stage succeeds: the unit is written, daemon-reloaded, and enabled+started.
    monkeypatch.setattr(gb10_admin, "_stage_nvmon_binary", lambda quiet: True)
    calls: list[tuple] = []

    def _sudo(*args, stdin=None):
        calls.append((args, stdin))
        return 0, ""

    monkeypatch.setattr(gb10_admin, "_sudo", _sudo)
    gb10_admin._install_nvmon_unit(quiet=True, no_enable=False, no_start=False)

    verbs = [a for a, _ in calls]
    assert verbs[0][0] == "tee" and verbs[0][1] == str(gb10_admin._NVMON_UNIT_PATH)
    assert ("systemctl", "daemon-reload") in verbs
    assert ("systemctl", "enable", "--now", gb10_admin._NVMON_UNIT) in verbs
    # The rendered unit is what gets teed to the system unit path.
    tee_stdin = calls[0][1]
    assert "ExecStart=/usr/local/bin/nv-monitor -n -p 9100" in tee_stdin


def test_install_nvmon_unit_no_start_enables_only(monkeypatch):
    monkeypatch.setattr(gb10_admin, "_stage_nvmon_binary", lambda quiet: True)
    calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, stdin=None: calls.append(a) or (0, ""))
    gb10_admin._install_nvmon_unit(quiet=True, no_enable=False, no_start=True)
    assert ("systemctl", "enable", gb10_admin._NVMON_UNIT) in calls
    assert ("systemctl", "enable", "--now", gb10_admin._NVMON_UNIT) not in calls


def test_install_nvmon_unit_no_enable_stages_only(monkeypatch):
    # --no-enable: stage + write + reload, but never enable/start.
    monkeypatch.setattr(gb10_admin, "_stage_nvmon_binary", lambda quiet: True)
    calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, stdin=None: calls.append(a) or (0, ""))
    gb10_admin._install_nvmon_unit(quiet=True, no_enable=True, no_start=False)
    assert ("systemctl", "daemon-reload") in calls
    assert not any(a[:2] == ("systemctl", "enable") for a in calls)


def test_install_nvmon_unit_skips_unit_when_stage_false(monkeypatch):
    # Binary absent -> stage returns False -> no unit write, no sudo at all.
    monkeypatch.setattr(gb10_admin, "_stage_nvmon_binary", lambda quiet: False)
    calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, stdin=None: calls.append(a) or (0, ""))
    gb10_admin._install_nvmon_unit(quiet=True, no_enable=False, no_start=False)
    assert calls == []


def test_status_reports_nvmon_state(monkeypatch):
    monkeypatch.setattr(gb10_admin.systemd_user, "status", lambda _u: (0, "console-status-body", ""))
    monkeypatch.setattr(gb10_admin, "_nvmon_active_state", lambda: "active")
    r = CliRunner().invoke(gb10_admin.status, [])
    assert r.exit_code == 0, r.output
    assert "console-status-body" in r.output
    assert "nv-monitor.service (host metrics :9100): active" in r.output


def test_nvmon_active_state_reads_is_active(monkeypatch):
    class _P:
        stdout = "inactive\n"
        stderr = ""

    def _run(cmd, **kwargs):
        assert cmd == ["systemctl", "is-active", gb10_admin._NVMON_UNIT]
        return _P()

    monkeypatch.setattr(gb10_admin.subprocess, "run", _run)
    assert gb10_admin._nvmon_active_state() == "inactive"


def test_nvmon_active_state_unknown_when_systemctl_missing(monkeypatch):
    def _run(cmd, **kwargs):
        raise OSError("systemctl not found")

    monkeypatch.setattr(gb10_admin.subprocess, "run", _run)
    assert gb10_admin._nvmon_active_state() == "unknown"
