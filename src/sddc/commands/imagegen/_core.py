"""Shared helpers for the ``sddc imagegen`` group.

The imagegen lifecycle is a RECONCILER over live truth, not a fixed sequence:
the cross-repo split (autosre owns GPU arbitration, sddc owns the imagegen
namespace) means a crash can land the box in a limbo state, so every `up`/`down`
reads the live truth and converges. The three truth signals are:

  * ``L`` - the autosre GPU latch (mode, phase), read via `autosre dedicated status`
  * ``R`` - the imagegen Deployment replica count (or None when absent)
  * ``P`` - whether the imagegen pod is Ready

GPU-vacated (scribe + vLLM scaled to 0) is true exactly when ``L.mode ==
imagegen``. The hazard to avoid is restoring vLLM while a SwarmUI pod still holds
GPU memory, so every path that calls `autosre dedicated down` first scales the
imagegen pod to 0 and waits for it to be fully deleted.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import click

from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

NS = "imagegen"
RELEASE = "imagegen"
SELECTOR = "app.kubernetes.io/instance=imagegen"
SWARMUI_PORT = 7801

# Flavor -> image repository. comfyui is the base ComfyUI image; photo is the
# upscale/detail flavor (SUPIR + flow-matching + DyPE + UltimateSDUpscale). Both
# live in k3s containerd, not a registry (pullPolicy Never), so the tag/digest is
# the deploy identity we verify against the running pod's imageID.
FLAVORS: dict[str, str] = {
    "comfyui": "localhost/imagegen-comfyui",
    "photo": "localhost/imagegen-photo",
}
COMFYUI_TAG = "gb10"


@dataclass
class Truth:
    """The live state the reconciler converges over."""

    mode: str  # autosre latch mode: shared | dedicated | imagegen
    phase: str  # autosre latch phase: done | up:* | ig-up:* | down:*
    replicas: int | None  # imagegen Deployment .spec.replicas, None when absent
    ready: bool  # imagegen pod Ready (status.readyReplicas >= 1)

    @property
    def gpu_vacated(self) -> bool:
        return self.mode == "imagegen"

    @property
    def healthy(self) -> bool:
        return self.mode == "imagegen" and self.phase == "done" and self.replicas == 1 and self.ready


def _autosre_bin() -> str:
    return shutil.which("autosre") or str(Path.home() / ".local" / "bin" / "autosre")


def autosre(*args: str, timeout: int = 1800) -> tuple[int, str]:
    """Run an ``autosre dedicated …`` command; return (rc, combined output)."""
    p = subprocess.run(
        [_autosre_bin(), "dedicated", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def kubectl(*args: str, timeout: int = 120) -> tuple[int, str]:
    """Run kubectl (sudo-wrapped when the operator kubeconfig needs it)."""
    p = subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def read_autosre_latch() -> tuple[str, str]:
    """Return the autosre GPU latch (mode, phase) by parsing `dedicated status`.

    Parsing the command output (rather than the latch file) keeps us decoupled
    from autosre's on-disk path. Defaults to ('shared', 'done') if unreadable."""
    rc, out = autosre("status", timeout=30)
    mode, phase = "shared", "done"
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("mode:"):
                mode = line.split(":", 1)[1].strip()
            elif line.startswith("phase:"):
                phase = line.split(":", 1)[1].strip()
    return mode, phase


def _deploy_replicas() -> int | None:
    rc, out = kubectl("get", "deploy", RELEASE, "-n", NS, "-o", "jsonpath={.spec.replicas}", timeout=30)
    out = out.strip()
    if rc != 0 or not out:
        return None
    return int(out) if out.isdigit() else None


def _pod_ready() -> bool:
    rc, out = kubectl("get", "deploy", RELEASE, "-n", NS, "-o", "jsonpath={.status.readyReplicas}", timeout=30)
    return rc == 0 and out.strip().isdigit() and int(out.strip()) >= 1


def read_truth() -> Truth:
    mode, phase = read_autosre_latch()
    return Truth(mode=mode, phase=phase, replicas=_deploy_replicas(), ready=_pod_ready())


def deployment_exists() -> bool:
    return _deploy_replicas() is not None


def scale(replicas: int) -> None:
    rc, out = kubectl("scale", "deploy", RELEASE, "-n", NS, f"--replicas={replicas}", timeout=60)
    if rc != 0:
        raise click.ClickException(f"failed to scale imagegen to {replicas}: {out[:300]}")


def wait_pod_deleted(timeout: int = 300) -> None:
    """Block until the imagegen pod is fully terminated (GPU released)."""
    kubectl(
        "wait",
        "--for=delete",
        "pod",
        "-n",
        NS,
        "-l",
        SELECTOR,
        f"--timeout={timeout}s",
        timeout=timeout + 30,
    )


