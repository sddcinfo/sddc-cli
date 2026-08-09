"""Unit tests for the two-repo helpers: URL parsing + the
non-replayable abort matrix.

The abort matrix is the safety net that prevents a wipe from
destroying state that cannot be reconstructed (secrets, webhook
secrets, release binaries, issues, custom labels, ...). One assertion
per kind, per the plan.
"""

from __future__ import annotations

import click
import pytest

from sddc import _release_run_dir as rundir
from sddc.commands import release_two_repo as r2r


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/sddcinfo/meeting-scribe.git", ("sddcinfo", "meeting-scribe")),
        ("https://github.com/sddcinfo/meeting-scribe", ("sddcinfo", "meeting-scribe")),
        ("git@github.com:sddcinfo/auto-sre.git", ("sddcinfo", "auto-sre")),
        ("git@github.com:sddcinfo/auto-sre", ("sddcinfo", "auto-sre")),
        # bare owner/name slug - the form --sandbox accepts
        ("sddcinfo/sandbox-release-test", ("sddcinfo", "sandbox-release-test")),
        ("sddcinfo/meeting-scribe", ("sddcinfo", "meeting-scribe")),
    ],
)
def test_parse_owner_repo(url, expected):
    assert r2r._parse_owner_repo(url) == expected


def test_parse_owner_repo_rejects_garbage():
    with pytest.raises(click.ClickException):
        r2r._parse_owner_repo("not-a-url")


def _clean_snapshot() -> dict:
    """A snapshot with nothing non-replayable present."""
    return {
        "owner": "sddcinfo",
        "name": "meeting-scribe",
        "repo_secrets": [],
        "dependabot_secrets": [],
        "environments": {"environments": []},
        "hooks": [],
        "release_assets": [],
        "issues_present": False,
        "discussions_present": False,
        "milestones_present": False,
        "pinned_present": False,
        "labels": [{"name": "bug"}, {"name": "enhancement"}],  # defaults only
    }


def test_clean_snapshot_has_no_offenders():
    assert r2r._non_replayable_offenders(_clean_snapshot()) == []


def test_actions_secret_aborts():
    snap = _clean_snapshot()
    snap["repo_secrets"] = [{"name": "HF_TOKEN"}]
    offenders = r2r._non_replayable_offenders(snap)
    assert any("Actions secrets" in o and "HF_TOKEN" in o for o in offenders)


def test_dependabot_secret_aborts():
    snap = _clean_snapshot()
    snap["dependabot_secrets"] = [{"name": "NPM_TOKEN"}]
    assert any("dependabot" in o for o in r2r._non_replayable_offenders(snap))


def test_webhook_with_secret_aborts():
    snap = _clean_snapshot()
    snap["hooks"] = [{"config": {"url": "https://hook.example", "secret": "x"}}]
    assert any("webhook with secret" in o for o in r2r._non_replayable_offenders(snap))


def test_webhook_without_secret_is_ok():
    snap = _clean_snapshot()
    snap["hooks"] = [{"config": {"url": "https://hook.example"}}]
    assert r2r._non_replayable_offenders(snap) == []


def test_release_assets_abort():
    snap = _clean_snapshot()
    snap["release_assets"] = [{"name": "binary.tar.gz"}]
    assert any("release binary assets" in o for o in r2r._non_replayable_offenders(snap))


def test_issues_abort():
    snap = _clean_snapshot()
    snap["issues_present"] = True
    assert any("issues" in o for o in r2r._non_replayable_offenders(snap))


def test_discussions_abort():
    snap = _clean_snapshot()
    snap["discussions_present"] = True
    assert any("discussions" in o for o in r2r._non_replayable_offenders(snap))


def test_milestones_abort():
    snap = _clean_snapshot()
    snap["milestones_present"] = True
    assert any("milestones" in o for o in r2r._non_replayable_offenders(snap))


def test_pinned_abort():
    snap = _clean_snapshot()
    snap["pinned_present"] = True
    assert any("pinned" in o for o in r2r._non_replayable_offenders(snap))


