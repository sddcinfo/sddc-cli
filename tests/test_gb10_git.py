"""Tests for gb10_git - the shared appliance update-path git plumbing.

Exercises the real git commands against throwaway repos (no mocking), so the
fetch/reset/tag/ref logic is validated end-to-end.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sddc.commands import gb10_git
from sddc.output import SddcError


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(repo),
            "PATH": __import__("os").environ["PATH"],
        },
    ).stdout.strip()


def _commit(repo: Path, msg: str, content: str) -> None:
    (repo / "f.txt").write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-b", "main")
    _commit(r, "c1", "one")
    _git(r, "tag", "v1.0.0")
    _commit(r, "c2", "two")
    _git(r, "tag", "v1.2.0")
    return r


def test_public_repo_url_known_and_unknown():
    assert gb10_git.public_repo_url("meetingscribe").endswith("/meetingscribe.git")
    assert gb10_git.public_repo_url("autosre").endswith("/autosre.git")
    with pytest.raises(SddcError):
        gb10_git.public_repo_url("nope")


def test_latest_tag_picks_highest_semver(repo: Path):
    assert gb10_git.latest_tag(repo) == "v1.2.0"


def test_reset_to_tag_moves_tree(repo: Path):
    gb10_git.reset_to_tag(repo, "v1.0.0")
    assert (repo / "f.txt").read_text() == "one"
    gb10_git.reset_to_tag(repo, "v1.2.0")
    assert (repo / "f.txt").read_text() == "two"


def test_reset_to_missing_tag_raises(repo: Path):
    with pytest.raises(SddcError):
        gb10_git.reset_to_tag(repo, "v9.9.9")


def test_checkout_latest_tag_no_fetch(repo: Path):
    # move off the tip first
    gb10_git.reset_to_tag(repo, "v1.0.0")
    tag = gb10_git.checkout_latest_tag(repo, fetch=False)
    assert tag == "v1.2.0"
    assert (repo / "f.txt").read_text() == "two"


def test_is_dirty(repo: Path):
    assert gb10_git.is_dirty(repo) is False
    (repo / "f.txt").write_text("dirty")
    assert gb10_git.is_dirty(repo) is True


def test_private_refs_clean(repo: Path):
    # only main + vX tags → no offenders
    assert gb10_git.private_refs(repo) == []


def test_private_refs_flags_dev_branch_and_nonversion_tag(repo: Path):
    _git(repo, "branch", "dev")
    _git(repo, "tag", "internal-snapshot")
    offenders = gb10_git.private_refs(repo)
    assert "refs/heads/dev" in offenders
    assert "refs/tags/internal-snapshot" in offenders
    assert "refs/heads/main" not in offenders
    assert "refs/tags/v1.0.0" not in offenders


def test_set_origin_to_public_and_origin_url(repo: Path):
    _git(repo, "remote", "add", "origin", "/tmp/seed.bundle")
    url = gb10_git.set_origin_to_public(repo, "autosre")
    assert url.endswith("/autosre.git")
    assert gb10_git.origin_url(repo) == url


def test_fetch_and_checkout_from_local_remote(tmp_path: Path, repo: Path):
    """A bundle-seeded clone fetches new tags from origin and resets to them."""
    # `repo` plays the role of the public remote.
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(repo), str(clone))
    # add a newer release to the remote
    _commit(repo, "c3", "three")
    _git(repo, "tag", "v2.0.0")
    # clone fetches + resets to the new latest tag
    tag = gb10_git.checkout_latest_tag(clone, fetch=True)
    assert tag == "v2.0.0"
    assert (clone / "f.txt").read_text() == "three"


def test_remote_has_tags(tmp_path: Path, repo: Path):
    clone = tmp_path / "clone2"
    _git(tmp_path, "clone", str(repo), str(clone))
    reachable, count, err = gb10_git.remote_has_tags(clone)
    assert reachable is True
    assert count >= 2
    assert err == ""


def test_latest_remote_tag_picks_highest_semver(repo: Path):
    # `repo` (a real local repo) doubles as the "remote" URL; ls-remote works
    # against a path. v1.10.0 must beat v1.2.0 (numeric, not lexical).
    _git(repo, "tag", "v1.10.0")
    assert gb10_git.latest_remote_tag(str(repo)) == "v1.10.0"


def test_latest_remote_tag_unreachable_returns_none():
    assert gb10_git.latest_remote_tag("/nonexistent/repo.git", timeout=5) is None


def test_current_tag(repo: Path):
    gb10_git.reset_to_tag(repo, "v1.0.0")
    assert gb10_git.current_tag(repo) == "v1.0.0"


def test_on_release_tag(repo: Path):
    gb10_git.reset_to_tag(repo, "v1.2.0")
    assert gb10_git.on_release_tag(repo) is True
    _commit(repo, "c3", "three")  # move HEAD off the tag
    assert gb10_git.on_release_tag(repo) is False


def test_fetch_public_tags_force_updates_moved_tag(tmp_path: Path):
    # The wipe-and-republish case: a fixed tag (v1.0) is re-pointed at a new
    # commit upstream. A clone that already has the old v1.0 must update it.
    # Without --force, `git fetch --tags` refuses ("would clobber existing tag")
    # and every onboarded box is frozen at its first-synced release; the fix
    # force-updates the moved tag.
    up = tmp_path / "up"
    up.mkdir()
    _git(up, "init", "-b", "main")
    _commit(up, "c1", "one")
    _git(up, "tag", "v1.0")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(up), str(clone))
    first = _git(clone, "rev-list", "-n1", "v1.0")

    _commit(up, "c2", "two")
    _git(up, "tag", "-f", "v1.0")  # move the tag upstream
    moved = _git(up, "rev-list", "-n1", "v1.0")
    assert moved != first

    gb10_git.fetch_public_tags(clone, remote="origin")
    assert _git(clone, "rev-list", "-n1", "v1.0") == moved