def wait_ready(timeout: int = 900) -> bool:
    """Block until the imagegen Deployment rollout completes. The pod's readiness
    probe gates on an HTTP 200 from SwarmUI's port, so a successful rollout means
    SwarmUI is actually answering (no separate HTTP poll needed)."""
    rc, _ = kubectl(
        "rollout",
        "status",
        f"deploy/{RELEASE}",
        "-n",
        NS,
        f"--timeout={timeout}s",
        timeout=timeout + 30,
    )
    return rc == 0


def cluster_ip() -> str | None:
    rc, out = kubectl("get", "svc", RELEASE, "-n", NS, "-o", "jsonpath={.spec.clusterIP}", timeout=30)
    ip = out.strip()
    return ip if rc == 0 and ip else None


def print_access() -> None:
    """Print the SSH-tunnel / port-forward recipe (SwarmUI is ClusterIP-only)."""
    ip = cluster_ip()
    click.secho("SwarmUI is up (ClusterIP only - no LAN port).", fg="green")
    click.echo("Reach it from your workstation via one of:")
    click.echo(f"  kubectl port-forward -n {NS} svc/{RELEASE} {SWARMUI_PORT}:{SWARMUI_PORT}")
    if ip:
        click.echo(f"  ssh -L {SWARMUI_PORT}:{ip}:{SWARMUI_PORT} <gb10>   # then open http://localhost:{SWARMUI_PORT}")
    click.echo(f"Then browse http://localhost:{SWARMUI_PORT}")


# ---------------------------------------------------------------------------
# Flavor swap (comfyui <-> photo)
#
# The imagegen Deployment runs one flavor at a time. `up --flavor` reconciles the
# Deployment onto the requested flavor's image, swapping transactionally (helm
# upgrade with a rollback on any failure) when the deployed image differs or the
# running pod's imageID does not match the flavor's expected build identity.
# ---------------------------------------------------------------------------


@dataclass
class FlavorTarget:
    """The image identity `up --flavor` converges the Deployment onto."""

    repository: str
    tag: str
    expected_image_id: str | None  # config-digest to verify the pod against, or None


def _imagegen_photo_dir() -> Path:
    """Locate images/imagegen-photo/ in the sddc-cli checkout (appliance-first).

    Mirrors `_imagegen_helm_chart_path`: prefer the /data/repos appliance layout,
    then the dev monorepo checkout, then the tree beside this package."""
    from sddc.commands.k3s._repos import _repos_base

    candidates = [
        _repos_base() / "sddc-cli" / "images" / "imagegen-photo",
        Path.home() / "sddcinfo" / "repos" / "sddc-cli" / "images" / "imagegen-photo",
        Path(__file__).resolve().parents[4] / "images" / "imagegen-photo",
    ]
    for cand in candidates:
        if (cand / "context_hash.py").exists():
            return cand
    return candidates[-1]


def photo_source_tag() -> str:
    """Return the photo flavor's source tag (the ``src-<hash>`` part of
    context_hash.py's output), computed over the live build context.

    The tag IS the deploy identity: it changes exactly when a build input does,
    so a rebuild forces a swap even at the same repository."""
    script = _imagegen_photo_dir() / "context_hash.py"
    if not script.exists():
        raise click.ClickException(f"imagegen-photo context_hash.py not found at {script}")
    p = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if p.returncode != 0:
        raise click.ClickException(f"context_hash.py failed: {(p.stderr or p.stdout).strip()[:200]}")
    out = p.stdout.strip()
    return out.rsplit(":", 1)[-1] if ":" in out else out


def photo_identity() -> tuple[str, str] | None:
    """Read images/imagegen-photo/IDENTITY -> (source_tag, config_digest).

    The file is stamped at build time (one line ``<source-tag> <config-digest>``).
    Returns None when it is absent, so the caller can skip pod-imageID
    verification with a warning rather than fail."""
    path = _imagegen_photo_dir() / "IDENTITY"
    if not path.exists():
        return None
    parts = path.read_text().strip().split()
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


def resolve_flavor(flavor: str, expect_image_id: str | None = None) -> FlavorTarget:
    """Resolve a flavor name to the image identity `up` should converge onto.

    comfyui pins the fixed ``gb10`` tag and has no build-identity check. photo
    resolves its source tag from context_hash.py and its expected pod imageID from
    IDENTITY (overridable with ``expect_image_id``); when neither is available the
    id check is skipped with a warning."""
    repository = FLAVORS[flavor]
    if flavor == "comfyui":
        return FlavorTarget(repository, COMFYUI_TAG, expect_image_id)

    tag = photo_source_tag()
    expected = expect_image_id
    if expected is None:
        ident = photo_identity()
        if ident is not None:
            expected = ident[1]
        else:
            click.secho(
                "  NOTE: images/imagegen-photo/IDENTITY absent; skipping pod imageID "
                "verification for the photo flavor.",
                fg="yellow",
            )
    return FlavorTarget(repository, tag, expected)


