"""Tests for ``sddc hf manifest`` / ``sddc hf verify`` - pinned-commit content
manifests for reproducible HF pulls.

No live network: the tree API and resolve fetches are either monkeypatched
directly (``hf._fetch_tree`` / ``hf._fetch_file_bytes``, matching this repo's
usual pattern of stubbing the network-touching function) or driven through a
real ``httpx.MockTransport`` for the pagination/URL-shape tests, which exercise
the actual HTTP-facing code without touching the network.
"""

from __future__ import annotations

import hashlib
import json

import httpx
from click.testing import CliRunner

from sddc.cli import cli
from sddc.commands import hf

# ---------------------------------------------------------------------------
# manifest: tree walk + LFS/regular file hashing
# ---------------------------------------------------------------------------


def test_manifest_mixes_lfs_and_regular_files(monkeypatch, tmp_path):
    """A tree response mixing a directory entry, an LFS file, and a regular
    file: the directory is skipped, the LFS sha256 is taken from ``lfs.sha256``
    directly, and the regular file is fetched + hashed locally. Output is
    sorted by path."""
    tree = [
        {"type": "directory", "path": "text_encoders", "oid": "dirsha"},
        {
            "type": "file",
            "path": "text_encoders/clip.safetensors",
            "oid": "blobsha1",
            "size": 133,  # LFS pointer-file size, not the real content size
            "lfs": {"oid": "sha256hex", "size": 123456, "sha256": "b" * 64},
        },
        {
            "type": "file",
            "path": "config.json",
            "oid": "blobsha2",
            "size": 42,
            "lfs": None,
        },
    ]
    monkeypatch.setattr(hf, "_fetch_tree", lambda repo, commit: tree)

    file_bytes = {"config.json": b'{"hello": "world"}'}
    monkeypatch.setattr(hf, "_fetch_file_bytes", lambda repo, commit, path: file_bytes[path])

    out_path = tmp_path / "model.snapshot.json"
    result = CliRunner().invoke(cli, ["hf", "manifest", "org/model", "--commit", "deadbeef", "--out", str(out_path)])

    assert result.exit_code == 0, result.output
    data = json.loads(out_path.read_text())
    assert data["repo"] == "org/model"
    assert data["commit"] == "deadbeef"
    assert data["file_count"] == 2
    assert [f["path"] for f in data["files"]] == ["config.json", "text_encoders/clip.safetensors"]

    config_entry = data["files"][0]
    assert config_entry["size"] == len(file_bytes["config.json"])
    assert config_entry["sha256"] == hashlib.sha256(file_bytes["config.json"]).hexdigest()

    lfs_entry = data["files"][1]
    assert lfs_entry["size"] == 123456  # the real content size, not the 133-byte pointer
    assert lfs_entry["sha256"] == "b" * 64


def test_manifest_is_deterministic_regardless_of_tree_order(monkeypatch, tmp_path):
    """The manifest sorts by path, so it's stable no matter what order the tree
    API happens to return entries in."""
    tree = [
        {"type": "file", "path": "z.json", "oid": "1", "size": 1, "lfs": None},
        {"type": "file", "path": "a.json", "oid": "2", "size": 1, "lfs": None},
    ]
    monkeypatch.setattr(hf, "_fetch_tree", lambda repo, commit: tree)
    monkeypatch.setattr(hf, "_fetch_file_bytes", lambda repo, commit, path: b"x")

    out_path = tmp_path / "model.snapshot.json"
    result = CliRunner().invoke(cli, ["hf", "manifest", "org/model", "--commit", "sha", "--out", str(out_path)])

    assert result.exit_code == 0, result.output
    data = json.loads(out_path.read_text())
    assert [f["path"] for f in data["files"]] == ["a.json", "z.json"]


# ---------------------------------------------------------------------------
# verify: byte-exact comparison against a manifest
# ---------------------------------------------------------------------------


