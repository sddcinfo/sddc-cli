"""Tests for `sddc repo push` (serialized, policy-checked push)."""

from __future__ import annotations

import fcntl
import subprocess
from pathlib import Path

import pytest

from sddc.commands import repo_push
from sddc.output import SddcError


def test_policy_refuses_non_dev_branch():
    with pytest.raises(SddcError, match="only dev is hand-pushed"):
        repo_push.check_policy("main", "https://github.com/sddcinfo/sddc-cli-private.git")
    with pytest.raises(SddcError, match="only dev is hand-pushed"):
        repo_push.check_policy("feature/x", "https://github.com/sddcinfo/sddc-cli-private.git")


def test_policy_refuses_public_mirror_origin():
    # release tooling can flip a clone's origin to the public mirror mid-release
    with pytest.raises(SddcError, match="wipe-republished"):
        repo_push.check_policy("dev", "https://github.com/sddcinfo/autosre.git")


def test_policy_allows_private_and_sanctioned():
    assert repo_push.check_policy("dev", "https://github.com/sddcinfo/meetingscribe-private.git") == (
        "sddcinfo/meetingscribe-private"
    )
    assert repo_push.check_policy("dev", "https://github.com/sddcinfo/sddcinfo.git") == "sddcinfo/sddcinfo"
    assert repo_push.check_policy("dev", "https://github.com/sddcinfo/sddcinfo.github.io.git") == (
        "sddcinfo/sddcinfo.github.io"
    )


def test_policy_main_only_data_repo():
    # munted-man has no dev branch: main is its hand-pushed branch, dev is not
    assert repo_push.check_policy("main", "https://github.com/sddcinfo/munted-man.git") == ("sddcinfo/munted-man")
    with pytest.raises(SddcError, match="only main is hand-pushed"):
        repo_push.check_policy("dev", "https://github.com/sddcinfo/munted-man.git")
    # the exception is per-repo: main stays refused everywhere else
    with pytest.raises(SddcError, match="only dev is hand-pushed"):
        repo_push.check_policy("main", "https://github.com/sddcinfo/meetingscribe-private.git")


def test_push_lock_serializes(tmp_path):
    first = repo_push.acquire_push_lock(tmp_path, timeout_s=5)
    # a second acquirer must NOT get the lock while the first holds it
    contender = (tmp_path / "sddc-push.lock").open("w")
    with pytest.raises(BlockingIOError):
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    first.close()
    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released -> acquirable
    contender.close()


def test_push_lock_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(repo_push, "_LOCK_POLL_S", 0.01)
    holder = repo_push.acquire_push_lock(tmp_path, timeout_s=5)
    monkeypatch.setattr(repo_push.time, "monotonic", _FakeClock().tick)
    with pytest.raises(SddcError, match="held the lock"):
        repo_push.acquire_push_lock(tmp_path, timeout_s=5)
    holder.close()


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def tick(self):
        self.now += 3.0
        return self.now


def test_push_cmd_invokes_git_push_origin_dev(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, cwd=None, check=False, **kw):
        calls.append(argv)
        if kw.get("capture_output"):
            out = {
                ("rev-parse", "--show-toplevel"): str(tmp_path),
                ("rev-parse", "--path-format=absolute", "--git-common-dir"): str(tmp_path / ".git"),
                ("branch", "--show-current"): "dev",
                ("remote", "get-url", "origin"): "https://github.com/sddcinfo/sddc-cli-private.git",
            }[tuple(argv[1:])]
            return subprocess.CompletedProcess(argv, 0, stdout=out + "\n", stderr="")
        return subprocess.CompletedProcess(argv, 0)

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(repo_push.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        repo_push.push_cmd.callback(path=Path(tmp_path), timeout_s=5)
    assert exc.value.code == 0
    assert calls[-1] == ["git", "push", "origin", "dev"]
