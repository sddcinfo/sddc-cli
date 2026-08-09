"""Tests for `sddc release finalize` prune rules.

A run dir is the only recovery artifact for a partial wipe, so
finalize must refuse to prune anything that isn't safely done.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sddc import _release_run_dir as rundir
from sddc.commands import release_two_repo as r2r


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(rundir, "_RELEASES_ROOT", tmp_path / "releases")


@pytest.fixture
def runner():
    return CliRunner()


def test_succeeded_prunes(runner):
    rd = rundir.allocate("repo", "v1")
    rd.set_phase("succeeded")
    result = runner.invoke(r2r.finalize, [rd.run_id])
    assert result.exit_code == 0, result.output
    assert not rd.path.exists()


def test_partial_phase_refuses(runner):
    rd = rundir.allocate("repo", "v2")
    rd.set_phase("deleted")
    result = runner.invoke(r2r.finalize, [rd.run_id])
    assert result.exit_code != 0
    assert "partial runs are kept" in result.output
    assert rd.path.exists()


def test_published_unverified_refuses_without_force(runner):
    rd = rundir.allocate("repo", "v3")
    rd.set_phase("published-unverified")
    result = runner.invoke(r2r.finalize, [rd.run_id])
    assert result.exit_code != 0
    assert "force-prune-failed" in result.output
    assert rd.path.exists()


def test_published_unverified_prunes_with_force(runner):
    rd = rundir.allocate("repo", "v4")
    rd.set_phase("published-unverified")
    result = runner.invoke(r2r.finalize, [rd.run_id, "--force-prune-failed"])
    assert result.exit_code == 0, result.output
    assert not rd.path.exists()


def test_unknown_run_id_errors(runner):
    result = runner.invoke(r2r.finalize, ["nonexistent-run"])
    assert result.exit_code != 0
