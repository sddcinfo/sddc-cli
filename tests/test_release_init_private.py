"""Guard-rail tests for `sddc release init-private`.

The rename-based migration is the highest-blast-radius operation in the
whole workflow. These tests lock in the pre-flight refusals and the
prod-publish gate that fires BEFORE any destructive call.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sddc import _release_run_dir as rundir
from sddc.commands import release_two_repo as r2r


@pytest.fixture(autouse=True)
def _isolate_releases_root(tmp_path, monkeypatch):
    monkeypatch.setattr(rundir, "_RELEASES_ROOT", tmp_path / "releases")


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    d = tmp_path / "repo"
    d.mkdir()
    monkeypatch.setattr(
        r2r,
        "_remote_url",
        lambda _r, name: "git@github.com:sddcinfo/meetingscribe.git" if name == "origin" else None,
    )
    return d


@pytest.fixture
def gh_recorder(monkeypatch):
    calls: list[tuple[str, ...]] = []

    def _gh(*args, check=True):
        calls.append(args)
        return r2r.GhResult(0, "", "")

    monkeypatch.setattr(r2r, "_gh", _gh)
    return calls


def _inv(runner, repo, *extra):
    return runner.invoke(
        r2r.init_private,
        [
            "--repo",
            str(repo),
            "--private-name",
            "meetingscribe-private",
            "--initial-release-tag",
            "v1.0.0",
            "--initial-release-message",
            "v1.0.0 release",
            *extra,
        ],
    )


def test_refuses_when_current_public_missing(runner, repo, gh_recorder, monkeypatch):
    monkeypatch.setattr(r2r, "_gh_api_json", lambda *a, **k: None)
    result = _inv(runner, repo)
    assert result.exit_code != 0
    assert "not found" in result.output
    assert not any("PATCH" in " ".join(c) for c in gh_recorder)


def test_refuses_when_public_is_archived(runner, repo, gh_recorder, monkeypatch):
    monkeypatch.setattr(
        r2r,
        "_gh_api_json",
        lambda p, *a, **k: {"visibility": "public", "archived": True} if p == "/repos/sddcinfo/meetingscribe" else None,
    )
    result = _inv(runner, repo)
    assert result.exit_code != 0
    assert "archived" in result.output
    assert not any("PATCH" in " ".join(c) for c in gh_recorder)


def test_refuses_when_private_name_exists(runner, repo, gh_recorder, monkeypatch):
    def _api(p, *a, **k):
        if p == "/repos/sddcinfo/meetingscribe":
            return {"visibility": "public", "archived": False}
        if p == "/repos/sddcinfo/meetingscribe-private":
            return {"id": 999}  # already exists
        return None

    monkeypatch.setattr(r2r, "_gh_api_json", _api)
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    result = _inv(runner, repo)
    assert result.exit_code != 0
    assert "already exists" in result.output
    assert not any("PATCH" in " ".join(c) for c in gh_recorder)


def test_prod_target_without_allow_flag_aborts_before_any_api(runner, repo, gh_recorder, monkeypatch):
    """The prod-publish gate must fire at pre-flight (step 6.5) so the
    operator can't trip the inner gate mid-migration."""
    monkeypatch.delenv("SDDC_RELEASE_SKIP_SANDBOX", raising=False)

    def _api(p, *a, **k):
        if p == "/repos/sddcinfo/meetingscribe":
            return {"visibility": "public", "archived": False}
        return None

    monkeypatch.setattr(r2r, "_gh_api_json", _api)
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_verify_push_auth", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_snapshot_public", lambda o, n: {"owner": o, "name": n})
    monkeypatch.setattr(r2r, "_non_replayable_offenders", lambda s: [])

    result = _inv(runner, repo)
    assert result.exit_code != 0
    assert "production target" in result.output
    # crucially: no PATCH (rename/visibility) was issued
    assert not any(c[:2] == ("api", "-X") and "PATCH" in c for c in gh_recorder)


def test_dry_run_takes_no_action(runner, repo, gh_recorder, monkeypatch):
    def _api(p, *a, **k):
        if p == "/repos/sddcinfo/meetingscribe":
            return {"visibility": "public", "archived": False}
        return None

    monkeypatch.setattr(r2r, "_gh_api_json", _api)
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_verify_push_auth", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_snapshot_public", lambda o, n: {"owner": o, "name": n})
    monkeypatch.setattr(r2r, "_non_replayable_offenders", lambda s: [])

    result = _inv(runner, repo, "--allow-prod-first-publish", "--dry-run")
    assert result.exit_code == 0, result.output
    assert "[dry-run]" in result.output
    assert not any("PATCH" in " ".join(c) for c in gh_recorder)
