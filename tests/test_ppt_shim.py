"""Verify the sddc-cli `ppt` shim wires through to ppt-craft."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sddc.cli import cli


def test_ppt_command_registered():
    assert "ppt" in cli.commands


def test_ppt_help_routes_through_shim():
    pytest.importorskip("ppt_craft", reason="install repos/ppt-craft to enable")
    runner = CliRunner()
    result = runner.invoke(cli, ["ppt", "--help"])
    assert result.exit_code == 0, result.output
    assert "Local Claude-style PowerPoint add-in" in result.output
    for sub in ("serve", "manifest", "cert", "themes"):
        assert sub in result.output


def test_ppt_themes_list_via_shim():
    pytest.importorskip("ppt_craft", reason="install repos/ppt-craft to enable")
    runner = CliRunner()
    result = runner.invoke(cli, ["ppt", "themes", "list"])
    assert result.exit_code == 0, result.output
    # Each known theme should appear in output (built or not)
    for name in ("corporate", "dark-tech", "minimal"):
        assert name in result.output
