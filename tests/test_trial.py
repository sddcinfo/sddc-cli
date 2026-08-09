"""Hermetic tests for :mod:`sddc.commands.trial`.

The real ``setup`` shells out to ``gh``, ``python3``, ``pip``, and
``ruff``/``pytest`` against a live clone -- not something the test
suite should ever do. The tests here mock the seam through
``trial._run`` and target the pure-Python pieces (path computation,
repo registry validation, status output, clean/reset wipe semantics).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from sddc.commands.trial import (
    TRIAL_REPOS,
    _repo_paths,
    _resolve_repo,
    _trial_root,
    trial,
)
from sddc.output import SddcError


def _patch_trial_root(tmp_path: Path):
    """Replace _trial_root() and _repo_paths() to live under tmp_path."""
    return patch(
        "sddc.commands.trial._trial_root",
        return_value=tmp_path / "sddc-trial",
    )


def test_dap_cli_registered_in_known_repos() -> None:
    """Regression guard: the dapcli entry must remain present, since
    the v1 docs in the dapcli repo's README assume ``sddc trial setup
    dapcli`` works.
    """
    assert "dapcli" in TRIAL_REPOS
    spec = TRIAL_REPOS["dapcli"]
    assert spec["private_slug"] == "sddcinfo/dapcli-private"
    assert spec["venv_extra"] == "test"
    assert spec["ci_command"]
    assert spec["binary"] == "dap"


def test_resolve_repo_raises_with_known_list() -> None:
    with pytest.raises(SddcError) as excinfo:
        _resolve_repo("nonexistent-repo")
    msg = str(excinfo.value)
    assert "nonexistent-repo" in msg
    assert "dapcli" in msg, "error must mention known repos so the operator can self-correct"


def test_repo_paths_layout(tmp_path: Path) -> None:
    with _patch_trial_root(tmp_path):
        clone, home = _repo_paths("dapcli")
    assert clone == tmp_path / "sddc-trial" / "dapcli"
    assert home == tmp_path / "sddc-trial" / "dapcli-home"


def test_status_reports_no_trials_when_root_missing(tmp_path: Path) -> None:
    with _patch_trial_root(tmp_path):
        runner = CliRunner()
        result = runner.invoke(trial, ["status"])
    assert result.exit_code == 0
    assert "no trials set up" in result.output


def test_status_lists_trial_dirs(tmp_path: Path) -> None:
    base = tmp_path / "sddc-trial"
    (base / "dapcli").mkdir(parents=True)
    (base / "dapcli" / "file.txt").write_text("hello")
    (base / "dapcli-home").mkdir(parents=True)
    with _patch_trial_root(tmp_path):
        runner = CliRunner()
        result = runner.invoke(trial, ["status"])
    assert result.exit_code == 0
    assert "dapcli" in result.output
    assert "dapcli-home" in result.output


def test_clean_wipes_dirs(tmp_path: Path) -> None:
    base = tmp_path / "sddc-trial"
    clone = base / "dapcli"
    home = base / "dapcli-home"
    clone.mkdir(parents=True)
    home.mkdir(parents=True)
    (clone / "marker").write_text("present")
    with _patch_trial_root(tmp_path):
        runner = CliRunner()
        result = runner.invoke(trial, ["clean", "dapcli"])
    assert result.exit_code == 0
    assert not clone.exists(), "clean must wipe the clone dir"
    assert not home.exists(), "clean must wipe the isolated HOME"


def test_clean_handles_already_absent(tmp_path: Path) -> None:
    with _patch_trial_root(tmp_path):
        runner = CliRunner()
        result = runner.invoke(trial, ["clean", "dapcli"])
    assert result.exit_code == 0
    assert "(not present)" in result.output


def test_reset_calls_setup_after_wipe(tmp_path: Path) -> None:
    """Reset = wipe + re-setup. We mock _setup so the test doesn't
    actually clone or run pip; we just verify it's invoked after
    the wipe.
    """
    base = tmp_path / "sddc-trial"
    clone = base / "dapcli"
    home = base / "dapcli-home"
    clone.mkdir(parents=True)
    (clone / "marker").write_text("present")
    home.mkdir(parents=True)

    calls = []

    def fake_setup(repo: str):
        calls.append(repo)
        return clone, home

    with _patch_trial_root(tmp_path), patch("sddc.commands.trial._setup", fake_setup):
        runner = CliRunner()
        result = runner.invoke(trial, ["reset", "dapcli"])
    assert result.exit_code == 0, result.output
    assert not (clone / "marker").exists(), "reset must wipe the clone dir contents before re-setup"
    assert calls == ["dapcli"], "reset must invoke _setup after wiping"


def test_setup_unknown_repo_fails_actionably(tmp_path: Path) -> None:
    with _patch_trial_root(tmp_path):
        runner = CliRunner()
        result = runner.invoke(trial, ["setup", "totally-unknown"])
    assert result.exit_code != 0
    assert "totally-unknown" in result.output


def test_trial_root_lives_under_a_tempdir() -> None:
    """The trial root must live under :func:`tempfile.gettempdir`,
    not the sddcinfo monorepo. Operators can override the parent via
    ``$TMPDIR`` (stdlib behaviour; tempfile.gettempdir caches the
    first call so this test only asserts the parent is some tempdir).
    """
    import tempfile

    root = _trial_root()
    assert root.parent == Path(tempfile.gettempdir())
    assert root.name == "sddc-trial"
