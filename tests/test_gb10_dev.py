"""Tests for `sddc gb10 dev` (sync local dev tree onto this box's live services).

The shell-out + path seams are monkeypatched (no real sudo / rsync / systemctl),
so these assert the orchestration: the idempotent .pth prefix swap, the
abort-before-mutation preflight, deploy ordering + scoping, and restore.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from sddc.commands import gb10_dev

# --- pure .pth swap --------------------------------------------------------


def test_swap_to_dev_and_back():
    assert gb10_dev._swap("/data/repos/sddc-cli/src", to_dev=True) == "/data/repos-dev/sddc-cli/src"
    assert gb10_dev._swap("/data/repos-dev/sddc-cli/src", to_dev=False) == "/data/repos/sddc-cli/src"
    # autosre points at the repo root (no /src); meetingscribe at /src - both swap.
    assert gb10_dev._swap("/data/repos/autosre", to_dev=True) == "/data/repos-dev/autosre"
    assert gb10_dev._swap("/data/repos/meetingscribe/src", to_dev=True) == "/data/repos-dev/meetingscribe/src"


def test_swap_is_idempotent_both_directions():
    dev = "/data/repos-dev/sddc-cli/src"
    live = "/data/repos/sddc-cli/src"
    assert gb10_dev._swap(dev, to_dev=True) == dev  # already dev, no double-rewrite
    assert gb10_dev._swap(live, to_dev=False) == live  # already live, no-op


def test_rsync_excludes_dot_env():
    """.env is a per-box artifact; production has no .env and reads correct
    defaults, so the overlay must never carry the dev clone's stale .env."""
    assert ".env" in gb10_dev._RSYNC_EXCLUDES


# --- fixtures: stub the shell-out + read seams -----------------------------


@pytest.fixture
def calls(monkeypatch):
    recorded: list[list[str]] = []

    def fake_sh(argv, *, capture=False, check=True, input_text=None, env=None):
        recorded.append(argv)
        out = "200" if argv[:1] == ["curl"] else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(gb10_dev, "_sh", fake_sh)
    monkeypatch.setattr(gb10_dev, "_resolve_pths", lambda c: [Path(f"/fake/{c.pkg_token}.pth")])
    monkeypatch.setattr(gb10_dev, "_read_pth", lambda p: "/data/repos/x/src")
    monkeypatch.setattr(gb10_dev, "_dev_commit", lambda s: "vDEV")
    monkeypatch.setattr(gb10_dev, "_source_ok", lambda s: True)
    return recorded


def _first(calls, *needles):
    for i, argv in enumerate(calls):
        joined = " ".join(argv)
        if all(n in joined for n in needles):
            return i
    return -1


# --- deploy ----------------------------------------------------------------


def test_deploy_order_rsync_repoint_k3s_restart(calls):
    result = CliRunner().invoke(gb10_dev.deploy, [])
    assert result.exit_code == 0, result.output
    rsync_i = _first(calls, "rsync")
    repoint_i = _first(calls, "tee", "/fake/")  # _repoint writes the .pth via tee
    k3s_i = _first(calls, "k3s", "deploy")
    restart_i = _first(calls, "systemctl", "restart")
    assert -1 < rsync_i < repoint_i < k3s_i < restart_i


def test_deploy_host_only_skips_k3s(calls):
    result = CliRunner().invoke(gb10_dev.deploy, ["--host-only"])
    assert result.exit_code == 0, result.output
    assert _first(calls, "k3s", "deploy") == -1
    assert _first(calls, "rsync") > -1
    assert _first(calls, "systemctl", "restart") > -1


def test_deploy_symlinks_real_venv_into_overlay(calls):
    """The overlay reuses the live /data/repos/<slug>/.venv via a symlink, so a
    repo-root-relative venv check (meeting-scribe `start` checks PROJECT_ROOT/.venv)
    finds the real interpreter instead of crashlooping with "No .venv found"."""
    result = CliRunner().invoke(gb10_dev.deploy, ["--only", "meetingscribe", "--host-only"])
    assert result.exit_code == 0, result.output
    rsync_i = _first(calls, "rsync")
    ln_i = _first(calls, "ln", "-sfn", "/data/repos/meetingscribe/.venv", "/data/repos-dev/meetingscribe/.venv")
    assert -1 < rsync_i < ln_i  # symlinked after the rsync that excludes .venv


def test_deploy_does_not_touch_certs(calls):
    """certs/ is excluded from the rsync and NOT symlinked: the overlay keeps
    its own per-box TLS leaf, so a deploy never rewrites it (which forced a
    regenerate + new fingerprint on every deploy that broke trusting devices)."""
    result = CliRunner().invoke(gb10_dev.deploy, ["--only", "meetingscribe", "--host-only"])
    assert result.exit_code == 0, result.output
    # no `ln -s ... certs` anywhere (unlike .venv, which IS symlinked)
    assert _first(calls, "ln", "/data/repos-dev/meetingscribe/certs") == -1
    assert _first(calls, "ln", "/data/repos/meetingscribe/certs") == -1


