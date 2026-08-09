"""``sddc imagegen models`` - fetch the model checkpoints, revision-pinned.

Downloads the ComfyUI-ready checkpoints the imagegen flavors need into the
SwarmUI/ComfyUI model tree on the GB10. Every pull is revision-pinned
(``snapshot_download(revision=<sha>)``) and gated on free disk space up front,
then verified against a per-model manifest of expected files (and a sha256 when
one is known) so an interrupted or wrong-revision pull never looks "done".

Provenance for the four evaluation repos is captured in photo-forge's
``docs/model_pins.md`` (repo, revision, and the upstream license source):

  * z-image-turbo   Comfy-Org/z_image_turbo            Apache-2.0
  * qwen-image      Comfy-Org/Qwen-Image_ComfyUI       Apache-2.0
  * sd3.5-large     Comfy-Org/stable-diffusion-3.5-fp8 Stability AI Community
  * flux2-klein-4b  Comfy-Org/flux2-klein-4B           Apache-2.0

flux2-klein-4b: the pull repo Comfy-Org/flux2-klein-4B is redirected by HF to
the renamed repo Comfy-Org/vae-text-encorder-for-flux-klein-4b. The pin follows
the redirect; the revision is what matters. The on-disk dir stays ``flux2-klein``
so already-present detection keeps skipping it.

The photo flavor adds four more:

  * supir         Kijai/SUPIR_pruned      MIT (the SUPIR restore weights)
  * ultrasharp    Kim2091/UltraSharp      an ESRGAN upscale model
  * juggernaut-xl RunDiffusion/Juggernaut-XL-v9 CreativeML OpenRAIL-M, used only
                  as the SDXL prior SUPIR restores against (not a generator).
  * hidream-o1    Comfy-Org/HiDream-O1-Image  MIT. Gated: not pulled by default,
                  only via `--only hidream-o1` (a 16 GB checkpoint).

supir + ultrasharp already exist on this box as hfcache symlinks under
``/data/imagegen/models/{supir,upscale_models}``; presence detection treats a
resolvable symlink with a matching filename as present, so a pull skips them.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import click

from sddc.commands.imagegen._group import imagegen


@dataclass(frozen=True)
class ModelSpec:
    """One pinned model download.

    ``subdir`` is the download target relative to the model-tree root (empty
    means the root itself, used when the repo already carries the ComfyUI
    category dir in its own paths). ``expected`` lists the files a good pull must
    produce as ``(relative-path-or-filename, sha256 | None)``; the path is
    matched by suffix and a sha256 (when known) is verified after download.
    ``gated`` models are excluded from the default pull and reachable only via
    ``--only``. ``unavailable_msg`` fires (with ``repo_id`` None) when no verified
    repack exists yet, so the pull fails informatively instead of guessing.
    """

    repo_id: str | None
    revision: str | None
    subdir: str
    allow_patterns: list[str] | None
    expected: list[tuple[str, str | None]] = field(default_factory=list)
    gated: bool = False
    unavailable_msg: str | None = None


MODELS: dict[str, ModelSpec] = {
    "z-image-turbo": ModelSpec(
        repo_id="Comfy-Org/z_image_turbo",
        revision="d24c4cf2a0cd98a42f23467e27e3d76ee9438b8e",
        subdir="z-image-turbo",
        allow_patterns=["split_files/**"],
        expected=[
            ("split_files/diffusion_models/z_image_turbo_bf16.safetensors", None),
            ("split_files/text_encoders/qwen_3_4b.safetensors", None),
            ("split_files/vae/ae.safetensors", None),
        ],
    ),
    "qwen-image": ModelSpec(
        repo_id="Comfy-Org/Qwen-Image_ComfyUI",
        revision="46839d338df81ce625d5fae27d7e370314c0fbc9",
        subdir="qwen-image",
        allow_patterns=["split_files/**"],
        expected=[
            ("split_files/diffusion_models/qwen_image_bf16.safetensors", None),
            ("split_files/text_encoders/qwen_2.5_vl_7b.safetensors", None),
            ("split_files/vae/qwen_image_vae.safetensors", None),
        ],
    ),
    "sd3.5-large": ModelSpec(
        repo_id="Comfy-Org/stable-diffusion-3.5-fp8",
        revision="05a7e90d80ab0eb9bcc2fa198a08273a133ec56c",
        subdir="sd3.5-large",
        allow_patterns=["sd3.5_large_fp8_scaled.safetensors", "text_encoders/**"],
        expected=[
            ("sd3.5_large_fp8_scaled.safetensors", None),
            ("text_encoders/clip_g.safetensors", None),
            ("text_encoders/clip_l.safetensors", None),
        ],
    ),
    "flux2-klein-4b": ModelSpec(
        repo_id="Comfy-Org/flux2-klein-4B",
        revision="a9e4ca87c16db4c4e1a16406a9ddb300ab0ae246",
        subdir="flux2-klein",
        allow_patterns=["split_files/**"],
        expected=[
            ("split_files/diffusion_models/flux-2-klein-4b.safetensors", None),
            ("split_files/text_encoders/qwen_3_4b.safetensors", None),
            ("split_files/vae/flux2-vae.safetensors", None),
        ],
    ),
    "supir": ModelSpec(
        repo_id="Kijai/SUPIR_pruned",
        revision="eaabd8ecd86906f97626a39f3b9fe882d52d697d",
        subdir="supir",
        allow_patterns=["SUPIR-v0Q_fp16.safetensors"],
        expected=[
            (
                "SUPIR-v0Q_fp16.safetensors",
                "3eef33ec7633122ca23b1e5ef167faa048b5a0845768694d5e8070138ac013ce",
            ),
        ],
    ),
    "ultrasharp": ModelSpec(
        repo_id="Kim2091/UltraSharp",
        revision="920fe218c211f831b43cb30327f203e2b59f5dab",
        subdir="upscale_models",
        allow_patterns=["4x-UltraSharp.pth"],
        expected=[
            (
                "4x-UltraSharp.pth",
                "a5812231fc936b42af08a5edba784195495d303d5b3248c24489ef0c4021fe01",
            ),
        ],
    ),
    "juggernaut-xl": ModelSpec(
        repo_id="RunDiffusion/Juggernaut-XL-v9",
        revision="cf419233522daa0b9ea36c3aff98fa2cab1fb0fb",
        subdir="checkpoints",
        allow_patterns=["Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"],
        expected=[
            (
                "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors",
                "c9e3e68f89b8e38689e1097d4be4573cf308de4e3fd044c64ca697bdb4aa8bca",
            ),
        ],
    ),
    "hidream-o1": ModelSpec(
        repo_id="Comfy-Org/HiDream-O1-Image",
        revision="54d16b20496bbd1bdfa6f79ec1ad2d6f0bfd2dcc",
        subdir="",
        allow_patterns=["checkpoints/hidream_o1_image_bf16.safetensors"],
        expected=[
            (
                "checkpoints/hidream_o1_image_bf16.safetensors",
                "0520134a47e5b2bacea25804b2a6021413eb95945344b5a953aa14170edff1aa",
            ),
        ],
        gated=True,
    ),
}

# Free space required before starting (the default set totals roughly 55 GB;
# ask for headroom so a near-full disk fails fast instead of mid-download).
_MIN_FREE_GB = 60

_DEFAULT_ROOT = Path("/data/imagegen/models")

_CHUNK_SIZE = 1 << 20


def models_root() -> Path:
    """Resolve the ComfyUI model-tree root (override with IMAGEGEN_MODELS_DIR)."""
    return Path(os.environ.get("IMAGEGEN_MODELS_DIR", str(_DEFAULT_ROOT)))


def default_models() -> list[str]:
    """The models pulled when no ``--only`` is given (every non-gated entry)."""
    return [name for name, spec in MODELS.items() if not spec.gated]


def target_dir(root: Path, spec: ModelSpec) -> Path:
    """The download target for ``spec`` (the root itself when subdir is empty)."""
    return root / spec.subdir if spec.subdir else root


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_expected(target: Path, rel: str) -> Path | None:
    """Locate an expected file under ``target``, matching by path suffix.

    A resolvable symlink counts as present (``is_file`` follows the link), so the
    hfcache symlinks for supir/ultrasharp resolve here. Tries the exact relative
    path first, then falls back to a name search so a filename-only expectation
    still matches a file the download nested under a subdir.
    """
    direct = target / rel
    if direct.is_file():
        return direct
    name = rel.rsplit("/", 1)[-1]
    if not target.is_dir():
        return None
    for p in target.rglob(name):
        if p.is_file() and (p.as_posix().endswith(rel) or p.name == rel):
            return p
    return None


def spec_present(root: Path, spec: ModelSpec) -> bool:
    """True when every expected file for ``spec`` resolves under its target."""
    target = target_dir(root, spec)
    if not spec.expected:
        return False
    return all(find_expected(target, rel) is not None for rel, _sha in spec.expected)


def verify_spec(root: Path, spec: ModelSpec) -> list[str]:
    """Return a list of problems with ``spec``'s files (empty means verified)."""
    problems: list[str] = []
    target = target_dir(root, spec)
    for rel, sha in spec.expected:
        found = find_expected(target, rel)
        if found is None:
            problems.append(f"missing expected file {rel}")
            continue
        if sha is not None:
            actual = _sha256_file(found)
            if actual != sha:
                problems.append(f"{rel}: sha256 mismatch (expected {sha}, got {actual})")
    return problems


