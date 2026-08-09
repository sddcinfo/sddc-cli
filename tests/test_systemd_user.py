"""Tests for sddc.tools.systemd_user (user-unit lifecycle helpers)."""

from __future__ import annotations

from pathlib import Path

from sddc.tools import systemd_user as su


def test_user_unit_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    d = su.user_unit_dir()
    assert d == tmp_path / ".config" / "systemd" / "user"
    assert d.is_dir()


def test_default_path_env_has_local_bin_and_shims(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    p = su.default_path_env()
    assert f"{tmp_path}/.local/bin" in p
    assert f"{tmp_path}/.local/share/mise/shims" in p
    assert "/usr/bin" in p


def test_write_unit_atomic(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path = su.write_unit("sddc-gb10-admin.service", "[Unit]\nDescription=x\n")
    assert path.name == "sddc-gb10-admin.service"
    assert "Description=x" in path.read_text()
    # No leftover temp files.
    assert not list(path.parent.glob("*.tmp.*"))


def test_systemctl_invokes_user_scope(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv

        class R:
            returncode = 0
            stdout = "active\n"
            stderr = ""

        return R()

    monkeypatch.setattr(su.subprocess, "run", fake_run)
    rc, out, err = su.systemctl("is-active", "x.service")
    assert seen["argv"][:2] == ["systemctl", "--user"]
    assert rc == 0 and out == "active"


def test_show_parses_properties(monkeypatch):
    def fake_run(argv, **kw):
        class R:
            returncode = 0
            stdout = "Result=success\nExecMainStatus=0\nActiveState=inactive\n"
            stderr = ""

        return R()

    monkeypatch.setattr(su.subprocess, "run", fake_run)
    props = su.show("sddc-admin-job-abc.service", "Result", "ExecMainStatus", "ActiveState")
    assert props["Result"] == "success"
    assert props["ExecMainStatus"] == "0"
    assert props["ActiveState"] == "inactive"


def test_is_active_true_only_on_active(monkeypatch):
    def make(out, rc=0):
        def fake_run(argv, **kw):
            class R:
                returncode = rc
                stdout = out
                stderr = ""

            return R()

        return fake_run

    monkeypatch.setattr(su.subprocess, "run", make("active\n", 0))
    assert su.is_active("x.service") is True
    monkeypatch.setattr(su.subprocess, "run", make("inactive\n", 3))
    assert su.is_active("x.service") is False
