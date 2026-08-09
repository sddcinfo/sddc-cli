"""Guard-rail tests for `sddc release wipe-and-publish`.

The destructive flow must refuse loudly and BEFORE any irreversible
server call when:
  * the confirmation token is missing / wrong
  * a production target is hit without the sandbox rehearsal opt-out
  * non-replayable state is present on the public repo

These tests assert the abort happens before any ``gh api -X DELETE``.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sddc import _release_run_dir as rundir
from sddc.commands import release_two_repo as r2r


@pytest.fixture(autouse=True)
def _isolate_releases_root(tmp_path, monkeypatch):
    """Never write run dirs into the user's real ~/.cache during tests."""
    monkeypatch.setattr(rundir, "_RELEASES_ROOT", tmp_path / "releases")


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def fake_repo(tmp_path, monkeypatch):
    """A repo dir with a 'public' remote pointing at a sandbox URL."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def _remote_url(_repo, name):
        return {
            "origin": "git@github.com:sddcinfo/meetingscribe-private.git",
            "public": "https://github.com/sddcinfo/meetingscribe.git",
        }.get(name)

    monkeypatch.setattr(r2r, "_remote_url", _remote_url)
    return repo


@pytest.fixture
def gh_recorder(monkeypatch):
    """Record every _gh invocation; _gh_api_json returns canned data."""
    calls: list[tuple[str, ...]] = []

    def _gh(*args, check=True):
        calls.append(args)
        return r2r.GhResult(0, "", "")

    monkeypatch.setattr(r2r, "_gh", _gh)
    return calls


def test_missing_confirmation_token_refuses(runner, fake_repo, gh_recorder):
    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
        ],
    )
    assert result.exit_code != 0
    assert "--yes-i-want-to-wipe" in result.output
    assert not any("DELETE" in " ".join(c) for c in gh_recorder)


def test_wrong_confirmation_token_refuses(runner, fake_repo, gh_recorder):
    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
            "--yes-i-want-to-wipe",
            "WRONG",
        ],
    )
    assert result.exit_code != 0
    assert not any("DELETE" in " ".join(c) for c in gh_recorder)


def test_baseline_name_override_reaches_publish(runner, fake_repo, monkeypatch):
    """F3: `--baseline-name` flows through to `_publish_to` so a --sandbox
    rehearsal gates against the REAL repo baseline, not an empty one."""
    captured = {}

    def _capture_publish(**kwargs):
        captured.update(kwargs)

    # _commands.py calls _publish_to directly (by value), so patch it there.
    monkeypatch.setattr("sddc.commands.release_two_repo._commands._publish_to", _capture_publish)
    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
            "--sandbox",
            "sddcinfo/meetingscribe-sandbox",
            "--baseline-name",
            "meetingscribe",
            "--yes-i-want-to-wipe",
            "meetingscribe-sandbox",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["public_name"] == "meetingscribe-sandbox"
    assert captured["baseline_name"] == "meetingscribe"


def test_sandbox_gate_blocks_prod_target(runner, fake_repo, gh_recorder, monkeypatch):
    """Production target + no SDDC_RELEASE_SKIP_SANDBOX → abort before
    any destructive call."""
    monkeypatch.delenv("SDDC_RELEASE_SKIP_SANDBOX", raising=False)
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_resolve_source_ref", lambda *a, **k: "abc123")
    monkeypatch.setattr(r2r, "_snapshot_public", lambda o, n: {"owner": o, "name": n})
    monkeypatch.setattr(r2r, "_non_replayable_offenders", lambda s: [])

    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
            "--yes-i-want-to-wipe",
            "meetingscribe",
        ],
    )
    assert result.exit_code != 0
    assert "production target" in result.output
    assert not any("DELETE" in " ".join(c) for c in gh_recorder)


def test_non_replayable_state_aborts_before_delete(runner, fake_repo, gh_recorder, monkeypatch):
    monkeypatch.setenv("SDDC_RELEASE_SKIP_SANDBOX", "1")
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_resolve_source_ref", lambda *a, **k: "abc123")
    monkeypatch.setattr(
        r2r,
        "_snapshot_public",
        lambda o, n: {"owner": o, "name": n, "repo_secrets": [{"name": "HF_TOKEN"}]},
    )

    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
            "--yes-i-want-to-wipe",
            "meetingscribe",
        ],
    )
    assert result.exit_code != 0
    assert "non-replayable state" in result.output
    assert not any("DELETE" in " ".join(c) for c in gh_recorder)


def test_dry_run_takes_no_destructive_action(runner, fake_repo, gh_recorder):
    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "[dry-run]" in result.output
    assert not any("DELETE" in " ".join(c) for c in gh_recorder)


def test_skip_sandbox_gate_is_not_a_cli_flag(runner, fake_repo):
    """The internal skip_sandbox_gate must NOT be reachable from the
    shell - only init-private's code path may set it."""
    result = runner.invoke(
        r2r.wipe_and_publish,
        [
            "--repo",
            str(fake_repo),
            "--source",
            "v1.0.1",
            "--tag",
            "v1.0.1",
            "--message",
            "x",
            "--skip-sandbox-gate",
            "--yes-i-want-to-wipe",
            "meetingscribe",
        ],
    )
    assert result.exit_code != 0
    assert "no such option" in result.output.lower()


