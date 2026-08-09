"""Tests for `sddc gb10 upgrade` (self-upgrade to latest public release)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from click.testing import CliRunner

import sddc.cli  # noqa: F401
from sddc.commands import gb10_upgrade


def _ok(*_a, **_k):
    return subprocess.CompletedProcess([], 0)


def _patch_upgrade(monkeypatch, calls, stamp_path):
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "_sync_to_release", lambda name, path: calls.append(f"sync:{name}") or "v1.2.3")
    monkeypatch.setattr(gb10_upgrade, "_refresh_venv", lambda name, repo: calls.append(f"venv:{name}"))
    monkeypatch.setattr(gb10_upgrade, "_restart_host_meeting_scribe", lambda: calls.append("restart"))
    monkeypatch.setattr(gb10_upgrade, "_sddc_run", lambda args, timeout=1800: calls.append("sddc:" + " ".join(args)))
    monkeypatch.setattr(gb10_upgrade, "_find_ms_cli", lambda: "/usr/bin/meeting-scribe")
    monkeypatch.setattr(gb10_upgrade.shutil, "which", lambda c: "/usr/bin/sddc")
    monkeypatch.setattr(gb10_upgrade.subprocess, "run", _ok)
    # Redirect the validated-release stamp into the tmp dir so the test never
    # writes to the real $HOME.
    monkeypatch.setattr(gb10_upgrade, "_stamp_path", lambda: stamp_path)


def test_upgrade_order_sync_venv_import_deploy_validate(monkeypatch, tmp_path):
    calls: list[str] = []
    stamp = tmp_path / "stamp.json"
    _patch_upgrade(monkeypatch, calls, stamp)

    result = CliRunner().invoke(gb10_upgrade.upgrade, [])
    assert result.exit_code == 0, result.output
    assert any(c == "sync:meetingscribe" for c in calls)
    assert any(c == "sync:autosre" for c in calls)
    # ordering: sync → venv → restart → import-images → deploy
    sync_i = max(i for i, c in enumerate(calls) if c.startswith("sync:"))
    venv_i = max(i for i, c in enumerate(calls) if c.startswith("venv:"))
    restart_i = calls.index("restart")
    imp_i = next(i for i, c in enumerate(calls) if "import-images" in c)
    dep_i = next(i for i, c in enumerate(calls) if "deploy" in c)
    assert sync_i < venv_i < restart_i < imp_i < dep_i
    # The full canonical path stamps the validated running release.
    import json

    assert stamp.exists()
    recorded = json.loads(stamp.read_text())
    assert recorded["meetingscribe"] == "v1.2.3"
    assert recorded["autosre"] == "v1.2.3"
    assert "validated_at" in recorded


def test_upgrade_no_pull_skips_sync_and_venv(monkeypatch, tmp_path):
    calls: list[str] = []
    stamp = tmp_path / "stamp.json"
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "_sync_to_release", lambda name, path: calls.append("sync") or "v0")
    monkeypatch.setattr(gb10_upgrade, "_refresh_venv", lambda name, repo: calls.append("venv"))
    monkeypatch.setattr(gb10_upgrade, "_restart_host_meeting_scribe", lambda: calls.append("restart"))
    monkeypatch.setattr(gb10_upgrade, "_sddc_run", lambda args, timeout=1800: None)
    monkeypatch.setattr(gb10_upgrade, "_find_ms_cli", lambda: "/usr/bin/meeting-scribe")
    monkeypatch.setattr(gb10_upgrade.shutil, "which", lambda c: "/usr/bin/x")
    monkeypatch.setattr(gb10_upgrade.subprocess, "run", _ok)
    monkeypatch.setattr(gb10_upgrade, "_stamp_path", lambda: stamp)
    result = CliRunner().invoke(gb10_upgrade.upgrade, ["--no-pull", "--no-validate"])
    assert result.exit_code == 0, result.output
    assert "sync" not in calls
    assert "venv" not in calls
    assert "restart" not in calls


def test_upgrade_no_pull_does_not_stamp(monkeypatch, tmp_path):
    """A --no-pull redeploy must NOT advance the validated-release stamp: it
    skips the host venv refresh + restart, so its tags are not proof of what the
    host is running."""
    stamp = tmp_path / "stamp.json"
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "_refresh_venv", lambda name, repo: None)
    monkeypatch.setattr(gb10_upgrade, "_restart_host_meeting_scribe", lambda: None)
    monkeypatch.setattr(gb10_upgrade, "_sddc_run", lambda args, timeout=1800: None)
    monkeypatch.setattr(gb10_upgrade, "_find_ms_cli", lambda: "/usr/bin/meeting-scribe")
    monkeypatch.setattr(gb10_upgrade.shutil, "which", lambda c: "/usr/bin/x")
    monkeypatch.setattr(gb10_upgrade.subprocess, "run", _ok)
    monkeypatch.setattr(gb10_upgrade, "_stamp_path", lambda: stamp)
    # --no-pull alone still validates, but must not stamp.
    result = CliRunner().invoke(gb10_upgrade.upgrade, ["--no-pull"])
    assert result.exit_code == 0, result.output
    assert not stamp.exists()


def test_upgrade_no_repos_errors(monkeypatch):
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): None)
    monkeypatch.setattr(gb10_upgrade, "_sddc_run", lambda args, timeout=1800: None)
    result = CliRunner().invoke(gb10_upgrade.upgrade, [])
    assert result.exit_code != 0
    assert "no repo checkouts" in result.output.lower()


def _clean_clone(monkeypatch):
    """Make every stack look like a clean public-tracking clone on a release tag."""
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "origin_url", lambda p: gb10_upgrade.public_repo_url(p.name))
    monkeypatch.setattr(gb10_upgrade, "private_refs", lambda p: [])
    monkeypatch.setattr(gb10_upgrade, "is_dirty", lambda p: False)
    monkeypatch.setattr(gb10_upgrade, "on_release_tag", lambda p: True)


def _run_status(monkeypatch):
    import json

    result = CliRunner().invoke(gb10_upgrade.update_status, ["--json"])
    return result, json.loads(result.output)


def test_update_status_up_to_date(monkeypatch):
    _clean_clone(monkeypatch)
    monkeypatch.setattr(gb10_upgrade, "current_tag", lambda p: "v1.2.3")
    monkeypatch.setattr(gb10_upgrade, "latest_remote_tag", lambda url, **k: "v1.2.3")
    monkeypatch.setattr(gb10_upgrade, "_read_upgrade_stamp", lambda: {"meetingscribe": "v1.2.3", "autosre": "v1.2.3"})
    result, data = _run_status(monkeypatch)
    assert result.exit_code == 0
    assert data["state"] == "ok"
    assert data["by_stack"]["meetingscribe"]["state"] == "up_to_date"
    assert data["sddc_cli"]


def test_update_status_behind(monkeypatch):
    _clean_clone(monkeypatch)
    monkeypatch.setattr(gb10_upgrade, "current_tag", lambda p: "v1.2.0")
    monkeypatch.setattr(gb10_upgrade, "latest_remote_tag", lambda url, **k: "v1.3.0")
    monkeypatch.setattr(gb10_upgrade, "_read_upgrade_stamp", lambda: {"meetingscribe": "v1.2.0", "autosre": "v1.2.0"})
    result, data = _run_status(monkeypatch)
    assert result.exit_code != 0  # nonzero when not all up to date (cron-friendly)
    assert data["state"] == "warn"
    assert data["by_stack"]["autosre"]["state"] == "behind"
    assert data["by_stack"]["autosre"]["latest"] == "v1.3.0"


def test_update_status_no_stamp_is_unverified(monkeypatch):
    _clean_clone(monkeypatch)
    monkeypatch.setattr(gb10_upgrade, "current_tag", lambda p: "v1.2.3")
    monkeypatch.setattr(gb10_upgrade, "latest_remote_tag", lambda url, **k: "v1.2.3")
    monkeypatch.setattr(gb10_upgrade, "_read_upgrade_stamp", lambda: {})
    _result, data = _run_status(monkeypatch)
    assert data["by_stack"]["meetingscribe"]["state"] == "unverified"
    assert data["state"] == "warn"


def test_update_status_drift_when_checkout_differs_from_stamp(monkeypatch):
    _clean_clone(monkeypatch)
    monkeypatch.setattr(gb10_upgrade, "current_tag", lambda p: "v1.3.0")  # moved past the validated tag
    monkeypatch.setattr(gb10_upgrade, "latest_remote_tag", lambda url, **k: "v1.3.0")
    monkeypatch.setattr(gb10_upgrade, "_read_upgrade_stamp", lambda: {"meetingscribe": "v1.2.0", "autosre": "v1.2.0"})
    _result, data = _run_status(monkeypatch)
    assert data["by_stack"]["meetingscribe"]["state"] == "drift"


def test_update_status_bad_state_never_queries_remote(monkeypatch):
    """Wrong origin / private refs / dirty tree must report error WITHOUT touching
    the network (review P1b: never ls-remote a misconfigured clone)."""
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "current_tag", lambda p: "v1.2.3")
    monkeypatch.setattr(gb10_upgrade, "_read_upgrade_stamp", lambda: {})
    # wrong origin for meetingscribe; private refs for autosre
    monkeypatch.setattr(
        gb10_upgrade,
        "origin_url",
        lambda p: "/tmp/seed.bundle" if p.name == "meetingscribe" else gb10_upgrade.public_repo_url(p.name),
    )
    monkeypatch.setattr(gb10_upgrade, "private_refs", lambda p: ["refs/heads/dev"] if p.name == "autosre" else [])
    monkeypatch.setattr(gb10_upgrade, "is_dirty", lambda p: False)
    monkeypatch.setattr(gb10_upgrade, "on_release_tag", lambda p: True)
    queried: list[str] = []
    monkeypatch.setattr(gb10_upgrade, "latest_remote_tag", lambda url, **k: queried.append(url) or "v9.9.9")
    _result, data = _run_status(monkeypatch)
    assert queried == []  # never reached the network
    assert data["by_stack"]["meetingscribe"]["state"] == "error"
    assert data["by_stack"]["autosre"]["state"] == "error"
    assert data["state"] == "error"


def test_check_passes_when_wired(monkeypatch):
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "origin_url", lambda p: gb10_upgrade.public_repo_url(p.name))
    monkeypatch.setattr(gb10_upgrade, "private_refs", lambda p: [])
    monkeypatch.setattr(gb10_upgrade, "is_dirty", lambda p: False)
    monkeypatch.setattr(gb10_upgrade, "remote_has_tags", lambda p: (True, 3, ""))
    result = CliRunner().invoke(gb10_upgrade.upgrade, ["--check"])
    assert result.exit_code == 0, result.output
    assert "update path ready" in result.output.lower()


def test_check_flags_private_refs_and_bad_origin(monkeypatch):
    monkeypatch.setattr(gb10_upgrade, "_repo_path", lambda name, aliases=(): Path("/x") / name)
    monkeypatch.setattr(gb10_upgrade, "origin_url", lambda p: "/tmp/meetingscribe.bundle")
    monkeypatch.setattr(gb10_upgrade, "private_refs", lambda p: ["refs/heads/dev"])
    monkeypatch.setattr(gb10_upgrade, "is_dirty", lambda p: False)
    monkeypatch.setattr(gb10_upgrade, "remote_has_tags", lambda p: (True, 1, ""))
    result = CliRunner().invoke(gb10_upgrade.upgrade, ["--check"])
    assert result.exit_code != 0
    out = result.output.lower()
    assert "expected public" in out
    assert "non-public refs" in out
