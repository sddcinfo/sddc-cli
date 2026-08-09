"""Tests for ``sddc repo rename-check``.

Git and gh are exercised through the :mod:`release_two_repo` seam surface
(``r2r._git`` / ``r2r._gh``), the same patch points the two-repo release
tests use - so no real git repo or network is touched.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sddc.commands import release_two_repo as r2r
from sddc.commands import repo_rename as rr
from sddc.commands.release_two_repo import GhResult


class _GitResult:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def fake_world(monkeypatch):
    """Wire r2r._git + r2r._gh against an in-memory remote/canonical map.

    remotes:   {remote_name: configured_url}
    canonical: {"owner/name": "owner/current-name"}  (rename redirects)
                a key absent from canonical => 404 (MISSING)
    """
    state = {"remotes": {}, "canonical": {}, "set_url_calls": []}

    def fake_git(cwd, *args, check=True):
        if args[:1] == ("remote",) and len(args) == 1:
            return _GitResult(0, "\n".join(state["remotes"]))
        if args[:2] == ("remote", "get-url"):
            url = state["remotes"].get(args[2])
            return _GitResult(0, url) if url else _GitResult(2, "", "no such remote")
        if args[:2] == ("remote", "set-url"):
            state["set_url_calls"].append((args[2], args[3]))
            state["remotes"][args[2]] = args[3]
            return _GitResult(0)
        return _GitResult(0)

    def fake_gh(*args, check=True):
        # _gh_api_json calls _gh("api", "/repos/owner/name", ...)
        assert args[0] == "api"
        slug = args[1].removeprefix("/repos/")
        canonical = state["canonical"].get(slug)
        if canonical is None:
            return GhResult(1, "", "gh: Not Found (HTTP 404)")
        return GhResult(0, json.dumps({"full_name": canonical}), "")

    monkeypatch.setattr(r2r, "_git", fake_git)
    monkeypatch.setattr(r2r, "_gh", fake_gh)
    return state


def test_ok_when_remote_matches_canonical(fake_world):
    fake_world["remotes"] = {"origin": "https://github.com/sddcinfo/scribe.git"}
    fake_world["canonical"] = {"sddcinfo/scribe": "sddcinfo/scribe"}
    row = rr._check_remote("scribe", Path("/x"), "origin")
    assert row["status"] == "OK"
    assert row["fix"] is None


def test_detects_rename_and_suggests_https_fix(fake_world):
    fake_world["remotes"] = {"origin": "https://github.com/sddcinfo/old-name.git"}
    fake_world["canonical"] = {"sddcinfo/old-name": "sddcinfo/new-name"}
    row = rr._check_remote("old-name", Path("/x"), "origin")
    assert row["status"] == "RENAMED"
    assert row["canonical"] == "sddcinfo/new-name"
    assert row["fix"] == "https://github.com/sddcinfo/new-name.git"


def test_rename_detected_through_ssh_remote(fake_world):
    fake_world["remotes"] = {"origin": "git@github.com:sddcinfo/old.git"}
    fake_world["canonical"] = {"sddcinfo/old": "sddcinfo/renamed"}
    row = rr._check_remote("old", Path("/x"), "origin")
    assert row["status"] == "RENAMED"
    # fix normalizes to https (org rule: HTTPS, never SSH)
    assert row["fix"] == "https://github.com/sddcinfo/renamed.git"


def test_missing_repo_is_flagged(fake_world):
    fake_world["remotes"] = {"origin": "https://github.com/sddcinfo/ghost.git"}
    fake_world["canonical"] = {}  # 404
    row = rr._check_remote("ghost", Path("/x"), "origin")
    assert row["status"] == "MISSING"


def test_apply_fixes_calls_set_url_and_marks_fixed(fake_world):
    fake_world["remotes"] = {"origin": "https://github.com/sddcinfo/old.git"}
    fake_world["canonical"] = {"sddcinfo/old": "sddcinfo/new"}
    rows = [rr._check_remote("old", Path("/x"), "origin")]
    fixed = rr._apply_fixes(rows)
    assert fixed == 1
    assert rows[0]["status"] == "FIXED"
    assert fake_world["set_url_calls"] == [("origin", "https://github.com/sddcinfo/new.git")]
