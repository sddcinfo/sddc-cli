"""Tests for the ``sddc photo`` thin front over the photo-forge engine.

Three surfaces are covered without a cluster, an installed engine, or a real
subprocess:

  * resolution: the group registers its verbs; the engine dir honors
    ``PHOTO_FORGE_DIR`` over the state-dir walk; the project honors ``--project``
    over ``PHOTO_PROJECT_DIR`` and refuses clearly when neither is set.
  * ``photo run`` composition: with the imagegen bridge and the engine subprocess
    faked, the ordering is up -> build -> upscale -> down -> export; the restore
    still runs when build fails; ``--keep-up`` skips it; an imagegen-up entry is
    left untouched; and IMAGEGEN_BASE_URL + PHOTO_FLAVOR_ID reach the engine env.
  * ``photo bakeoff`` brings the photo flavor up and (with ``--down``) restores;
    the preflight refuses an unrefined slug with the exact refine command.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from sddc import creds
from sddc.cli import cli
from sddc.commands.photo import _core as core

# ---------------------------------------------------------------------------
# group registration + resolution
# ---------------------------------------------------------------------------


def test_group_lists_verbs():
    result = CliRunner().invoke(cli, ["photo", "--help"])
    assert result.exit_code == 0, result.output
    for verb in ("refine", "ground", "status", "review", "export", "bakeoff", "run"):
        assert verb in result.output


def test_engine_dir_env_beats_state_walk(monkeypatch):
    monkeypatch.setenv("PHOTO_FORGE_DIR", "/opt/pf")
    monkeypatch.setattr(creds, "state_root", lambda start=None: Path("/state"))
    assert core.engine_dir() == Path("/opt/pf")

    monkeypatch.delenv("PHOTO_FORGE_DIR", raising=False)
    assert core.engine_dir() == Path("/state/repos/photo-forge")


def test_resolve_project_option_beats_env(monkeypatch):
    monkeypatch.setenv("PHOTO_PROJECT_DIR", "/from/env")
    assert core.resolve_project("/explicit") == Path("/explicit")
    assert core.resolve_project(None) == Path("/from/env")


def test_resolve_project_missing_is_clear_error(monkeypatch):
    monkeypatch.delenv("PHOTO_PROJECT_DIR", raising=False)
    with pytest.raises(click.ClickException) as exc:
        core.resolve_project(None)
    assert "PHOTO_PROJECT_DIR" in str(exc.value)


# ---------------------------------------------------------------------------
# run composition + bakeoff: fake the imagegen bridge and the engine subprocess
# ---------------------------------------------------------------------------


def _install(monkeypatch, tmp_path, *, entry_mode="shared", raise_on=()):
    """Fake the _core imagegen + subprocess seams. Returns the ordered call log.

    Each entry is ``(label, payload)``: engine runs use the entry name as the
    label with ``{"args", "env"}``; the imagegen bridge uses ``up``/``down``."""
    calls: list = []
    refined = tmp_path / "prompts" / "refined"
    refined.mkdir(parents=True, exist_ok=True)
    (refined / "coffee-mug.yaml").write_text("refined: a mug\n")

    def fake_run_engine(entry, project, extra_args, extra_env=None):
        calls.append((entry, {"args": list(extra_args), "env": extra_env}))
        if entry in raise_on:
            raise RuntimeError(f"{entry} boom")
        return 0

    monkeypatch.setattr(core, "run_engine", fake_run_engine)
    # Authenticity is always on: `run` preflights an approved spec per slug via the
    # engine. Default it to pass; individual tests override to exercise the refusal.
    monkeypatch.setattr(core, "spec_preflight", lambda project, slugs: None)
    monkeypatch.setattr(
        core, "imagegen_up", lambda flavor="photo", expect_image_id=None: calls.append(("up", {"flavor": flavor}))
    )
    monkeypatch.setattr(core, "imagegen_down", lambda: calls.append(("down", {})))
    monkeypatch.setattr(core, "imagegen_truth", lambda: SimpleNamespace(mode=entry_mode))
    monkeypatch.setattr(core, "photo_base_url", lambda: "http://10.96.0.30:7801")
    monkeypatch.setattr(core, "photo_flavor_tag", lambda expect_image_id=None: "src-abc123")
    return calls


def _labels(calls):
    return [c[0] for c in calls]


def test_run_ordering_up_build_upscale_down_export(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])

    assert result.exit_code == 0, result.output
    assert _labels(calls) == ["up", "build", "upscale", "down", "export"]


def test_run_env_carries_base_url_and_flavor(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])

    assert result.exit_code == 0, result.output
    for label in ("build", "upscale"):
        env = next(c[1]["env"] for c in calls if c[0] == label)
        assert env["IMAGEGEN_BASE_URL"] == "http://10.96.0.30:7801"
        assert env["PHOTO_FLAVOR_ID"] == "src-abc123"


def test_run_passes_stage_to_build(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "--stage", "generate", "coffee-mug"])

    assert result.exit_code == 0, result.output
    build = next(c for c in calls if c[0] == "build")
    assert build[1]["args"] == ["coffee-mug", "--stage", "generate"]


def test_run_restores_even_when_build_raises(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path, raise_on=("build",))

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])

    assert result.exit_code != 0
    assert ("down", {}) in calls
    assert "upscale" not in _labels(calls)
    assert "export" not in _labels(calls)


def test_run_keep_up_skips_restore(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "--keep-up", "coffee-mug"])

    assert result.exit_code == 0, result.output
    assert "down" not in _labels(calls)
    assert _labels(calls) == ["up", "build", "upscale", "export"]


def test_run_entry_imagegen_up_left_untouched(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path, entry_mode="imagegen")

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])

    assert result.exit_code == 0, result.output
    assert "down" not in _labels(calls)


def test_run_preflight_refuses_unrefined_slug(monkeypatch, tmp_path):
    _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "no-such-slug"])

    assert result.exit_code != 0
    assert "no-such-slug" in result.output
    assert f"sddc photo refine --project {tmp_path} no-such-slug" in result.output


def test_run_preflight_refuses_missing_authenticity_spec(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)
    # the refined prompt exists, but the engine reports no approved spec
    monkeypatch.setattr(
        core,
        "spec_preflight",
        lambda project, slugs: "coffee-mug: no approved authenticity spec; run photo-forge-authspec author",
    )

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])

    assert result.exit_code != 0
    assert "no approved authenticity spec" in result.output
    assert "build" not in _labels(calls)  # refused before the GPU came up
    assert "up" not in _labels(calls)


def test_bakeoff_brings_photo_flavor_up_and_down_restores(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(
        cli,
        ["photo", "bakeoff", "--project", str(tmp_path), "--models", "a,b", "--slugs", "s1,s2", "--down"],
    )

    assert result.exit_code == 0, result.output
    assert _labels(calls) == ["up", "bakeoff", "down"]
    up = next(c for c in calls if c[0] == "up")
    assert up[1]["flavor"] == "photo"
    bake = next(c for c in calls if c[0] == "bakeoff")
    assert bake[1]["args"] == ["--models", "a,b", "--slugs", "s1,s2"]
    assert bake[1]["env"]["IMAGEGEN_BASE_URL"] == "http://10.96.0.30:7801"
    assert bake[1]["env"]["PHOTO_FLAVOR_ID"] == "src-abc123"


def test_bakeoff_default_leaves_mode_up(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "bakeoff", "--project", str(tmp_path), "--models", "a", "--slugs", "s1"])

    assert result.exit_code == 0, result.output
    assert "down" not in _labels(calls)


# ---------------------------------------------------------------------------
# run mints ONE shared codex budget ledger for build + upscale
# ---------------------------------------------------------------------------


def test_run_shares_one_run_ledger_across_build_and_upscale(monkeypatch, tmp_path):
    calls = _install(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])

    assert result.exit_code == 0, result.output
    ledgers = {c[1]["env"].get("PHOTO_RUN_LEDGER") for c in calls if c[0] in ("build", "upscale")}
    assert len(ledgers) == 1  # build and upscale draw from ONE ledger
    assert next(iter(ledgers))  # and it is set


def test_two_runs_mint_different_ledgers(monkeypatch, tmp_path):
    seen = []
    for _ in range(2):
        calls = _install(monkeypatch, tmp_path)
        CliRunner().invoke(cli, ["photo", "run", "--project", str(tmp_path), "coffee-mug"])
        seen.append(next(c[1]["env"]["PHOTO_RUN_LEDGER"] for c in calls if c[0] == "build"))
    assert seen[0] != seen[1]  # per-run reset: a new run gets a fresh budget ledger


# ---------------------------------------------------------------------------
# authspec verbs pass through to the engine authspec entry point
# ---------------------------------------------------------------------------


def _capture_passthrough(monkeypatch):
    captured = {}

    def fake_passthrough(entry, project, extra_args):
        captured["entry"] = entry
        captured["args"] = list(extra_args)

    monkeypatch.setattr(core, "passthrough", fake_passthrough)
    return captured


def test_authspec_group_listed():
    result = CliRunner().invoke(cli, ["photo", "authspec", "--help"])
    assert result.exit_code == 0, result.output
    assert "author" in result.output and "approve" in result.output


def test_authspec_author_passthrough(monkeypatch, tmp_path):
    captured = _capture_passthrough(monkeypatch)
    result = CliRunner().invoke(cli, ["photo", "authspec", "author", "--project", str(tmp_path), "--force", "anzac"])
    assert result.exit_code == 0, result.output
    assert captured["entry"] == "authspec"
    assert captured["args"] == ["author", "anzac", "--force"]


def test_authspec_approve_passthrough(monkeypatch, tmp_path):
    captured = _capture_passthrough(monkeypatch)
    result = CliRunner().invoke(cli, ["photo", "authspec", "approve", "--project", str(tmp_path), "anzac"])
    assert result.exit_code == 0, result.output
    assert captured["entry"] == "authspec"
    assert captured["args"] == ["approve", "anzac"]