def test_default_labels_do_not_abort_but_custom_do():
    snap = _clean_snapshot()
    snap["labels"] = [
        {"name": "bug"},
        {"name": "good first issue"},
        {"name": "needs-customer-repro"},  # custom
    ]
    offenders = r2r._non_replayable_offenders(snap)
    assert any("custom labels" in o and "needs-customer-repro" in o for o in offenders)


def test_all_nine_default_labels_alone_are_clean():
    snap = _clean_snapshot()
    snap["labels"] = [{"name": n} for n in r2r._DEFAULT_LABELS]
    assert r2r._non_replayable_offenders(snap) == []


class TestRecreatePublicRedirectBug:
    """Regression: after init-private renames meeting-scribe →
    meeting-scribe-private, GET /repos/sddcinfo/meeting-scribe follows
    GitHub's rename redirect and returns 200 with full_name =
    meeting-scribe-private. _recreate_public MUST NOT be fooled into
    skipping creation - that left the public URL a bare redirect (404
    for anonymous users) in the first real meeting-scribe run."""

    def _gh_calls_recorder(self, monkeypatch, existing_full_name):
        calls = []

        def fake_gh(*args, check=True):
            calls.append(args)
            return r2r.GhResult(0, "", "")

        def fake_api_json(path, *extra):
            if path == "/repos/sddcinfo/meeting-scribe":
                if existing_full_name is None:
                    return None
                return {"full_name": existing_full_name}
            return None

        monkeypatch.setattr(r2r, "_gh", fake_gh)
        monkeypatch.setattr(r2r, "_gh_api_json", fake_api_json)
        return calls

    def test_redirect_alias_does_not_skip_creation(self, monkeypatch):
        # GET returns the RENAMED private repo (the redirect) - the
        # fresh public does not actually exist yet.
        calls = self._gh_calls_recorder(monkeypatch, existing_full_name="sddcinfo/meeting-scribe-private")
        r2r._recreate_public("sddcinfo", "meeting-scribe", {"repo_meta": {}})
        assert any(c[:3] == ("api", "-X", "POST") and "/user/repos" in c for c in calls), (
            "must POST /user/repos when GET only resolved the rename redirect"
        )

    def test_real_existing_public_skips_creation(self, monkeypatch):
        # GET returns a repo whose full_name actually matches → it
        # genuinely exists; recreate must be skipped (idempotent).
        calls = self._gh_calls_recorder(monkeypatch, existing_full_name="sddcinfo/meeting-scribe")
        r2r._recreate_public("sddcinfo", "meeting-scribe", {"repo_meta": {}})
        assert not any(c[:3] == ("api", "-X", "POST") and "/user/repos" in c for c in calls), (
            "must NOT recreate a repo that genuinely exists at the path"
        )

    def test_absent_repo_creates(self, monkeypatch):
        calls = self._gh_calls_recorder(monkeypatch, existing_full_name=None)
        r2r._recreate_public("sddcinfo", "meeting-scribe", {"repo_meta": {}})
        assert any(c[:3] == ("api", "-X", "POST") and "/user/repos" in c for c in calls)


class TestGhApiJsonProGated403:
    """Regression: branch protection on a free-tier PRIVATE repo
    returns 403 'Upgrade to GitHub Pro'. _gh_api_json must treat that
    like 'absent' (None), not raise - raising stranded the first
    meeting-scribe migration mid-rename."""

    def test_pro_gated_403_returns_none(self, monkeypatch):
        def fake_gh(*args, check=True):
            return r2r.GhResult(
                1,
                "",
                "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)",
            )

        monkeypatch.setattr(r2r, "_gh", fake_gh)
        assert r2r._gh_api_json("/repos/sddcinfo/x/branches/main/protection") is None

    def test_other_403_still_raises(self, monkeypatch):
        def fake_gh(*args, check=True):
            return r2r.GhResult(1, "", "gh: Forbidden - bad scope (HTTP 403)")

        monkeypatch.setattr(r2r, "_gh", fake_gh)
        with pytest.raises(click.ClickException):
            r2r._gh_api_json("/repos/sddcinfo/x")


