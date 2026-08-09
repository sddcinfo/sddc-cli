"""Tests for the publish-time bootstrap smoke gate (`_run_bootstrap_smoke_gate`).

The gate runs `scripts/bootstrap_smoke.py` from the release clone and fails the
publish if the bootstrap staging path is broken. It must:
  * pass when the harness exits 0, block when it exits non-zero,
  * honour the SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE override,
  * be a no-op for a non-required repo that ships no harness,
  * FAIL CLOSED for a required repo (meetingscribe) whose harness is missing
    (so the gate can never be dropped by deleting/forgetting the script),
  * run AFTER the security gate and BEFORE any archive push or destructive
    GitHub action, in both the single-repo and two-repo publish paths.
"""

from __future__ import annotations

import inspect
import subprocess
from pathlib import Path
from unittest.mock import patch

import click
import pytest

from sddc.commands import release


def _clone_with_harness(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    (clone / "scripts").mkdir(parents=True)
    (clone / "scripts" / "bootstrap_smoke.py").write_text("# harness\n")
    return clone


def _clone_without_harness(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    clone.mkdir()
    return clone


def _fake(rc: int) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout="", stderr="")


# ── core contract: pass / fail ────────────────────────────────────────────────
def test_gate_passes_when_harness_exits_zero(tmp_path) -> None:
    clone = _clone_with_harness(tmp_path)
    with (
        patch("sddc.commands.release.shutil.which", return_value="/usr/bin/bwrap"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(0)),
    ):
        release._run_bootstrap_smoke_gate(clone, "meetingscribe")  # no raise


def test_gate_blocks_when_harness_fails(tmp_path) -> None:
    clone = _clone_with_harness(tmp_path)
    with (
        patch("sddc.commands.release.shutil.which", return_value="/usr/bin/bwrap"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(1)),
        pytest.raises(click.ClickException, match="bootstrap smoke gate blocked"),
    ):
        release._run_bootstrap_smoke_gate(clone, "meetingscribe")


def test_gate_invokes_harness_from_the_clone(tmp_path) -> None:
    clone = _clone_with_harness(tmp_path)
    captured: dict = {}

    def cap(cmd, **kw):
        captured["cmd"] = cmd
        captured["cwd"] = kw.get("cwd")
        return _fake(0)

    with (
        patch("sddc.commands.release.shutil.which", return_value="/usr/bin/bwrap"),
        patch("sddc.commands.release.subprocess.run", side_effect=cap),
    ):
        release._run_bootstrap_smoke_gate(clone, "meetingscribe")
    assert captured["cmd"][1] == str(clone / "scripts" / "bootstrap_smoke.py")
    assert captured["cwd"] == str(clone)


# ── override ──────────────────────────────────────────────────────────────────
def test_env_override_skips_even_with_failing_harness(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE", "1")
    clone = _clone_with_harness(tmp_path)
    with patch("sddc.commands.release.subprocess.run", return_value=_fake(1)) as run:
        release._run_bootstrap_smoke_gate(clone, "meetingscribe")  # no raise
    run.assert_not_called()


def test_env_override_skips_even_when_required_harness_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SDDC_RELEASE_SKIP_BOOTSTRAP_SMOKE", "1")
    release._run_bootstrap_smoke_gate(_clone_without_harness(tmp_path), "meetingscribe")  # no raise


# ── repo-identity keying ──────────────────────────────────────────────────────
def test_noop_for_nonrequired_repo_without_harness(tmp_path) -> None:
    clone = _clone_without_harness(tmp_path)
    with patch("sddc.commands.release.subprocess.run", return_value=_fake(0)) as run:
        release._run_bootstrap_smoke_gate(clone, "website")  # no raise, no run
    run.assert_not_called()


def test_fail_closed_for_required_repo_missing_harness(tmp_path) -> None:
    clone = _clone_without_harness(tmp_path)
    with pytest.raises(click.ClickException, match="requires scripts/bootstrap_smoke.py"):
        release._run_bootstrap_smoke_gate(clone, "meetingscribe")


def test_optin_runs_for_nonrequired_repo_that_ships_a_harness(tmp_path) -> None:
    clone = _clone_with_harness(tmp_path)
    with (
        patch("sddc.commands.release.shutil.which", return_value="/usr/bin/bwrap"),
        patch("sddc.commands.release.subprocess.run", return_value=_fake(0)) as run,
    ):
        release._run_bootstrap_smoke_gate(clone, "website")  # no raise
    run.assert_called_once()


def test_required_repo_needs_bwrap(tmp_path) -> None:
    clone = _clone_with_harness(tmp_path)
    with (
        patch("sddc.commands.release.shutil.which", return_value=None),
        pytest.raises(click.ClickException, match="needs `bwrap`"),
    ):
        release._run_bootstrap_smoke_gate(clone, "meetingscribe")


# ── ordering: after security gate, before any destructive action ──────────────
def _index(src: str, needle: str) -> int:
    idx = src.find(needle)
    assert idx != -1, f"{needle!r} not found in source"
    return idx


def test_two_repo_publish_runs_gate_after_security_before_destructive() -> None:
    from sddc.commands.release_two_repo import _helpers

    src = inspect.getsource(_helpers._publish_to)
    security = _index(src, "_run_security_gate(")
    smoke = _index(src, "_run_bootstrap_smoke_gate(")
    recreate = _index(src, "_recreate_public(")
    push = _index(src, "_atomic_push_branch_and_tag(")
    assert security < smoke < recreate, "gate must run after security gate and before repo recreate"
    assert smoke < push, "gate must run before the public push"


def test_single_repo_publish_runs_gate_after_security_before_push() -> None:
    # release.publish is a click Command; inspect its underlying callback.
    src = inspect.getsource(release.publish.callback)
    security = _index(src, "_run_security_gate(")
    smoke = _index(src, "_run_bootstrap_smoke_gate(")
    push = _index(src, "_push(")
    assert security < smoke < push, "gate must run after security gate and before the push"
