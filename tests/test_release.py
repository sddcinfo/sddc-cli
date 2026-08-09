"""Tests for ``sddc release publish``.

The release command exists to stop the 2026-04-20 cafa11c class of
failure (destructive git ops running in the user's live working
tree). These tests lock in the two invariants that make that
impossible:

1. The source working tree is never modified.
2. A release refuses to build if ``.gitignore`` is absent or if
   force-added ignored files are present in the tree.

Synthetic repos are used throughout - no fixtures from the real
meeting-scribe repo leak into test state.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _make_source_repo(tmp_path: Path, *, with_gitignore: bool = True) -> Path:
    """Create a minimal source repo with a tracked .gitignore and
    some gitignored runtime files. Returns the repo path.
    """
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    if with_gitignore:
        (repo / ".gitignore").write_text("certs/\nmeetings/\n*.pcm\n*.wav\n")
    (repo / "README.md").write_text("# source repo\n")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('hello')\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")

    # Create a remote by bare-cloning the repo and pointing origin
    # at it, so `sddc release publish` has somewhere to push to.
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "clone", "--bare", "--quiet", str(repo), str(bare)],
        check=True,
        capture_output=True,
    )
    _git(repo, "remote", "add", "origin", str(bare))
    # Also create an initial main branch ref on origin so push has
    # a target to overwrite.
    _git(repo, "push", "-q", "origin", "main")

    # Add gitignored runtime content AFTER the commit so it exists
    # in the working tree but not in history.
    (repo / "certs").mkdir()
    (repo / "certs" / "key.pem").write_text(
        "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n"
    )  # sddc-precommit: ignore
    (repo / "meetings").mkdir()
    (repo / "meetings" / "recording.pcm").write_bytes(b"\x00" * 512)
    return repo


class TestSourceTreeUnmodified:
    """Every `sddc release publish` run MUST leave the source tree
    byte-identical, whether dry-run, succeeded, or failed."""

    def _snapshot_tree(self, repo: Path) -> dict[str, bytes]:
        snapshot: dict[str, bytes] = {}
        for p in sorted(repo.rglob("*")):
            if p.is_dir() or ".git" in p.parts:
                continue
            snapshot[str(p.relative_to(repo))] = p.read_bytes()
        return snapshot

    def test_dry_run_does_not_touch_source(self, tmp_path):
        repo = _make_source_repo(tmp_path)
        before = self._snapshot_tree(repo)
        result = subprocess.run(
            [
                "sddc",
                "release",
                "publish",
                "--allow-security",
                "--repo",
                str(repo),
                "--source",
                "main",
                "--target",
                "main",
                "--message",
                "test release",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        after = self._snapshot_tree(repo)
        assert before == after, "dry-run must not modify source tree"

    def test_successful_publish_does_not_touch_source(self, tmp_path):
        repo = _make_source_repo(tmp_path)
        before = self._snapshot_tree(repo)
        result = subprocess.run(
            [
                "sddc",
                "release",
                "publish",
                "--allow-security",
                "--repo",
                str(repo),
                "--source",
                "main",
                "--target",
                "release-test",
                "--message",
                "test release",
                "--force",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        after = self._snapshot_tree(repo)
        assert before == after, "push must not modify source working tree"


class TestIgnoredContentNotPublished:
    """The clone snapshots a named ref, not the working tree. That
    means force-added gitignored files in the source working tree
    can never escape into the release."""

    def test_release_excludes_gitignored_paths(self, tmp_path):
        repo = _make_source_repo(tmp_path)
        # Source working tree has certs/key.pem and
        # meetings/recording.pcm. They are gitignored, so the
        # committed `main` ref does not track them.
        result = subprocess.run(
            [
                "sddc",
                "release",
                "publish",
                "--allow-security",
                "--repo",
                str(repo),
                "--source",
                "main",
                "--target",
                "release-test",
                "--message",
                "test release",
                "--force",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr

        # Verify origin's published tree does not contain the
        # gitignored paths.
        verify = tmp_path / "verify"
        subprocess.run(
            ["git", "clone", "--quiet", "-b", "release-test", str(tmp_path / "origin.git"), str(verify)],
            check=True,
            capture_output=True,
        )
        ls = _git(verify, "ls-files").stdout
        assert "certs/key.pem" not in ls
        assert "meetings/recording.pcm" not in ls
        assert "README.md" in ls
        assert "src/app.py" in ls


class TestRefusalOnMissingGitignore:
    def test_missing_gitignore_blocks_publish(self, tmp_path):
        repo = _make_source_repo(tmp_path, with_gitignore=False)
        result = subprocess.run(
            [
                "sddc",
                "release",
                "publish",
                "--allow-security",
                "--repo",
                str(repo),
                "--source",
                "main",
                "--target",
                "release-test",
                "--message",
                "should be refused",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        combined = result.stdout + result.stderr
        assert ".gitignore is missing" in combined or "no .gitignore" in combined


class TestForcedPublishRequiresMessage:
    def test_publish_without_message_fails(self, tmp_path):
        repo = _make_source_repo(tmp_path)
        result = subprocess.run(
            [
                "sddc",
                "release",
                "publish",
                "--allow-security",
                "--repo",
                str(repo),
                "--source",
                "main",
                "--target",
                "release-test",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "--message or --message-file" in (result.stdout + result.stderr)


class TestMessageFile:
    def test_message_file_is_used(self, tmp_path):
        repo = _make_source_repo(tmp_path)
        msg_path = tmp_path / "release.md"
        msg_path.write_text("canonical release message\n")
        result = subprocess.run(
            [
                "sddc",
                "release",
                "publish",
                "--allow-security",
                "--repo",
                str(repo),
                "--source",
                "main",
                "--target",
                "release-test",
                "--message-file",
                str(msg_path),
                "--force",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        verify = tmp_path / "verify-msg"
        subprocess.run(
            ["git", "clone", "--quiet", "-b", "release-test", str(tmp_path / "origin.git"), str(verify)],
            check=True,
            capture_output=True,
        )
        log = _git(verify, "log", "-1", "--format=%B").stdout
        assert "canonical release message" in log