def _build_manifest_and_dir(tmp_path):
    """Write a small local snapshot dir plus a manifest that matches it
    exactly. Returns (local_dir, manifest_path, files)."""
    files = {
        "config.json": b'{"a": 1}',
        "weights/model.safetensors": b"binary-weights-content",
    }
    local_dir = tmp_path / "snapshot"
    for rel, content in files.items():
        p = local_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    records = sorted(
        (
            {"path": rel, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            for rel, content in files.items()
        ),
        key=lambda r: r["path"],
    )
    manifest_data = {"repo": "org/model", "commit": "deadbeef", "file_count": len(records), "files": records}
    manifest_path = tmp_path / "model.snapshot.json"
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
    return local_dir, manifest_path, files


def test_verify_passes_on_matching_dir(tmp_path):
    local_dir, manifest_path, _ = _build_manifest_and_dir(tmp_path)

    result = CliRunner().invoke(cli, ["hf", "verify", str(local_dir), "--manifest", str(manifest_path)])

    assert result.exit_code == 0, result.output
    assert "OK" in result.output


def test_verify_fails_on_missing_file(tmp_path):
    local_dir, manifest_path, _ = _build_manifest_and_dir(tmp_path)
    (local_dir / "config.json").unlink()

    result = CliRunner().invoke(cli, ["hf", "verify", str(local_dir), "--manifest", str(manifest_path)])

    assert result.exit_code != 0
    assert "MISSING" in result.output
    assert "config.json" in result.output


def test_verify_fails_on_extra_file(tmp_path):
    local_dir, manifest_path, _ = _build_manifest_and_dir(tmp_path)
    (local_dir / "stray.txt").write_bytes(b"not in the manifest")

    result = CliRunner().invoke(cli, ["hf", "verify", str(local_dir), "--manifest", str(manifest_path)])

    assert result.exit_code != 0
    assert "EXTRA" in result.output
    assert "stray.txt" in result.output


def test_verify_fails_on_sha_mismatch(tmp_path):
    local_dir, manifest_path, _ = _build_manifest_and_dir(tmp_path)
    # Same size as the original 8-byte config.json, different content/hash,
    # so this exercises the sha256-mismatch branch, not the size-mismatch one.
    (local_dir / "config.json").write_bytes(b'{"a": 2}')

    result = CliRunner().invoke(cli, ["hf", "verify", str(local_dir), "--manifest", str(manifest_path)])

    assert result.exit_code != 0
    assert "MISMATCH" in result.output
    assert "sha256 mismatch" in result.output


# ---------------------------------------------------------------------------
# _fetch_tree / _fetch_file_bytes: real HTTP-facing code over a MockTransport
# ---------------------------------------------------------------------------


def _patch_transport(monkeypatch, handler) -> None:
    """Make every httpx.Client() constructed inside sddc.commands.hf route
    through a MockTransport instead of the network."""
    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)


def test_fetch_tree_paginates_via_link_header(monkeypatch):
    page1 = [{"type": "file", "path": "a.json", "oid": "x", "size": 3, "lfs": None}]
    page2 = [{"type": "file", "path": "b.json", "oid": "y", "size": 4, "lfs": None}]
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "cursor" in url:
            return httpx.Response(200, json=page2)
        return httpx.Response(
            200,
            json=page1,
            headers={"Link": '<https://huggingface.co/api/models/org/repo/tree/deadbeef?cursor=abc>; rel="next"'},
        )

    _patch_transport(monkeypatch, handler)

    entries = hf._fetch_tree("org/repo", "deadbeef")

    assert [e["path"] for e in entries] == ["a.json", "b.json"]
    assert len(requested_urls) == 2
    assert "recursive=true" in requested_urls[0]
    assert "cursor=abc" in requested_urls[1]


def test_fetch_file_bytes_resolves_pinned_commit(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://huggingface.co/org/repo/resolve/deadbeef/config.json"
        return httpx.Response(200, content=b'{"ok": true}')

    _patch_transport(monkeypatch, handler)

    content = hf._fetch_file_bytes("org/repo", "deadbeef", "config.json")

    assert content == b'{"ok": true}'


def test_hf_headers_bearer_token(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.delenv("HUGGING_FACE_HUB_TOKEN", raising=False)
    assert hf._hf_headers() == {}

    monkeypatch.setenv("HF_TOKEN", "hf_testtoken")
    assert hf._hf_headers() == {"Authorization": "Bearer hf_testtoken"}
