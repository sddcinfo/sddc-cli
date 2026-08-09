"""Tests: `sddc gb10` commands run LOCALLY by default, SSH only with --remote.

Hermetic: patches the tool-layer run_local / run_remote; no real SSH or shell.
"""

from __future__ import annotations

from unittest import mock

from click.testing import CliRunner

import sddc.cli  # noqa: F401
from sddc.commands import gb10


def test_run_remote_wrapper_dispatches_local_when_no_host():
    with (
        mock.patch.object(gb10, "_tool_run_local", return_value=(0, "ok", "")) as local,
        mock.patch.object(gb10, "_tool_run_remote", return_value=(0, "ok", "")) as remote,
    ):
        gb10._run_remote(None, "delladmin", "/key", "echo hi")
    local.assert_called_once()
    remote.assert_not_called()


def test_run_remote_wrapper_dispatches_ssh_when_host_set():
    with (
        mock.patch.object(gb10, "_tool_run_local", return_value=(0, "ok", "")) as local,
        mock.patch.object(gb10, "_tool_run_remote", return_value=(0, "ok", "")) as remote,
    ):
        gb10._run_remote("10.0.0.5", "delladmin", "/key", "echo hi")
    remote.assert_called_once()
    local.assert_not_called()


def test_scp_wrapper_dispatches_local_copy_when_no_host():
    with (
        mock.patch.object(gb10, "_tool_copy_local") as copy,
        mock.patch.object(gb10, "_tool_scp_to") as scp,
    ):
        gb10._scp_to(None, "delladmin", "/key", "/src", "/dst")
    copy.assert_called_once_with("/src", "/dst")
    scp.assert_not_called()


def test_status_command_defaults_to_local():
    runner = CliRunner()
    with mock.patch.object(gb10, "_tool_run_local", return_value=(0, "host\n", "")) as local:
        result = runner.invoke(gb10.gb10, ["status"])
    assert result.exit_code == 0, result.output
    assert local.called  # ran locally, no --remote needed


def test_status_command_uses_ssh_with_remote():
    runner = CliRunner()
    with (
        mock.patch.object(gb10, "_tool_run_remote", return_value=(0, "host\n", "")) as remote,
        mock.patch.object(gb10, "_tool_run_local", return_value=(0, "host\n", "")) as local,
    ):
        result = runner.invoke(gb10.gb10, ["status", "--remote", "10.0.0.5"])
    assert result.exit_code == 0, result.output
    assert remote.called
    assert not local.called