def test_rsync_excludes_preserve_nested_served_assets(calls):
    """dist/build are anchored (/dist, /build): the rsync skips top-level build
    output but KEEPS nested static/dist + static/css/dist (the compiled Tailwind
    CSS). An unanchored `dist` stripped the CSS and served an UNSTYLED page.
    certs is excluded (reused via the symlink above)."""
    result = CliRunner().invoke(gb10_dev.deploy, ["--only", "meetingscribe", "--host-only"])
    assert result.exit_code == 0, result.output
    rsync_args = calls[_first(calls, "rsync")]
    assert "--exclude=/dist" in rsync_args
    assert "--exclude=/build" in rsync_args
    assert "--exclude=certs" in rsync_args
    # the unanchored forms must be gone: they nuked static/css/dist
    assert "--exclude=dist" not in rsync_args
    assert "--exclude=build" not in rsync_args


def test_rsync_overlay_removes_stale_dot_env(monkeypatch):
    """rsync -a --delete (not --delete-excluded) PRESERVES an already-present
    excluded file on the destination, so excluding .env alone does not clear a
    stale one left by a prior deploy; _rsync_overlay must rm it explicitly."""
    recorded: list[list[str]] = []

    def fake_sh(argv, *, capture=False, check=True, input_text=None, env=None):
        recorded.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(gb10_dev, "_sh", fake_sh)
    comp = gb10_dev._BY_KEY["meetingscribe"]
    gb10_dev._rsync_overlay(comp, Path("/fake/src/meetingscribe"))

    rm_env_calls = [a for a in recorded if "rm" in a and "-f" in a and a[-1].endswith("/.env")]
    assert rm_env_calls, f"no rm -f .../.env call among: {recorded}"


def test_deploy_marker_records_host_only(calls, monkeypatch):
    written: dict = {}
    monkeypatch.setattr(gb10_dev, "_write_marker", written.update)

    result = CliRunner().invoke(gb10_dev.deploy, ["--host-only"])
    assert result.exit_code == 0, result.output
    assert written["host_only"] is True

    written.clear()
    result = CliRunner().invoke(gb10_dev.deploy, [])
    assert result.exit_code == 0, result.output
    assert written["host_only"] is False


def test_deploy_only_sddc_cli_scopes(calls):
    result = CliRunner().invoke(gb10_dev.deploy, ["--only", "sddc-cli", "--host-only"])
    assert result.exit_code == 0, result.output
    # exactly one rsync (sddc-cli), and the admin unit is the one restarted.
    assert sum(1 for a in calls if "rsync" in " ".join(a)) == 1
    assert _first(calls, "restart", "sddc-gb10-admin.service") > -1
    assert _first(calls, "restart", "meeting-scribe.service") == -1


def test_deploy_aborts_before_mutation_when_not_editable(calls, monkeypatch):
    # meetingscribe has no editable .pth -> abort with NO rsync/repoint/restart.
    monkeypatch.setattr(
        gb10_dev, "_resolve_pths", lambda c: [] if c.key == "meetingscribe" else [Path(f"/fake/{c.pkg_token}.pth")]
    )
    result = CliRunner().invoke(gb10_dev.deploy, [])
    assert result.exit_code != 0
    assert "editable" in result.output.lower()
    assert _first(calls, "rsync") == -1
    assert _first(calls, "systemctl", "restart") == -1


def test_deploy_aborts_when_dev_source_missing(calls, monkeypatch):
    monkeypatch.setattr(gb10_dev, "_source_ok", lambda s: False)
    result = CliRunner().invoke(gb10_dev.deploy, ["--only", "sddc-cli"])
    assert result.exit_code != 0
    assert "dev source" in result.output.lower()
    assert _first(calls, "rsync") == -1


# --- restore ---------------------------------------------------------------


def test_restore_swaps_back_and_restarts(calls, monkeypatch):
    monkeypatch.setattr(gb10_dev, "_read_pth", lambda p: "/data/repos-dev/x/src")  # currently on overlay
    result = CliRunner().invoke(gb10_dev.restore, [])
    assert result.exit_code == 0, result.output
    assert _first(calls, "tee", "/fake/") > -1  # repointed back via tee
    assert _first(calls, "systemctl", "restart") > -1


def test_restore_idempotent_when_already_public_main(calls):
    # _read_pth (fixture) returns a /data/repos path -> nothing to restore.
    result = CliRunner().invoke(gb10_dev.restore, [])
    assert result.exit_code == 0, result.output
    assert "already on public main" in result.output.lower()
    assert _first(calls, "systemctl", "restart") == -1


# --- status ----------------------------------------------------------------


def test_status_reports_public_main(calls, monkeypatch):
    monkeypatch.setattr(gb10_dev, "_read_marker", lambda: {})
    result = CliRunner().invoke(gb10_dev.status, [])
    assert result.exit_code == 0, result.output
    assert "public main" in result.output.lower()


def test_status_flags_active_overlay(calls, monkeypatch):
    monkeypatch.setattr(gb10_dev, "_read_pth", lambda p: "/data/repos-dev/x/src")
    monkeypatch.setattr(gb10_dev, "_read_marker", lambda: {"source_commits": {"sddc-cli": "vDEV"}})
    result = CliRunner().invoke(gb10_dev.status, [])
    assert result.exit_code == 0, result.output
    assert "dev overlay is active" in result.output.lower()
    assert "restore" in result.output.lower()
