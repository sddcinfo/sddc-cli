"""Tests for `sddc k3s import-images` ref handling.

The registry-host check decides whether the registry-pull fallback can ever
succeed for a given image ref. A bare local-build name (scribe-tts:latest) has
no registry, so attempting the pull crashed containerd's ref parser and
hard-failed the whole `gb10 upgrade` on published-release boxes.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from sddc.commands.k3s.import_images import (
    _buildah_export_to_k3s,
    _has_registry_host,
    import_images,
)


def test_bare_local_build_names_have_no_registry():
    assert _has_registry_host("scribe-tts:latest") is False
    assert _has_registry_host("scribe-vllm-asr:latest") is False
    assert _has_registry_host("autoswe-journey-server:dev") is False


def test_registry_qualified_refs_are_pullable():
    assert _has_registry_host("ghcr.io/sddcinfo/scribe-tts:2.0.0") is True
    assert _has_registry_host("docker.io/library/nginx:1.27-alpine") is True
    assert _has_registry_host("localhost/foo:1") is True
    assert _has_registry_host("registry:5000/foo:1") is True


def test_buildah_export_uses_buildah_push_archive_not_docker():
    """The export path is rootless buildah push -> docker-archive, never docker."""
    calls: list[list[str]] = []

    def rec(argv, **_k):
        calls.append(list(argv))
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("sddc.commands.k3s.import_images.subprocess.run", side_effect=rec),
        patch(
            "sddc.commands.k3s.import_images._k3s_ctr_import_path",
            return_value=(True, "imported"),
        ),
    ):
        ok, _detail = _buildah_export_to_k3s("scribe-tts:latest")
    assert ok is True
    pushes = [c for c in calls if c[:2] == ["buildah", "push"]]
    assert pushes and any("docker-archive:" in c[-1] for c in pushes)
    assert not any(c and c[0] == "docker" for c in calls)


def test_from_docker_is_a_deprecated_alias_for_from_buildah():
    """`--from-docker` must still be accepted (alias), routing to the buildah path."""
    with (
        patch("sddc.commands.k3s.import_images._crictl_image_exists", return_value=False),
        patch("sddc.commands.k3s.import_images._buildah_image_exists", return_value=False) as exists,
        patch("sddc.commands.k3s.import_images._has_registry_host", return_value=False),
    ):
        result = CliRunner().invoke(import_images, ["--images", "scribe-tts:latest", "--from-docker"])
    assert result.exit_code == 0, result.output
    # the alias reached the buildah-storage probe (not a docker one)
    exists.assert_called_once_with("scribe-tts:latest")