def _free_gb(path: Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / (1024**3)


@imagegen.group("models")
def models() -> None:
    """Manage the imagegen model checkpoints."""


@models.command("pull")
@click.option(
    "--only",
    "only",
    multiple=True,
    type=click.Choice(list(MODELS)),
    help="Pull only these models (repeatable). Default: every non-gated model.",
)
def pull(only: tuple[str, ...]) -> None:
    """Download the pinned checkpoints into the ComfyUI model tree."""
    try:
        from huggingface_hub import snapshot_download
        from huggingface_hub.errors import HfHubHTTPError
    except ImportError as e:
        raise click.ClickException("huggingface_hub is not installed in the sddc interpreter.") from e

    root = models_root()
    wanted_keys = list(only) if only else default_models()
    wanted = {k: MODELS[k] for k in wanted_keys}

    free = _free_gb(root)
    click.echo(f"models dir: {root}")
    click.echo(f"free space: {free:.0f} GB (need >= {_MIN_FREE_GB} GB)")
    if free < _MIN_FREE_GB:
        raise click.ClickException(f"insufficient free space: {free:.0f} GB < {_MIN_FREE_GB} GB required.")
    root.mkdir(parents=True, exist_ok=True)

    failures: list[tuple[str, str]] = []
    for name, spec in wanted.items():
        if spec.repo_id is None:
            failures.append((name, spec.unavailable_msg or "no verified repack; pin it in models.py first."))
            continue
        target = target_dir(root, spec)
        if spec_present(root, spec):
            click.secho(f"  SKIP  {name} (already present at {target})", fg="cyan")
            continue
        click.echo(f"  PULL  {name} <- {spec.repo_id}@{spec.revision[:12]}")
        try:
            snapshot_download(
                repo_id=spec.repo_id,
                revision=spec.revision,
                local_dir=str(target),
                allow_patterns=spec.allow_patterns,
            )
        except HfHubHTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", "?")
            failures.append((name, f"HTTP {status}: {e}"))
            continue
        except Exception as e:
            failures.append((name, f"{type(e).__name__}: {e}"))
            continue
        problems = verify_spec(root, spec)
        if problems:
            failures.append((name, "; ".join(problems)))
        else:
            click.secho(f"  OK    {name} -> {target}", fg="green")

    if failures:
        for name, err in failures:
            click.secho(f"  FAIL  {name}: {err}", fg="red", err=True)
        raise click.ClickException(f"{len(failures)} model(s) failed to download.")
    click.secho("All requested models present and verified.", fg="green")