class TestVerifyPushAuthFirstPublish:
    """Regression: on a first publish the public repo has never existed, so
    ls-remote 'not found' is permanent, not a post-rename window, and the
    retry loop burned ~95s then aborted a valid run. An authenticated API
    404 (owner token, own org) must pass the preflight (create-fresh runs
    before any push); a repo the API can still see keeps the abort."""

    def _arm(self, monkeypatch, api_result):
        import subprocess as sp

        from sddc.commands.release_two_repo import _helpers

        monkeypatch.setattr(r2r, "_gh", lambda *a, **k: r2r.GhResult(0, "", ""))
        monkeypatch.setattr(r2r, "_gh_api_json", lambda *a, **k: api_result)
        monkeypatch.setattr(r2r, "_env_passthrough", lambda: {})
        monkeypatch.setattr("time.sleep", lambda s: None)

        def fake_run(cmd, **kw):
            return sp.CompletedProcess(cmd, 128, "", "fatal: repository 'https://github.com/sddcinfo/x.git/' not found")

        monkeypatch.setattr(_helpers.subprocess, "run", fake_run)

    def test_api_confirmed_absent_passes(self, monkeypatch):
        self._arm(monkeypatch, None)
        r2r._verify_push_auth("https://github.com/sddcinfo/x.git")

    def test_api_visible_repo_still_aborts(self, monkeypatch):
        self._arm(monkeypatch, {"full_name": "sddcinfo/x"})
        with pytest.raises(click.ClickException):
            r2r._verify_push_auth("https://github.com/sddcinfo/x.git")


class TestGhApiJsonGraphqlNotFound:
    """Regression: a first publish snapshots a public repo that has never
    existed. GraphQL reports that as 'Could not resolve to a Repository'
    (exit 1, no HTTP 404 in stderr), which must read as absent (None) so
    the downstream create-fresh path runs instead of stranding the wipe."""

    def test_graphql_missing_repo_returns_none(self, monkeypatch):
        def fake_gh(*args, check=True):
            return r2r.GhResult(
                1,
                "",
                "gh: Could not resolve to a Repository with the name 'sddcinfo/x'. (repository)",
            )

        monkeypatch.setattr(r2r, "_gh", fake_gh)
        assert r2r._gh_api_json("graphql", "-f", "query={}") is None


def test_restore_config_enables_actions_before_pages(monkeypatch):
    """A wiped+recreated mirror lands with Actions disabled (this account defaults
    new repos to Actions off), so restore must PUT actions/permissions enabled=true,
    and BEFORE it enables Pages: the wiki-pages deploy workflow (which the publish
    health probe waits on) cannot run with Actions disabled."""
    calls: list[tuple[str, ...]] = []

    def _gh(*args, check=True):
        calls.append(args)
        return r2r.GhResult(0, "", "")

    monkeypatch.setattr(r2r, "_gh", _gh)
    monkeypatch.setattr(r2r, "_gh_api_json", lambda *a, **k: None)
    monkeypatch.setattr(rundir, "gh_paginate", lambda *a, **k: [])

    r2r._restore_replayable_config("sddcinfo", "meetingscribe", {})

    def _first_idx(needle: str) -> int:
        for i, c in enumerate(calls):
            if any(needle in str(a) for a in c):
                return i
        return -1

    actions_i = _first_idx("/repos/sddcinfo/meetingscribe/actions/permissions")
    pages_i = _first_idx("/repos/sddcinfo/meetingscribe/pages")
    assert actions_i != -1, "actions/permissions enable PUT was never issued"
    assert pages_i != -1, "pages enable was never issued"
    assert actions_i < pages_i, "Actions must be enabled before Pages"
    enable_call = calls[actions_i]
    assert "PUT" in enable_call and "enabled=true" in enable_call
