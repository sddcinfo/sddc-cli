"""Offline artifact caches for a 100%-offline GB10 onboard.

The target GB10 only has the slow GL-router uplink (and no AP/STA until
meeting-scribe configures it), so the onboard must never reach the internet.
These stagers pre-populate the provisioning tree on THIS dev box (which has the
artifacts + a fast uplink) so the target pulls everything over the LAN:

  - HuggingFace models  (_stage_hf_models)   -> /data/provision/hf/<repo>.tar
  - mise + python 3.14  (_stage_mise_python) -> /data/provision/mise/
  - signed apt repo     (_stage_apt_repo)    -> /data/provision/apt/      [added next]
  - fwupd firmware cabs (_stage_fwupd)       -> /data/provision/fwupd/    [added next]

Each records an exact, checksummed contract in manifest.yaml so the onboard can
verify presence + integrity before use, and `assert_manifest_complete` gates
`serve up` on them. Staging reads source trees in place (same-filesystem) and
writes one tar per artifact; idempotent on source mtime.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import click

from sddc.commands.gb10_serve_common import _force_unlink, _write_sha_sidecar
from sddc.commands.gb10_serve_manifest import write_manifest_fields
from sddc.output import SddcError

# ─────────────────────────────────────────────────────────────────────────────
# HuggingFace models
# ─────────────────────────────────────────────────────────────────────────────

# The FULL supported offline model set (meeting-scribe ASR/TTS/diarize +
# the autosre vLLM translation model). Always staged in full so the
# serve/onboard contract can't desync - `--enable-diarization` at onboard only
# toggles whether diarization is enabled, not whether the model is present.
# Keep in sync with meeting-scribe's recipes / all_model_ids(include_shared=True).
_HF_MODELS: tuple[str, ...] = (
    "nvidia/Qwen3.6-35B-A3B-NVFP4",  # translation (shared with autosre vLLM)
    "Qwen/Qwen3-ASR-1.7B",
    "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
    "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice",  # voice-clone
    "pyannote/speaker-diarization-community-1",
    "pyannote/segmentation-3.0",
)


def _hf_hub_dir() -> Path:
    """Resolve the HF hub cache on this dev box (prefers /data/huggingface)."""
    home = os.environ.get("HF_HOME") or "/data/huggingface"
    hub = Path(home) / "hub"
    if hub.is_dir():
        return hub
    alt = Path.home() / ".cache" / "huggingface" / "hub"
    if alt.is_dir():
        return alt
    raise SddcError(f"HuggingFace hub cache not found at {hub} or {alt}")


def _cache_dir_name(repo_id: str) -> str:
    """HF cache dir name for a repo id (Qwen/Foo -> models--Qwen--Foo)."""
    return "models--" + repo_id.replace("/", "--")


def _tar_name(repo_id: str) -> str:
    return repo_id.replace("/", "--") + ".tar"


def _newest_mtime(tree: Path) -> float:
    newest = tree.stat().st_mtime
    for p in tree.rglob("*"):
        try:
            m = p.lstat().st_mtime  # lstat: don't follow the HF blob symlinks
        except OSError:
            continue
        if m > newest:
            newest = m
    return newest


def _stage_hf_models(data_path: Path) -> None:
    """Tar each production HF model dir into /data/provision/hf/<repo>.tar.

    `tar` (not wget -r) preserves the HF cache blob/snapshot symlink layout, so
    the target extracts straight into its own hub. Idempotent: a tar is rebuilt
    only when older than the newest file in its source tree. Records the
    repo->tar map + sha256 (cached in a sidecar - we don't re-hash ~44 GB every
    run) in manifest.yaml under `hf_models`.
    """
    hub = _hf_hub_dir()
    out = data_path / "hf"
    out.mkdir(parents=True, exist_ok=True)
    staged: dict[str, dict[str, str]] = {}
    for repo in _HF_MODELS:
        src = hub / _cache_dir_name(repo)
        if not src.is_dir():
            raise SddcError(
                f"HF model {repo} not cached at {src}.\n  Fetch it on the dev box first: sddc hf download {repo}"
            )
        tar = out / _tar_name(repo)
        sidecar = tar.with_suffix(tar.suffix + ".sha256")
        if tar.exists() and sidecar.exists() and tar.stat().st_mtime >= _newest_mtime(src):
            click.secho(f"  HF {repo}: up to date - skip", fg="green")
            sha = sidecar.read_text().strip().split()[0]
        else:
            click.echo(f"  HF {repo}: tar → hf/{tar.name} ...")
            _force_unlink(tar)
            # -C hub <models--repo>: the tar holds the cache dir relative to hub,
            # so it extracts straight into the target's hub/.
            result = subprocess.run(
                ["tar", "-C", str(hub), "-cf", str(tar), _cache_dir_name(repo)],
                capture_output=True,
                text=True,
                timeout=3600,
                check=False,
            )
            if result.returncode != 0:
                raise SddcError(f"tar of {repo} failed: {result.stderr[-300:]}")
            sha = _write_sha_sidecar(tar)  # compute once, cache for reuse
        staged[repo] = {"tar": tar.name, "sha256": sha}
    write_manifest_fields(data_path, {"hf_models": staged})
    click.secho(f"  HF models staged: {len(staged)} model(s) under hf/.", fg="green")


# ─────────────────────────────────────────────────────────────────────────────
# mise + python 3.14 (prepared runtime - NO `mise install` on the target)
# ─────────────────────────────────────────────────────────────────────────────

_MISE_PY_VERSION = "3.14.4"
# Where sddc-cli-bootstrap.sh extracts the runtime on the TARGET (MISE_DATA_DIR
# is /opt/mise there) + the resulting interpreter - recorded so onboard can
# resolve the EXACT staged python and never fall back to the system 3.12.
_TARGET_MISE_DATA = "/opt/mise"
_TARGET_PY_INSTALL = f"{_TARGET_MISE_DATA}/installs/python/{_MISE_PY_VERSION}"
_TARGET_PY_INTERP = f"{_TARGET_PY_INSTALL}/bin/python{_MISE_PY_VERSION.rsplit('.', 1)[0]}"


def _dev_mise_python_tree() -> Path:
    """The dev box's installed, relocatable python-build-standalone tree."""
    candidates = [
        Path.home() / ".local" / "share" / "mise" / "installs" / "python" / _MISE_PY_VERSION,
        Path(_TARGET_MISE_DATA) / "installs" / "python" / _MISE_PY_VERSION,
    ]
    for c in candidates:
        if (c / "bin").is_dir():
            return c
    raise SddcError(
        f"mise python {_MISE_PY_VERSION} not installed on the dev box "
        f"(looked in {[str(c) for c in candidates]}); `mise install python@{_MISE_PY_VERSION}` first"
    )