def test_health_probe_unconfirmed_workflow_is_terminal_unverified(tmp_path, monkeypatch):
    """F6: when the wiki Pages deploy itself fails, leave the run terminal
    `published-unverified` and RAISE - never overwrite it with `succeeded`."""
    import click

    phases: list[str] = []

    class _RD:
        path = tmp_path

        def set_phase(self, p):
            phases.append(p)

    def _api(endpoint):
        if endpoint.endswith("/contents/.gitignore?ref=main"):
            return {}
        if "/actions/runs" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "name": "Wiki (GitHub Pages)",
                        "path": ".github/workflows/wiki-pages.yml",
                        "status": "completed",
                        "conclusion": "failure",
                    }
                ]
            }
        return {"default_branch": "main"}

    monkeypatch.setattr(r2r, "_gh_api_json", _api)
    monkeypatch.setattr(r2r, "_gh", lambda *a, **k: r2r.GhResult(0, "", ""))
    with pytest.raises(click.ClickException, match="published-unverified"):
        r2r._health_probe("sddcinfo", "meetingscribe", _RD())
    assert phases == ["published-unverified"]


def test_health_probe_pages_success_despite_unrelated_ci_failure(tmp_path, monkeypatch):
    """A fast-failing unrelated workflow (e.g. file-size ceiling / prose hygiene)
    must NOT trip published-unverified: the probe keys on the wiki Pages deploy,
    which here succeeds, so the probe returns cleanly even though another run
    failed."""

    class _RD:
        path = tmp_path

        def set_phase(self, p):
            raise AssertionError(f"must not set phase on success, got {p}")

    def _api(endpoint):
        if endpoint.endswith("/contents/.gitignore?ref=main"):
            return {}
        if "/actions/runs" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "name": "file-size ceiling",
                        "path": ".github/workflows/ceiling.yml",
                        "status": "completed",
                        "conclusion": "failure",
                    },
                    {
                        "name": "Wiki (GitHub Pages)",
                        "path": ".github/workflows/wiki-pages.yml",
                        "status": "completed",
                        "conclusion": "success",
                    },
                ]
            }
        return {"default_branch": "main"}

    monkeypatch.setattr(r2r, "_gh_api_json", _api)
    monkeypatch.setattr(r2r, "_gh", lambda *a, **k: r2r.GhResult(0, "", ""))
    # Returns None (no raise) - the failing ceiling run is ignored.
    assert r2r._health_probe("sddcinfo", "website", _RD()) is None


