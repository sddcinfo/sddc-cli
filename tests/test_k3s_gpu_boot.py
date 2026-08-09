"""Tests for `sddc k3s gpu-boot` - the boot unit that asserts the default GPU mode."""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

import sddc.cli  # noqa: F401
from sddc.cli import cli
from sddc.commands.k3s import gpu_boot as gb


def test_unit_text_delegates_to_the_assert_command() -> None:
    """The unit is a thin oneshot around `sddc k3s gpu-boot assert`, which owns
    all gating (API stability + deployment presence + hour-long retries); the
    old inline shell gates gave up in 4 minutes against a 44-minute API flap
    (2026-07-10) and left the box with no mode asserted."""
    text = gb._unit_text()
    assert "After=k3s.service" in text
    assert f"User={gb._OPERATOR}" in text
    assert "sddc k3s gpu-boot assert" in text
    assert "WantedBy=multi-user.target" in text
    assert "ExecStartPre=" not in text
    assert "TimeoutStartSec=7200" in text


def test_assert_retries_through_an_unstable_api(monkeypatch) -> None:
    """A failed mode attempt re-enters the stability gate instead of aborting;
    convergence succeeds on a later attempt."""
    monkeypatch.setattr(gb.time, "sleep", lambda s: None)
    stability = iter([False, True, True])
    monkeypatch.setattr(gb, "_api_stable", lambda: next(stability))
    monkeypatch.setattr(gb, "_autosre_present", lambda: True)

    class P:
        def __init__(self, rc: int) -> None:
            self.returncode = rc
            self.stdout = ""
            self.stderr = "transient" if rc else ""

    attempts = iter([P(1), P(0)])
    monkeypatch.setattr(gb.subprocess, "run", lambda *a, **k: next(attempts))
    result = CliRunner().invoke(cli, ["k3s", "gpu-boot", "assert"])
    assert result.exit_code == 0, result.output
    assert "attempt 2" in result.output


def test_assert_gives_up_at_the_deadline(monkeypatch) -> None:
    monkeypatch.setattr(gb.time, "sleep", lambda s: None)
    clock = iter(range(0, 100_000, 1000))
    monkeypatch.setattr(gb.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(gb, "_api_stable", lambda: False)
    result = CliRunner().invoke(cli, ["k3s", "gpu-boot", "assert"])
    assert result.exit_code != 0
    assert "could not assert" in result.output.lower()


def test_install_writes_and_enables_unit() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_sudo(*args, stdin=None):
        calls.append(args)
        return 0, ""

    with patch.object(gb, "_sudo", side_effect=fake_sudo):
        result = CliRunner().invoke(cli, ["k3s", "gpu-boot", "install"])
    assert result.exit_code == 0, result.output
    assert any(a[0] == "tee" and str(gb._UNIT_PATH) in a for a in calls)
    assert ("systemctl", "daemon-reload") in calls
    assert ("systemctl", "enable", gb._UNIT) in calls


def test_install_surfaces_write_failure() -> None:
    with patch.object(gb, "_sudo", return_value=(1, "permission denied")):
        result = CliRunner().invoke(cli, ["k3s", "gpu-boot", "install"])
    assert result.exit_code != 0
    assert "failed" in result.output.lower()


def test_remove_disables_unit() -> None:
    calls: list[tuple[str, ...]] = []
    with patch.object(gb, "_sudo", side_effect=lambda *a, **k: (calls.append(a), (0, ""))[1]):
        result = CliRunner().invoke(cli, ["k3s", "gpu-boot", "remove"])
    assert result.exit_code == 0, result.output
    assert ("systemctl", "disable", gb._UNIT) in calls
