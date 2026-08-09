"""Tests for the centralized provisioning manifest (A4b).

Hermetic: operates on a tmp data_path, no network.
"""

from __future__ import annotations

import pytest

import sddc.cli  # noqa: F401 - resolve circular import per repo convention
from sddc.commands.gb10_serve_manifest import (
    assert_manifest_complete,
    read_manifest,
    write_manifest_fields,
)
from sddc.output import SddcError


def test_deep_merge_preserves_disjoint_subkeys(tmp_path):
    write_manifest_fields(tmp_path, {"iso": {"ubuntu_codename": "noble"}})
    write_manifest_fields(tmp_path, {"iso": {"iso_sha256": "abc123"}})
    doc = read_manifest(tmp_path)
    # Both producers wrote different sub-keys of `iso`; neither clobbered the other.
    assert doc["iso"] == {"ubuntu_codename": "noble", "iso_sha256": "abc123"}


def test_schema_version_and_generated_at_set(tmp_path):
    write_manifest_fields(tmp_path, {"target_python": "3.14"})
    doc = read_manifest(tmp_path)
    assert doc["schema_version"] == 1
    assert "generated_at" in doc


def test_read_manifest_missing_returns_empty(tmp_path):
    assert read_manifest(tmp_path) == {}


def test_assert_complete_lists_every_missing_field(tmp_path):
    # Only one of the required fields is present.
    write_manifest_fields(tmp_path, {"target_python": "3.14"})
    with pytest.raises(SddcError) as exc:
        assert_manifest_complete(tmp_path)
    msg = str(exc.value)
    for needed in ("wheels.meetingscribe", "wheels.autosre", "sddc_cli_bundle.dir", "iso.iso_sha256", "lan.iface"):
        assert needed in msg


def test_full_producer_consumer_roundtrip(tmp_path):
    # Simulate every producer (A0 lan, A3 iso+python, A9 bundle, A9b wheels).
    write_manifest_fields(tmp_path, {"lan": {"iface": "eth1", "ip": "10.88.0.1", "range": "r"}})
    write_manifest_fields(tmp_path, {"target_python": "3.14", "iso": {"ubuntu_codename": "noble", "iso_sha256": "s"}})
    write_manifest_fields(tmp_path, {"sddc_cli_bundle": {"dir": "repos/sddc-cli-bundle", "manifest_sha256": "h"}})
    write_manifest_fields(tmp_path, {"wheels": {"meetingscribe": "meeting_scribe-1.whl", "autosre": "autosre-1.whl"}})
    # Offline caches (the manifest is the offline-readiness gate).
    write_manifest_fields(tmp_path, {"hf_models": {"nvidia/Qwen3.6-35B-A3B-NVFP4": {"tar": "t.tar", "sha256": "x"}}})
    write_manifest_fields(tmp_path, {"mise": {"python_version": "3.14.4", "interpreter": "/opt/mise/p/bin/python3.14"}})
    # Consumer side must find every required key.
    assert_manifest_complete(tmp_path)
    doc = read_manifest(tmp_path)
    assert doc["target_python"] == "3.14"
    assert doc["wheels"]["autosre"] == "autosre-1.whl"
