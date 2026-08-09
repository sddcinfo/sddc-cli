"""Tests for the `sddc release publish` security gate (`_run_security_gate`)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import click
import pytest

from sddc.commands import release


def _fake(rc: int) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout="scan out", stderr="")


# ── F2: publish-path preflight gate (operator-identity leak) ───


def test_preflight_passes_on_zero() -> None:
    with patch("sddc.commands.release.subprocess.run", return_value=_fake(0)):
        release._run_preflight_scan(Path("/x"))  # no raise


def test_preflight_blocks_on_nonzero() -> None:
    with (
        patch("sddc.commands.release.subprocess.run", return_value=_fake(1)),
        pytest.raises(click.ClickException, match="preflight blocked"),
    ):
        release._run_preflight_scan(Path("/x"))


def test_preflight_invokes_repo_preflight_on_clone() -> None:
    seen = {}

    def cap(cmd, **kw):
        seen["cmd"] = cmd
        return _fake(0)

    with patch("sddc.commands.release.subprocess.run", side_effect=cap):
        release._run_preflight_scan(Path("/tmp/sddc-release-abc"))
    assert seen["cmd"][1:] == ["repo", "preflight", "/tmp/sddc-release-abc"]


def test_prose_gate_passes_on_zero() -> None:
    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(0)),
    ):
        release._run_prose_gate(Path("/x"))  # no raise


def test_prose_gate_blocks_on_nonzero() -> None:
    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(1)),
        pytest.raises(click.ClickException, match="prose-hygiene gate blocked"),
    ):
        release._run_prose_gate(Path("/x"))


def test_prose_gate_invokes_audit_prose_on_clone() -> None:
    seen = {}

    def cap(cmd, **kw):
        seen["cmd"] = cmd
        return _fake(0)

    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", side_effect=cap),
    ):
        release._run_prose_gate(Path("/tmp/sddc-release-abc"))
    assert seen["cmd"][1:] == ["repo", "audit", "prose", "/tmp/sddc-release-abc"]


def test_gate_passes_on_zero() -> None:
    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(0)),
    ):
        release._run_security_gate(Path("/x"), "website", allow_security=False)  # no raise


def test_gate_blocks_on_nonzero() -> None:
    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(1)),
        pytest.raises(click.ClickException, match="security gate blocked"),
    ):
        release._run_security_gate(Path("/x"), "website", allow_security=False)


def test_gate_allow_security_flag_overrides() -> None:
    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(1)),
    ):
        release._run_security_gate(Path("/x"), "website", allow_security=True)  # no raise


def test_gate_env_override(monkeypatch) -> None:
    monkeypatch.setenv("SDDC_RELEASE_ALLOW_SECURITY", "1")
    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(1)),
    ):
        release._run_security_gate(Path("/x"), "website", allow_security=False)  # no raise


def test_gate_invokes_with_name_no_persist_and_gate() -> None:
    captured: dict = {}

    def cap(cmd, **kw):
        captured["cmd"] = cmd
        return _fake(0)

    with (
        patch("sddc.commands.release.shutil.which", return_value="sddc"),
        patch("sddc.commands.release.subprocess.run", side_effect=cap),
    ):
        release._run_security_gate(Path("/tmp/sddc-release-abc"), "meetingscribe", allow_security=False)
    cmd = captured["cmd"]
    assert cmd[:4] == ["sddc", "repo", "audit", "security"]
    for flag in ("--gate", "--no-persist", "--name", "meetingscribe"):
        assert flag in cmd