def _stage_mise_python(data_path: Path) -> None:
    """Stage the mise binary + a prepared python 3.14.4 tree for offline install.

    `mise install` is NOT offline (it hits GitHub's attestation API), so we ship
    the dev box's already-built, relocatable runtime tree as a tar; the target's
    sddc-cli-bootstrap extracts it to `_TARGET_PY_INSTALL` (no `mise install`).
    Records an EXACT contract (version + target install_path + interpreter +
    sha) in manifest.yaml under `mise`.
    """
    import shutil

    out = data_path / "mise"
    out.mkdir(parents=True, exist_ok=True)
    tree = _dev_mise_python_tree()

    # mise binary
    mise_bin = shutil.which("mise") or str(Path.home() / ".local" / "bin" / "mise")
    if not Path(mise_bin).exists():
        raise SddcError(f"mise binary not found ({mise_bin})")
    dst_bin = out / "mise"
    _force_unlink(dst_bin)
    shutil.copy2(mise_bin, dst_bin)
    dst_bin.chmod(0o755)

    # prepared python tree → tar
    tar = out / f"python-{_MISE_PY_VERSION}.tar"
    if tar.exists() and tar.stat().st_mtime >= _newest_mtime(tree):
        click.secho(f"  mise python {_MISE_PY_VERSION}: up to date - skip", fg="green")
    else:
        click.echo(f"  mise python {_MISE_PY_VERSION}: tar → mise/{tar.name} ...")
        _force_unlink(tar)
        # -C <parent> <version>: tar holds the `3.14.4/` dir so the target
        # extracts it under installs/python/.
        result = subprocess.run(
            ["tar", "-C", str(tree.parent), "-cf", str(tar), tree.name],
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        if result.returncode != 0:
            raise SddcError(f"tar of mise python failed: {result.stderr[-300:]}")
    sha = _write_sha_sidecar(tar)
    write_manifest_fields(
        data_path,
        {
            "mise": {
                "python_version": _MISE_PY_VERSION,
                "install_path": _TARGET_PY_INSTALL,
                "interpreter": _TARGET_PY_INTERP,
                "tar": tar.name,
                "tar_sha256": sha,
                "mise_bin": dst_bin.name,
            }
        },
    )
    click.secho(f"  mise + python {_MISE_PY_VERSION} staged under mise/.", fg="green")
