"""Tests for the durable run-dir helper.

The run dir is the only thing that lets `wipe-and-publish` recover from
a crash between the destructive call and the orphan push, so its
contract (durable, never auto-deleted, phase-tracked) is load-bearing.
"""

from __future__ import annotations

import json

import click
import pytest

from sddc import _release_run_dir as rundir


@pytest.fixture(autouse=True)
def _isolate_releases_root(tmp_path, monkeypatch):
    monkeypatch.setattr(rundir, "_RELEASES_ROOT", tmp_path / "releases")


def test_allocate_creates_durable_0700_dir_with_preflight_phase():
    rd = rundir.allocate("meeting-scribe", "v1.0.0")
    assert rd.path.is_dir()
    assert (rd.path.stat().st_mode & 0o777) == 0o700
    assert rd.read_phase() == "preflight"
    assert rd.run_id.endswith("-meeting-scribe-v1.0.0")


def test_phase_transitions_round_trip():
    rd = rundir.allocate("repo", "v1")
    for ph in ("delete-pending", "deleted", "recreated", "pushed", "succeeded"):
        rd.set_phase(ph)
        assert rd.read_phase() == ph


def test_set_phase_rejects_unknown_phase():
    rd = rundir.allocate("repo", "v1")
    with pytest.raises(click.ClickException):
        rd.set_phase("not-a-real-phase")


def test_init_private_vocab_is_separate():
    rd = rundir.allocate("repo", "v1")
    rd.set_phase("renamed", vocab=rundir.INIT_PRIVATE_PHASES)
    assert rd.read_phase() == "renamed"
    # 'renamed' is NOT in the wipe-and-publish vocab
    with pytest.raises(click.ClickException):
        rd.set_phase("renamed")


def test_resolve_rejects_path_traversal():
    with pytest.raises(click.ClickException):
        rundir.resolve("../etc")
    with pytest.raises(click.ClickException):
        rundir.resolve("a/b")


def test_resolve_roundtrips_allocated_dir():
    rd = rundir.allocate("repo", "v2")
    again = rundir.resolve(rd.run_id)
    assert again.path == rd.path


def test_list_runs_only_matches_valid_run_ids(tmp_path):
    rundir._RELEASES_ROOT.mkdir(parents=True)
    (rundir._RELEASES_ROOT / "garbage").mkdir()
    rd = rundir.allocate("repo", "v3")
    listed = [r.run_id for r in rundir.list_runs()]
    assert rd.run_id in listed
    assert "garbage" not in listed


def test_prune_removes_dir():
    rd = rundir.allocate("repo", "v4")
    assert rd.path.exists()
    rundir.prune(rd)
    assert not rd.path.exists()


def test_audit_artifacts_persist():
    rd = rundir.allocate("repo", "v5")
    rd.write_cli_args({"command": "wipe-and-publish", "tag": "v5"})
    rd.write_source_sha("deadbeef")
    rd.write_snapshot({"owner": "sddcinfo", "name": "repo"})
    assert json.loads(rd.cli_args_file.read_text())["tag"] == "v5"
    assert rd.read_source_sha() == "deadbeef"
    assert rd.read_snapshot()["name"] == "repo"


def test_gh_paginate_concatenates_multi_page(monkeypatch):
    """gh --paginate emits one JSON array per page; the helper must
    concatenate all of them."""

    class _Proc:
        returncode = 0
        stdout = '[{"id": 1}]\n[{"id": 2}, {"id": 3}]\n'
        stderr = ""

    monkeypatch.setattr(rundir.subprocess, "run", lambda *a, **k: _Proc())
    items = rundir.gh_paginate("/repos/x/y/releases")
    assert [i["id"] for i in items] == [1, 2, 3]


def test_gh_paginate_passes_jq_selector(monkeypatch):
    """Envelope endpoints (actions/secrets etc.) must be unwrapped via
    the jq selector so callers never see the {total_count,...} wrapper
    as if it were a single element."""
    captured = {}

    class _Proc:
        returncode = 0
        stdout = '{"name": "HF_TOKEN"}\n'
        stderr = ""

    def _run(cmd, **k):
        captured["cmd"] = cmd
        return _Proc()

    monkeypatch.setattr(rundir.subprocess, "run", _run)
    items = rundir.gh_paginate("/repos/x/y/actions/secrets", jq=".secrets[]")
    assert "--jq" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--jq") + 1] == ".secrets[]"
    assert items == [{"name": "HF_TOKEN"}]


def test_gh_paginate_404_returns_empty(monkeypatch):
    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "gh: Not Found (HTTP 404)"

    monkeypatch.setattr(rundir.subprocess, "run", lambda *a, **k: _Proc())
    assert rundir.gh_paginate("/repos/x/y/pages") == []


def test_gh_paginate_pro_gated_403_returns_empty(monkeypatch):
    """Rulesets etc. on a free-tier PRIVATE repo return 403 'Upgrade
    to GitHub Pro'. gh_paginate must treat that like 404 (empty), not
    raise - raising stranded the meeting-scribe recovery mid-rename."""

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"

    monkeypatch.setattr(rundir.subprocess, "run", lambda *a, **k: _Proc())
    assert rundir.gh_paginate("/repos/x/y/rulesets") == []


def test_gh_paginate_raises_on_real_error(monkeypatch):
    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "gh: 500 server error"

    monkeypatch.setattr(rundir.subprocess, "run", lambda *a, **k: _Proc())
    with pytest.raises(click.ClickException):
        rundir.gh_paginate("/repos/x/y/releases")
