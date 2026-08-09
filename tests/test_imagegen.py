"""Tests for the ``sddc imagegen`` model pulls and flavor-swap bring-up.

Two surfaces are covered:

  * ``imagegen models pull`` - the pinned revision reaches snapshot_download, the
    expected-file manifest is verified (presence + sha256), symlinked weights
    count as present, and an unpinned entry fails informatively.
  * ``imagegen up --flavor`` - the transactional swap (scale 0 -> upgrade ->
    scale 1 -> verify), the rollback on an upgrade failure and on an imageID
    mismatch, the no-op when the flavor + imageID already match, and the
    second-build case (same flavor, new source tag forces a swap).

The pull tests fake ``huggingface_hub.snapshot_download``; the up tests fake the
``_core`` truth/kubectl/helm layer so no cluster is touched.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from click.testing import CliRunner

from sddc.cli import cli
from sddc.commands.imagegen import _core as core
from sddc.commands.imagegen import models as m

# ---------------------------------------------------------------------------
# models pull: revision-pinned downloads + expected-file verification
# ---------------------------------------------------------------------------


def test_pull_passes_pinned_revision_and_verifies(monkeypatch, tmp_path):
    """The pinned revision + allow_patterns reach snapshot_download, and a pull
    that produces every expected file verifies clean."""
    import huggingface_hub

    calls: list[dict] = []

    def fake(repo_id, revision, local_dir, allow_patterns):
        calls.append(
            {"repo_id": repo_id, "revision": revision, "local_dir": local_dir, "allow_patterns": allow_patterns}
        )
        for rel, _sha in m.MODELS["z-image-turbo"].expected:
            p = Path(local_dir) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"")

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake)
    monkeypatch.setattr(m, "_free_gb", lambda _p: 999.0)
    monkeypatch.setenv("IMAGEGEN_MODELS_DIR", str(tmp_path))

    result = CliRunner().invoke(cli, ["imagegen", "models", "pull", "--only", "z-image-turbo"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["repo_id"] == "Comfy-Org/z_image_turbo"
    assert calls[0]["revision"] == "d24c4cf2a0cd98a42f23467e27e3d76ee9438b8e"
    assert calls[0]["allow_patterns"] == ["split_files/**"]
    assert "OK" in result.output


def test_pull_sha_mismatch_fails(monkeypatch, tmp_path):
    """A downloaded file whose sha256 does not match the pinned manifest fails."""
    import huggingface_hub

    def fake(repo_id, revision, local_dir, allow_patterns):
        p = Path(local_dir) / "SUPIR-v0Q_fp16.safetensors"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"not the real weights")

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake)
    monkeypatch.setattr(m, "_free_gb", lambda _p: 999.0)
    monkeypatch.setenv("IMAGEGEN_MODELS_DIR", str(tmp_path))

    result = CliRunner().invoke(cli, ["imagegen", "models", "pull", "--only", "supir"])

    assert result.exit_code != 0
    assert "sha256 mismatch" in result.output


def test_pull_missing_expected_file_fails(monkeypatch, tmp_path):
    """A pull that omits an expected file is a failure, not a silent success."""
    import huggingface_hub

    def fake(repo_id, revision, local_dir, allow_patterns):
        p = Path(local_dir) / "split_files/diffusion_models/z_image_turbo_bf16.safetensors"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake)
    monkeypatch.setattr(m, "_free_gb", lambda _p: 999.0)
    monkeypatch.setenv("IMAGEGEN_MODELS_DIR", str(tmp_path))

    result = CliRunner().invoke(cli, ["imagegen", "models", "pull", "--only", "z-image-turbo"])

    assert result.exit_code != 0
    assert "missing expected file" in result.output


def test_pull_skips_present_symlink(monkeypatch, tmp_path):
    """A resolvable symlink with the expected filename counts as present, so the
    pull skips the model without calling snapshot_download."""
    import huggingface_hub

    calls: list = []
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **k: calls.append(k))
    monkeypatch.setattr(m, "_free_gb", lambda _p: 999.0)
    monkeypatch.setenv("IMAGEGEN_MODELS_DIR", str(tmp_path))

    real = tmp_path / "hfcache" / "SUPIR-v0Q_fp16.safetensors"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"weights")
    (tmp_path / "supir").mkdir()
    (tmp_path / "supir" / "SUPIR-v0Q_fp16.safetensors").symlink_to(real)

    result = CliRunner().invoke(cli, ["imagegen", "models", "pull", "--only", "supir"])

    assert result.exit_code == 0, result.output
    assert "SKIP" in result.output
    assert calls == []


def test_pull_unpinned_model_fails_informatively(monkeypatch, tmp_path):
    """An entry with no pinned repo fails with its message and never downloads."""
    import huggingface_hub

    calls: list = []
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **k: calls.append(k))
    monkeypatch.setattr(m, "_free_gb", lambda _p: 999.0)
    monkeypatch.setenv("IMAGEGEN_MODELS_DIR", str(tmp_path))
    monkeypatch.setitem(
        m.MODELS,
        "hidream-o1",
        m.ModelSpec(
            repo_id=None,
            revision=None,
            subdir="",
            allow_patterns=None,
            expected=[],
            gated=True,
            unavailable_msg="no verified ComfyUI repack; pin it in models.py when one exists",
        ),
    )

    result = CliRunner().invoke(cli, ["imagegen", "models", "pull", "--only", "hidream-o1"])

    assert result.exit_code != 0
    assert "no verified ComfyUI repack" in result.output
    assert calls == []


# ---------------------------------------------------------------------------
# verify_spec / spec_present unit coverage (sha + symlink)
# ---------------------------------------------------------------------------


def test_verify_spec_sha_success_and_failure(tmp_path):
    content = b"hello world"
    good_sha = hashlib.sha256(content).hexdigest()
    f = tmp_path / "checkpoints" / "model.safetensors"
    f.parent.mkdir(parents=True)
    f.write_bytes(content)

    ok = m.ModelSpec("x/y", "r", "checkpoints", None, expected=[("model.safetensors", good_sha)])
    assert m.verify_spec(tmp_path, ok) == []

    bad = m.ModelSpec("x/y", "r", "checkpoints", None, expected=[("model.safetensors", "0" * 64)])
    problems = m.verify_spec(tmp_path, bad)
    assert problems and "sha256 mismatch" in problems[0]

    missing = m.ModelSpec("x/y", "r", "checkpoints", None, expected=[("absent.safetensors", None)])
    assert any("missing expected file" in p for p in m.verify_spec(tmp_path, missing))


def test_spec_present_resolves_symlink(tmp_path):
    real = tmp_path / "hfcache" / "4x-UltraSharp.pth"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"x")
    (tmp_path / "upscale_models").mkdir()
    (tmp_path / "upscale_models" / "4x-UltraSharp.pth").symlink_to(real)

    spec = m.MODELS["ultrasharp"]
    assert m.spec_present(tmp_path, spec)

    real.unlink()  # a dangling symlink is not present
    assert not m.spec_present(tmp_path, spec)


def test_default_models_excludes_gated():
    assert "hidream-o1" not in m.default_models()
    assert m.MODELS["hidream-o1"].gated
    assert "z-image-turbo" in m.default_models()


# ---------------------------------------------------------------------------
# resolve_flavor + identity plumbing
# ---------------------------------------------------------------------------


def test_resolve_flavor_comfyui():
    t = core.resolve_flavor("comfyui")
    assert (t.repository, t.tag, t.expected_image_id) == ("localhost/imagegen-comfyui", "gb10", None)


def test_resolve_flavor_photo_uses_identity(monkeypatch):
    monkeypatch.setattr(core, "photo_source_tag", lambda: "src-abc123")
    monkeypatch.setattr(core, "photo_identity", lambda: ("src-abc123", "sha256:deadbeef"))
    t = core.resolve_flavor("photo")
    assert t.repository == "localhost/imagegen-photo"
    assert t.tag == "src-abc123"
    assert t.expected_image_id == "sha256:deadbeef"


def test_resolve_flavor_photo_identity_absent_skips_id(monkeypatch):
    monkeypatch.setattr(core, "photo_source_tag", lambda: "src-abc123")
    monkeypatch.setattr(core, "photo_identity", lambda: None)
    t = core.resolve_flavor("photo")
    assert t.expected_image_id is None


def test_photo_identity_parses_file(monkeypatch, tmp_path):
    (tmp_path / "IDENTITY").write_text("src-f02f4e566d29 sha256:6ca6d0\n")
    monkeypatch.setattr(core, "_imagegen_photo_dir", lambda: tmp_path)
    assert core.photo_identity() == ("src-f02f4e566d29", "sha256:6ca6d0")


def test_photo_identity_absent_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "_imagegen_photo_dir", lambda: tmp_path)
    assert core.photo_identity() is None


def test_image_ids_match_normalizes_prefix():
    assert core.image_ids_match("localhost/imagegen-photo@sha256:abc", "sha256:abc")
    assert core.image_ids_match("sha256:abc", "sha256:abc")
    assert not core.image_ids_match("sha256:abc", "sha256:def")
    assert not core.image_ids_match(None, "sha256:abc")


# ---------------------------------------------------------------------------
# up --flavor: transactional swap
# ---------------------------------------------------------------------------


def _swap_env(monkeypatch):
    """Fake the _core truth/kubectl/helm layer. Returns (state, calls).

    Default state: imagegen is up and healthy running the comfyui image, and the
    requested target is the photo flavor with a distinct expected imageID."""
    calls: list = []
    state: dict = {
        "truth": core.Truth(mode="imagegen", phase="done", replicas=1, ready=True),
        "deployed": ("localhost/imagegen-comfyui", "gb10"),
        "pod_image_id": None,
        "replicas": 1,
        "helm_rev": 5,
        "upgrade_ok": True,
        "wait_ready_ok": True,
        "deployment_exists": True,
        "target": core.FlavorTarget("localhost/imagegen-photo", "src-new", "sha256:new"),
    }

    def rec(name, ret=None):
        def f(*a, **k):
            calls.append((name, a))
            return ret

        return f

    def scale(n):
        calls.append(("scale", (n,)))
        state["replicas"] = n

    def wait_ready(*a, **k):
        calls.append(("wait_ready", a))
        return state["wait_ready_ok"]

    def pod_image_id():
        calls.append(("pod_image_id", ()))
        return state["pod_image_id"]

    def helm_set_flavor_image(repo, tag, *a, **k):
        calls.append(("helm_set_flavor_image", (repo, tag)))
        return (state["upgrade_ok"], "detail")

    def helm_rollback(rev, *a, **k):
        calls.append(("helm_rollback", (rev,)))
        return (True, "")

    monkeypatch.setattr(core, "read_truth", lambda: state["truth"])
    monkeypatch.setattr(core, "resolve_flavor", lambda flavor, expect=None: state["target"])
    monkeypatch.setattr(core, "deployed_image", lambda: state["deployed"])
    monkeypatch.setattr(core, "pod_image_id", pod_image_id)
    monkeypatch.setattr(core, "deployment_exists", lambda: state["deployment_exists"])
    monkeypatch.setattr(core, "_deploy_replicas", lambda: state["replicas"])
    monkeypatch.setattr(core, "helm_revision", lambda: state["helm_rev"])
    monkeypatch.setattr(core, "scale", scale)
    monkeypatch.setattr(core, "wait_pod_deleted", rec("wait_pod_deleted"))
    monkeypatch.setattr(core, "wait_ready", wait_ready)
    monkeypatch.setattr(core, "helm_set_flavor_image", helm_set_flavor_image)
    monkeypatch.setattr(core, "helm_rollback", helm_rollback)
    monkeypatch.setattr(core, "print_access", rec("print_access"))
    monkeypatch.setattr(core, "autosre", rec("autosre", (0, "")))
    return state, calls


def _names(calls):
    return [c[0] for c in calls]


def test_up_flavor_swap_ordering(monkeypatch):
    state, calls = _swap_env(monkeypatch)
    state["pod_image_id"] = "sha256:new"  # verify passes after the swap

    result = CliRunner().invoke(cli, ["imagegen", "up", "--flavor", "photo"])

    assert result.exit_code == 0, result.output
    i_scale0 = calls.index(("scale", (0,)))
    i_upgrade = _names(calls).index("helm_set_flavor_image")
    i_scale1 = calls.index(("scale", (1,)))
    i_wait = _names(calls).index("wait_ready")
    i_verify = _names(calls).index("pod_image_id")
    assert i_scale0 < i_upgrade < i_scale1 < i_wait < i_verify
    assert ("helm_rollback", (5,)) not in calls


def test_up_flavor_rollback_on_upgrade_failure(monkeypatch):
    state, calls = _swap_env(monkeypatch)
    state["upgrade_ok"] = False

    result = CliRunner().invoke(cli, ["imagegen", "up", "--flavor", "photo"])

    assert result.exit_code != 0
    assert ("helm_rollback", (5,)) in calls
    # The prior replica count (1) is restored after the rollback.
    r_idx = calls.index(("helm_rollback", (5,)))
    assert ("scale", (1,)) in calls[r_idx:]


def test_up_flavor_rollback_on_imageid_mismatch(monkeypatch):
    state, calls = _swap_env(monkeypatch)
    state["pod_image_id"] = "sha256:wrong"  # != expected sha256:new

    result = CliRunner().invoke(cli, ["imagegen", "up", "--flavor", "photo"])

    assert result.exit_code != 0
    assert "does not match" in result.output
    assert ("helm_rollback", (5,)) in calls


def test_up_flavor_noop_when_already_matching(monkeypatch):
    state, calls = _swap_env(monkeypatch)
    state["deployed"] = ("localhost/imagegen-photo", "src-current")
    state["pod_image_id"] = "sha256:match"
    state["target"] = core.FlavorTarget("localhost/imagegen-photo", "src-current", "sha256:match")

    result = CliRunner().invoke(cli, ["imagegen", "up", "--flavor", "photo"])

    assert result.exit_code == 0, result.output
    assert "no-op" in result.output
    assert "helm_set_flavor_image" not in _names(calls)
    assert ("scale", (0,)) not in calls


def test_up_flavor_second_build_forces_swap(monkeypatch):
    """Same repository, new source tag (a rebuild): the swap is forced even though
    the image repository is unchanged."""
    state, calls = _swap_env(monkeypatch)
    state["deployed"] = ("localhost/imagegen-photo", "src-OLD")
    state["target"] = core.FlavorTarget("localhost/imagegen-photo", "src-NEW", "sha256:new")
    state["pod_image_id"] = "sha256:new"  # verify passes after the swap

    result = CliRunner().invoke(cli, ["imagegen", "up", "--flavor", "photo"])

    assert result.exit_code == 0, result.output
    assert "helm_set_flavor_image" in _names(calls)
    upgrade = next(c for c in calls if c[0] == "helm_set_flavor_image")
    assert upgrade[1] == ("localhost/imagegen-photo", "src-NEW")


# ---------------------------------------------------------------------------
# import-images force-buildah predicate
# ---------------------------------------------------------------------------


def test_is_force_buildah_predicate():
    from sddc.commands.k3s import import_images as ii

    assert ii._is_force_buildah("localhost/imagegen-photo:src-abc123")
    assert not ii._is_force_buildah("scribe-tts:latest")
    assert not ii._is_force_buildah("localhost/imagegen-comfyui:gb10")
