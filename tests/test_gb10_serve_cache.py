"""Offline-cache staging: HF-model tar (symlink-preserving) + prepared mise/python.

Hermetic - fakes the HF hub + mise tree in tmp, no real ~44 GB models, no network.
"""

from __future__ import annotations

import tarfile

import pytest

yaml = pytest.importorskip("yaml")

from sddc.commands import gb10_serve_cache as cache


def test_cache_dir_name_and_tar_name():
    assert cache._cache_dir_name("nvidia/Qwen3.6-35B-A3B-NVFP4") == "models--nvidia--Qwen3.6-35B-A3B-NVFP4"
    assert cache._tar_name("pyannote/segmentation-3.0") == "pyannote--segmentation-3.0.tar"


def _fake_hf_model(hub, repo):
    """Build a minimal HF-cache model dir with the blob/snapshot symlink layout."""
    d = hub / cache._cache_dir_name(repo)
    (d / "blobs").mkdir(parents=True)
    (d / "snapshots" / "abc123").mkdir(parents=True)
    blob = d / "blobs" / "deadbeef"
    blob.write_text("weights")
    # snapshot file is a relative symlink to the blob (the HF cache layout)
    (d / "snapshots" / "abc123" / "model.bin").symlink_to("../../blobs/deadbeef")
    (d / "refs").mkdir()
    (d / "refs" / "main").write_text("abc123")
    return d


def test_stage_hf_models_preserves_symlinks_and_records_manifest(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    _fake_hf_model(hub, "Test/Model")
    monkeypatch.setattr(cache, "_HF_MODELS", ("Test/Model",))
    monkeypatch.setattr(cache, "_hf_hub_dir", lambda: hub)

    data = tmp_path / "provision"
    data.mkdir()
    cache._stage_hf_models(data)

    tar = data / "hf" / "Test--Model.tar"
    assert tar.is_file()
    # round-trip: the snapshot member must stay a SYMLINK (wget -r would deref it)
    with tarfile.open(tar) as tf:
        member = tf.getmember("models--Test--Model/snapshots/abc123/model.bin")
        assert member.issym(), "snapshot symlink not preserved in tar"
        assert member.linkname == "../../blobs/deadbeef"

    doc = yaml.safe_load((data / "manifest.yaml").read_text())
    assert doc["hf_models"]["Test/Model"]["tar"] == "Test--Model.tar"
    assert len(doc["hf_models"]["Test/Model"]["sha256"]) == 64


def test_stage_hf_models_errors_when_model_absent(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    monkeypatch.setattr(cache, "_HF_MODELS", ("Missing/Model",))
    monkeypatch.setattr(cache, "_hf_hub_dir", lambda: hub)
    from sddc.output import SddcError

    with pytest.raises(SddcError, match="not cached"):
        cache._stage_hf_models(tmp_path / "provision")


def test_stage_mise_python_records_exact_interpreter_contract(tmp_path, monkeypatch):
    # Fake the dev box's installed python tree + mise binary.
    tree = tmp_path / "mise-data" / "installs" / "python" / cache._MISE_PY_VERSION
    (tree / "bin").mkdir(parents=True)
    (tree / "bin" / "python3.14").write_text("#!/bin/sh\n")
    mise_bin = tmp_path / "mise"
    mise_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(cache, "_dev_mise_python_tree", lambda: tree)
    monkeypatch.setattr(
        cache.shutil if hasattr(cache, "shutil") else __import__("shutil"), "which", lambda _n: str(mise_bin)
    )

    data = tmp_path / "provision"
    data.mkdir()
    cache._stage_mise_python(data)

    assert (data / "mise" / f"python-{cache._MISE_PY_VERSION}.tar").is_file()
    assert (data / "mise" / "mise").is_file()
    m = yaml.safe_load((data / "manifest.yaml").read_text())["mise"]
    assert m["python_version"] == cache._MISE_PY_VERSION
    # EXACT target interpreter/path contract (onboard resolves this, no 3.12 fallback)
    assert m["install_path"] == f"/opt/mise/installs/python/{cache._MISE_PY_VERSION}"
    assert m["interpreter"].endswith("/bin/python3.14")
    assert len(m["tar_sha256"]) == 64
