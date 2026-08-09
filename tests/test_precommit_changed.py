"""The CI secret-scan plumbing: precommit --files / --changed + run_checks range.

These exercise the changed-files modes added so the secret scan can run in CI
against the PR/push diff (closing the --no-verify / web-edit bypass) instead of
being commit-hook-only. The detection fixtures live under tests/ and are exempt
at the scan layer, so a diff scan never trips on them.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

from click.testing import CliRunner

from sddc.commands.precommit import precommit

REPO_ROOT = Path(__file__).resolve().parent.parent
# Built at runtime (split in source so this test file itself never trips the scan).
_FAKE_PAT = "ghp_" + "A" * 36


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / ".gitignore").write_text("\n")
    return tmp_path


def test_files_mode_blocks_on_secret(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "cfg.py").write_text(f'GH = "{_FAKE_PAT}"\n')
    res = CliRunner().invoke(precommit, ["--repo", str(repo), "--files", "cfg.py"])
    assert res.exit_code == 1
    assert "github-pat" in res.output


def test_files_mode_clean_passes(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "ok.py").write_text("x = 1\n")
    res = CliRunner().invoke(precommit, ["--repo", str(repo), "--files", "ok.py"])
    assert res.exit_code == 0
    assert "no sensitive data" in res.output


def test_changed_mode_flags_a_secret_in_range(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "a.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "b.py").write_text(f'GH = "{_FAKE_PAT}"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add b")
    res = CliRunner().invoke(precommit, ["--repo", str(repo), "--changed", "HEAD~1...HEAD"])
    assert res.exit_code == 1
    assert "github-pat" in res.output


def test_changed_mode_ignores_a_secret_outside_the_range(tmp_path):
    repo = _init_repo(tmp_path)
    (repo / "old.py").write_text(f'GH = "{_FAKE_PAT}"\n')  # a pre-existing secret
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base with secret")
    (repo / "new.py").write_text("clean = True\n")  # the only change in the range
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "clean change")
    res = CliRunner().invoke(precommit, ["--repo", str(repo), "--changed", "HEAD~1...HEAD"])
    assert res.exit_code == 0  # old.py is not in the diff range, so not scanned


def _load_run_checks():
    spec = importlib.util.spec_from_file_location("run_checks", REPO_ROOT / "scripts" / "run_checks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_run_checks_ci_adds_changed_scan_when_range_set(monkeypatch):
    monkeypatch.setenv("SDDC_SECRET_SCAN_RANGE", "abc123...HEAD")
    argvs = [argv for _, argv in _load_run_checks()._checks_for("ci")]
    assert ["precommit", "--changed", "abc123...HEAD"] in argvs


def test_run_checks_ci_all_fallback(monkeypatch):
    monkeypatch.setenv("SDDC_SECRET_SCAN_RANGE", "ALL")
    argvs = [argv for _, argv in _load_run_checks()._checks_for("ci")]
    assert ["precommit", "--include-all-tracked"] in argvs


def test_run_checks_ci_no_range_skips_secret_scan(monkeypatch):
    monkeypatch.delenv("SDDC_SECRET_SCAN_RANGE", raising=False)
    argvs = [argv for _, argv in _load_run_checks()._checks_for("ci")]
    assert not any(a and a[0] == "precommit" for a in argvs)