def _split_image_ref(ref: str) -> tuple[str, str | None]:
    """Split ``repository:tag`` / ``repository@sha256:...`` into (repository, tag).

    A digest-pinned ref has no tag (returns None), which reads as a mismatch
    against a tag-based flavor target and forces a swap."""
    if "@" in ref:
        return ref.split("@", 1)[0], None
    if ":" in ref:
        repo, tag = ref.rsplit(":", 1)
        if "/" not in tag:
            return repo, tag
    return ref, None


def _helm(*args: str, timeout: int = 120) -> tuple[int, str]:
    p = subprocess.run(
        _sudo_if_needed(["helm", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=_env_for_kubeconfig(),
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def deployed_image() -> tuple[str | None, str | None]:
    """Return (repository, tag) for the currently-deployed imagegen image.

    The live Deployment's container image is the ground truth of the last render;
    helm's computed values are the fallback. (None, None) when nothing is
    deployed."""
    rc, out = kubectl(
        "get",
        "deploy",
        RELEASE,
        "-n",
        NS,
        "-o",
        "jsonpath={.spec.template.spec.containers[0].image}",
        timeout=30,
    )
    ref = out.strip()
    if rc == 0 and ref:
        return _split_image_ref(ref)
    rc, out = _helm("get", "values", RELEASE, "-n", NS, "-a", "-o", "json", timeout=60)
    if rc == 0 and out.strip():
        try:
            img = json.loads(out).get("image") or {}
        except json.JSONDecodeError:
            img = {}
        repo = img.get("repository")
        if repo:
            return repo, img.get("tag")
    return None, None


def pod_image_id() -> str | None:
    """Return the running imagegen pod's container imageID (the config digest
    kubelet reports), or None when no pod is present."""
    rc, out = kubectl(
        "get",
        "pod",
        "-n",
        NS,
        "-l",
        SELECTOR,
        "-o",
        "jsonpath={.items[0].status.containerStatuses[0].imageID}",
        timeout=30,
    )
    val = out.strip()
    return val if rc == 0 and val else None


def _sha256_token(value: str | None) -> str | None:
    """Extract the ``sha256:<hex>`` token from an imageID / digest string."""
    if not value:
        return None
    idx = value.find("sha256:")
    return value[idx:] if idx != -1 else None


def image_ids_match(pod_id: str | None, expected: str | None) -> bool:
    """True when the pod imageID and the expected digest carry the same sha256.

    kubelet may report the imageID with a ``<ref>@`` prefix, so both sides are
    normalized to their sha256 token before comparison."""
    a = _sha256_token(pod_id)
    b = _sha256_token(expected)
    return a is not None and b is not None and a == b


def _operator_uid() -> int:
    env = os.environ.get("SDDC_OPERATOR_UID")
    return int(env) if env else os.getuid()


def helm_revision() -> int | None:
    """The imagegen release's current helm revision number, or None."""
    rc, out = _helm("status", RELEASE, "-n", NS, "-o", "json", timeout=60)
    if rc != 0 or not out.strip():
        return None
    try:
        return int(json.loads(out).get("version"))
    except json.JSONDecodeError, TypeError, ValueError:
        return None


def helm_rollback(revision: int, timeout: int = 300) -> tuple[bool, str]:
    """Roll the imagegen release back to ``revision`` (used to undo a failed swap)."""
    rc, out = _helm(
        "rollback",
        RELEASE,
        str(revision),
        "-n",
        NS,
        "--wait",
        "--timeout",
        f"{timeout}s",
        timeout=timeout + 60,
    )
    return rc == 0, out


def helm_set_flavor_image(repository: str, tag: str, replicas: int = 0, timeout: int = 900) -> tuple[bool, str]:
    """helm upgrade the imagegen release onto a flavor image, dormant by default.

    Reuses the operator-uid values `_deploy_imagegen` sets and clears any digest
    pin so the chart renders ``repository:tag``. Leaves the Deployment at
    ``replicas`` (0 by default); the caller scales the pod up after the swap."""
    from sddc.commands.k3s._repos import _imagegen_helm_chart_path

    chart = _imagegen_helm_chart_path()
    uid = _operator_uid()
    rc, out = _helm(
        "upgrade",
        "--install",
        RELEASE,
        str(chart),
        "-n",
        NS,
        "--create-namespace",
        "--set",
        f"image.repository={repository}",
        "--set",
        f"image.tag={tag}",
        "--set",
        "image.digest=",
        "--set",
        f"replicaCount={replicas}",
        "--set",
        f"runAsUser={uid}",
        "--set",
        f"runAsGroup={uid}",
        "--set",
        f"fsGroup={uid}",
        "--wait",
        "--timeout",
        f"{timeout}s",
        timeout=timeout + 60,
    )
    return rc == 0, out
