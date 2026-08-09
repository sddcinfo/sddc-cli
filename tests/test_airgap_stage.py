"""Tests for the RESCUE_DATA airgap staging helpers in sddc.commands.incusos.

Hermetic: no network, no Incus API. Operates on a fake mirror dir.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

# Resolve circular import via cli, matching repo convention.
import sddc.cli  # noqa: F401
from sddc.commands.incusos import (
    AIRGAP_REQUIRED_APPS,
    _link_or_copy,
    _stage_airgap_layout,
    verify_airgap_stage,
)


def _make_fake_mirror(tmp_path: Path, version: str = "202604100425") -> tuple[Path, dict[str, str]]:
    """Create a fake mirror directory mimicking what mirror_apps populates.

    Returns the per-version dir and a {filename: sha256} dict for assertions.
    """
    mirror = tmp_path / "incusos-mirror"
    version_dir = mirror / "os" / version / "x86_64"
    version_dir.mkdir(parents=True)
    sha_table: dict[str, str] = {}

    # Plant operations-center.raw.gz with a known payload.
    for app in AIRGAP_REQUIRED_APPS:
        payload = f"fake-{app}-content-for-tests".encode()
        (version_dir / app).write_bytes(payload)
        sha_table[app] = hashlib.sha256(payload).hexdigest()

    # Also plant fake incus.raw.gz so the assertion against the real
    # mirror layout doesn't surprise us if other apps are referenced.
    (version_dir / "incus.raw.gz").write_bytes(b"fake-incus")
    sha_table["incus.raw.gz"] = hashlib.sha256(b"fake-incus").hexdigest()

    # Plant update.json (one level up - IncusOS convention) and its sjson
    # twin. update.json carries the canonical sha table; update.sjson
    # is the signed wrapper.
    update_json = {
        "format": "1.0",
        "products": {
            "operations-center": {
                "versions": {
                    version: {
                        "items": {
                            f"item-{app}": {
                                "path": f"os/{version}/x86_64/{app}",
                                "ftype": "application",
                                "sha256": sha_table[app],
                                "size": len((version_dir / app).read_bytes()),
                            }
                            for app in AIRGAP_REQUIRED_APPS
                        }
                    }
                }
            }
        },
    }
    (mirror / "os" / version / "update.json").write_text(json.dumps(update_json))
    # Signed sjson - use the "signed" wrapper recognised by verify-airgap-stage.
    (mirror / "os" / version / "update.sjson").write_text(json.dumps({"signed": update_json, "signatures": []}))

    return version_dir, sha_table


# ---------------------------------------------------------------------------
# _link_or_copy
# ---------------------------------------------------------------------------


def test_link_or_copy_preserves_content(tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"abc")
    dst = tmp_path / "dst.bin"
    _link_or_copy(str(src), str(dst))
    assert dst.read_bytes() == b"abc"
    # Re-running is idempotent (no exception).
    _link_or_copy(str(src), str(dst))
    assert dst.read_bytes() == b"abc"


def test_link_or_copy_replaces_stale_dst(tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"new")
    dst = tmp_path / "dst.bin"
    dst.write_bytes(b"old")
    _link_or_copy(str(src), str(dst))
    assert dst.read_bytes() == b"new"


# ---------------------------------------------------------------------------
# _stage_airgap_layout
# ---------------------------------------------------------------------------


def test_stage_airgap_layout_writes_expected_tree(tmp_path: Path) -> None:
    version = "202604100425"
    version_dir, _ = _make_fake_mirror(tmp_path, version=version)
    stage = tmp_path / "stage"

    runner = CliRunner()
    with runner.isolation():
        _stage_airgap_layout(str(version_dir), str(stage), version)

    # Expected RESCUE_DATA-shaped layout.
    assert (stage / "update" / "update.sjson").exists()
    for app in AIRGAP_REQUIRED_APPS:
        assert (stage / "update" / "x86_64" / app).exists()


def test_stage_airgap_layout_fails_on_missing_app(tmp_path: Path) -> None:
    version = "202604100425"
    version_dir, _ = _make_fake_mirror(tmp_path, version=version)
    # Simulate an incomplete mirror: delete one required app.
    (version_dir / AIRGAP_REQUIRED_APPS[0]).unlink()
    stage = tmp_path / "stage"

    runner = CliRunner()
    with runner.isolation():
        with pytest.raises(Exception) as exc:
            _stage_airgap_layout(str(version_dir), str(stage), version)
    assert "Airgap stage incomplete" in str(exc.value)


def test_stage_airgap_layout_fails_when_sjson_missing(tmp_path: Path) -> None:
    version = "202604100425"
    version_dir, _ = _make_fake_mirror(tmp_path, version=version)
    # Simulate a missing update.sjson at the level above version_dir.
    (version_dir.parent / "update.sjson").unlink()
    stage = tmp_path / "stage"

    runner = CliRunner()
    with runner.isolation():
        with pytest.raises(Exception) as exc:
            _stage_airgap_layout(str(version_dir), str(stage), version)
    assert "update.sjson missing" in str(exc.value)


# ---------------------------------------------------------------------------
# verify-airgap-stage CLI
# ---------------------------------------------------------------------------


def test_verify_airgap_stage_happy_path(tmp_path: Path) -> None:
    version = "202604100425"
    version_dir, _ = _make_fake_mirror(tmp_path, version=version)
    stage = tmp_path / "stage"
    _stage_airgap_layout(str(version_dir), str(stage), version)

    runner = CliRunner()
    update_json_path = version_dir.parent / "update.json"
    result = runner.invoke(
        verify_airgap_stage,
        ["--stage", str(stage), "--update-json", str(update_json_path)],
    )
    assert result.exit_code == 0, result.output
    assert "OK:" in result.output
    assert f"{len(AIRGAP_REQUIRED_APPS)} sha256 verified" in result.output


def test_verify_airgap_stage_detects_corrupt_app(tmp_path: Path) -> None:
    version = "202604100425"
    version_dir, _ = _make_fake_mirror(tmp_path, version=version)
    stage = tmp_path / "stage"
    _stage_airgap_layout(str(version_dir), str(stage), version)

    # Corrupt one app post-staging by overwriting in the stage.
    target = stage / "update" / "x86_64" / AIRGAP_REQUIRED_APPS[0]
    # If the staging used a hard link, modifying via stage will mutate
    # the mirror too - break the link first by replacing.
    target.unlink()
    target.write_bytes(b"tampered")

    runner = CliRunner()
    update_json_path = version_dir.parent / "update.json"
    result = runner.invoke(
        verify_airgap_stage,
        ["--stage", str(stage), "--update-json", str(update_json_path)],
    )
    assert result.exit_code != 0
    assert "sha256 mismatch" in result.output or "sha256 mismatch" in str(result.exception or "")


def test_verify_airgap_stage_detects_missing_files(tmp_path: Path) -> None:
    version = "202604100425"
    stage = tmp_path / "stage"
    stage.mkdir()
    # Empty stage - should fail with "missing dir" / "missing file".
    runner = CliRunner()
    result = runner.invoke(verify_airgap_stage, ["--stage", str(stage)])
    assert result.exit_code != 0
    out_and_exc = result.output + str(result.exception or "")
    assert "missing dir" in out_and_exc or "missing file" in out_and_exc


def test_verify_airgap_stage_detects_malformed_sjson(tmp_path: Path) -> None:
    version = "202604100425"
    stage = tmp_path / "stage"
    update_dir = stage / "update"
    apps_dir = update_dir / "x86_64"
    apps_dir.mkdir(parents=True)
    # Plant required apps so the tree-shape check passes.
    for app in AIRGAP_REQUIRED_APPS:
        (apps_dir / app).write_bytes(b"placeholder")
    # Plant a non-JSON sjson.
    (update_dir / "update.sjson").write_text("not-json{{{")

    runner = CliRunner()
    result = runner.invoke(verify_airgap_stage, ["--stage", str(stage)])
    assert result.exit_code != 0
    assert "not valid JSON" in result.output or "not valid JSON" in str(result.exception or "")


# ---------------------------------------------------------------------------
# AIRGAP_REQUIRED_APPS sanity
# ---------------------------------------------------------------------------


def test_airgap_required_apps_includes_operations_center() -> None:
    """If we ever drop operations-center, the airgap install bricks.
    Pin the requirement here."""
    assert "operations-center.raw.gz" in AIRGAP_REQUIRED_APPS