def test_health_probe_dispatches_wiki_pages_and_accepts_dispatch_run(tmp_path, monkeypatch):
    """The orphan push that would trigger wiki-pages fires while the fresh repo
    still has Actions disabled, so the probe must dispatch the deploy itself and
    accept the resulting workflow_dispatch run (not just event=push runs)."""
    gh_calls: list[tuple] = []

    class _RD:
        path = tmp_path

        def set_phase(self, p):
            raise AssertionError(f"must not set phase on success, got {p}")

    def _api(endpoint):
        if endpoint.endswith("/contents/.gitignore?ref=main"):
            return {}
        if "/actions/runs" in endpoint:
            # event filter must be gone: a dispatch-triggered run, not a push.
            assert "event=push" not in endpoint
            return {
                "workflow_runs": [
                    {
                        "name": "Wiki (GitHub Pages)",
                        "path": ".github/workflows/wiki-pages.yml",
                        "event": "workflow_dispatch",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ]
            }
        return {"default_branch": "main"}

    def _gh(*args, check=True):
        gh_calls.append(args)
        return r2r.GhResult(0, "", "")

    monkeypatch.setattr(r2r, "_gh_api_json", _api)
    monkeypatch.setattr(r2r, "_gh", _gh)
    assert r2r._health_probe("sddcinfo", "meetingscribe", _RD()) is None
    assert any("POST" in c and any("wiki-pages.yml/dispatches" in str(a) for a in c) for c in gh_calls), (
        "probe must dispatch the wiki-pages workflow"
    )


def test_atomic_push_fails_loud_on_sha_mismatch(tmp_path, monkeypatch):
    """_atomic_push_branch_and_tag must refuse when a remote ref points
    at a different SHA (another run wrote there)."""
    clone = tmp_path / "clone"
    clone.mkdir()

    seq = {
        ("remote", "get-url", "public-target"): r2r_result(1),
        ("remote", "add", "public-target"): r2r_result(0),
        ("tag", "-f"): r2r_result(0),
        ("rev-parse", "HEAD"): r2r_result(0, "ORPHANSHA\n"),
    }

    def fake_git(cwd, *args, check=True):
        if args[:2] == ("ls-remote",):
            pass
        if args[0] == "ls-remote" and "refs/heads/main" in args:
            return r2r_result(0, "DIFFERENTSHA\trefs/heads/main\n")
        if args[0] == "ls-remote":
            return r2r_result(0, "")
        for prefix, res in seq.items():
            if args[: len(prefix)] == prefix:
                return res
        return r2r_result(0, "")

    monkeypatch.setattr(r2r, "_git", fake_git)
    with pytest.raises(Exception) as exc:
        r2r._atomic_push_branch_and_tag(clone, "https://github.com/sddcinfo/meetingscribe.git", "v1.0.1")
    assert "FATAL" in str(exc.value)


def r2r_result(rc: int, stdout: str = "") -> object:
    from sddc.commands.release import GitResult

    return GitResult(rc, stdout, "")


def test_archive_ref_push_uses_no_verify(tmp_path, monkeypatch):
    """The archive-ref push to the private repo MUST bypass the carried
    pre-push hook with --no-verify, exactly like the authoritative public
    push. The orphan clone carries the source repo's
    ``core.hooksPath=.githooks`` pre-push hook, whose branch policy refuses
    any ref that is not ``dev`` - including ``release/<tag>``. Without
    --no-verify the real wipe-and-publish aborts at the archive push (a
    path the sandbox rehearsal never exercises, since it skips the archive
    push entirely). This test reaches that push and stops before any
    destructive call."""
    from sddc.commands.release_two_repo import _helpers

    run_dir = rundir.allocate("meetingscribe", "v1")

    class _Stop(Exception):
        pass

    git_calls: list[tuple[str, ...]] = []

    def fake_git(cwd, *args, check=True):
        git_calls.append(args)
        if args[0] == "push" and "archive-private" in args:
            raise _Stop()
        return r2r_result(0, "")

    def fake_clone(_repo, dest, _sha):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / ".gitignore").write_text("")

    monkeypatch.setattr(r2r, "_git", fake_git)
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_resolve_source_ref", lambda *a, **k: "abc123")
    monkeypatch.setattr(r2r, "_snapshot_public", lambda o, n: {"owner": o, "name": n})
    monkeypatch.setattr(r2r, "_non_replayable_offenders", lambda s: [])
    monkeypatch.setattr(r2r, "_verify_push_auth", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_clone_to_worktree", fake_clone)
    monkeypatch.setattr(_helpers, "_run_precommit_scan", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_preflight_scan", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_prose_gate", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_security_gate", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_bootstrap_smoke_gate", lambda *a, **k: None)

    with pytest.raises(_Stop):
        r2r._publish_to(
            repo=tmp_path / "repo",
            source_ref="v1",
            public_owner="sddcinfo",
            public_name="meetingscribe",
            tag="v1",
            message="x",
            notes_file=None,
            release_title="",
            run_dir=run_dir,
            skip_destroy=False,
            skip_sandbox_gate=True,
            source_repo_url="git@github.com:sddcinfo/meetingscribe-private.git",
            archive_ref_url="https://github.com/sddcinfo/meetingscribe-private.git",
        )

    pushes = [c for c in git_calls if c and c[0] == "push" and "archive-private" in c]
    assert pushes, "archive-ref push never happened"
    archive_push = pushes[0]
    assert "--no-verify" in archive_push, f"archive push missing --no-verify: {archive_push}"
    assert archive_push[-1] == "HEAD:refs/heads/release/v1"
    # And it must have stopped BEFORE any destructive gh DELETE.
    assert not any(c[0] == "api" and "DELETE" in c for c in git_calls)


def test_publish_enables_actions_before_the_main_push(tmp_path, monkeypatch):
    """A freshly recreated mirror defaults to Actions OFF; the orphan push must
    land with Actions ALREADY on, else that push is born a dead startup_failure
    (the "No jobs were run" notification mail). Pin the ordering: a PUT
    actions/permissions enabled=true is issued before the main orphan push."""
    from sddc.commands.release_two_repo import _helpers

    run_dir = rundir.allocate("meetingscribe", "v1")
    events: list[str] = []

    class _StopAtMainPush(Exception):
        pass

    def fake_gh(*args, check=True):
        if args[:1] == ("api",):
            events.append(" ".join(str(a) for a in args))
        return r2r.GhResult(0, "", "")

    def fake_clone(_repo, dest, _sha):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / ".gitignore").write_text("")

    def stop_push(*a, **k):
        events.append("MAIN_PUSH")
        raise _StopAtMainPush()

    monkeypatch.setattr(r2r, "_git", lambda *a, **k: r2r_result(0, ""))
    monkeypatch.setattr(r2r, "_gh", fake_gh)
    monkeypatch.setattr(r2r, "_gh_api_json", lambda *a, **k: None)  # public absent -> recreate
    monkeypatch.setattr(r2r, "_ensure_source_clean", lambda *a, **k: None)
    monkeypatch.setattr(r2r, "_resolve_source_ref", lambda *a, **k: "abc123")
    monkeypatch.setattr(r2r, "_snapshot_public", lambda o, n: {"owner": o, "name": n})
    monkeypatch.setattr(r2r, "_non_replayable_offenders", lambda s: [])
    monkeypatch.setattr(r2r, "_verify_push_auth", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_clone_to_worktree", fake_clone)
    monkeypatch.setattr(_helpers, "_run_precommit_scan", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_preflight_scan", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_prose_gate", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_security_gate", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_run_bootstrap_smoke_gate", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_recreate_public", lambda *a, **k: None)
    monkeypatch.setattr(_helpers, "_atomic_push_branch_and_tag", stop_push)

    with pytest.raises(_StopAtMainPush):
        r2r._publish_to(
            repo=tmp_path / "repo",
            source_ref="v1",
            public_owner="sddcinfo",
            public_name="meetingscribe",
            tag="v1",
            message="x",
            notes_file=None,
            release_title="",
            run_dir=run_dir,
            skip_destroy=False,
            skip_sandbox_gate=True,
            source_repo_url="git@github.com:sddcinfo/meetingscribe-private.git",
            archive_ref_url="https://github.com/sddcinfo/meetingscribe-private.git",
        )

    push_idx = events.index("MAIN_PUSH")
    enables = [i for i, e in enumerate(events) if "actions/permissions" in e and "enabled=true" in e]
    assert enables, f"no actions/permissions enable was issued: {events}"
    assert enables[0] < push_idx, f"Actions must be enabled before the main push: {events}"


def test_restore_reenables_vulnerability_alerts_on_public(monkeypatch):
    """A recreate resets Dependabot settings; the restore step must PUT
    vulnerability-alerts back on so `sddc security alerts` keeps seeing the
    mirror's findings. The reconcile is stubbed to keep the test hermetic."""
    from sddc.commands.repo_dependabot import _core as dependabot_core

    calls: list[tuple[str, ...]] = []

    def _gh(*args, check=True):
        calls.append(args)
        return r2r.GhResult(0, "", "")

    monkeypatch.setattr(r2r, "_gh", _gh)
    monkeypatch.setattr(r2r, "_gh_api_json", lambda *a, **k: None)  # no existing pages / vars
    monkeypatch.setattr(rundir, "gh_paginate", lambda *a, **k: [])  # no hooks / rulesets
    monkeypatch.setattr(dependabot_core, "reconcile_accepted_alerts", lambda *a, **k: [])

    snap = {"repo_meta": {}, "topics": None, "repo_vars": [], "hooks": [], "rulesets": []}
    r2r._restore_replayable_config("sddcinfo", "meetingscribe", snap)

    put_alerts = [
        c
        for c in calls
        if "PUT" in c and any("vulnerability-alerts" in str(a) for a in c) and "meetingscribe" in " ".join(c)
    ]
    assert put_alerts, f"restore must re-enable vulnerability alerts on the mirror: {calls}"
