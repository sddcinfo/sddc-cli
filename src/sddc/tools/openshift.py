"""OKD/OpenShift CLI wrappers - `oc`, `oc adm`, `openshift-install`.

Mirrors the (ok, stdout, stderr) contract of ``sddc.tools.kubectl`` /
``sddc.tools.helm``. ``oc`` is a kubectl superset, but OKD objects
(``clusteroperators``, ``oc adm certificate approve``, ``oc debug node``,
``oc adm release extract``) need a real ``oc`` binary - so the
``sddc okd`` flow bootstraps a pinned ``oc`` into ``~/.sddc/okd/bin``
and resolves every binary from there first.

Nothing here ever resolves a "latest" tag: image-digest resolution turns
a pinned tag into an immutable ``repo@sha256:...`` and refuses anything
it cannot pin.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

from sddc.net import resumable_download

# Bootstrapped-binary home (same private root as the rest of `sddc okd`).
OKD_BIN_DIR = Path.home() / ".sddc" / "okd" / "bin"


def _resolve(binary: str) -> str:
    """Prefer the pinned bootstrapped binary, then PATH."""
    local = OKD_BIN_DIR / binary
    if local.exists() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which(binary) or str(local)


def _env_for(kubeconfig):
    """Subprocess env with KUBECONFIG overridden (None → ambient)."""
    if not kubeconfig:
        return None
    return {**os.environ, "KUBECONFIG": str(kubeconfig)}


def oc_cmd(args, timeout=120, input_data=None, kubeconfig=None):
    """Run an ``oc`` command. Returns (success, stdout, stderr)."""
    cmd = [_resolve("oc")] + list(args)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_data,
            env=_env_for(kubeconfig),
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"oc timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", "oc not found - run `sddc okd bootstrap-tools` first"
    except Exception as e:
        return False, "", str(e)


def oc_json(args, timeout=120, kubeconfig=None):
    """Run ``oc ... -o json`` and parse the result."""
    import json

    ok, stdout, stderr = oc_cmd([*args, "-o", "json"], timeout=timeout, kubeconfig=kubeconfig)
    if ok and stdout.strip():
        try:
            return ok, json.loads(stdout), stderr
        except json.JSONDecodeError:
            return ok, stdout, stderr
    return ok, stdout, stderr


def oc_adm(args, timeout=300, kubeconfig=None, input_data=None):
    """Run ``oc adm ...``."""
    return oc_cmd(["adm", *args], timeout=timeout, kubeconfig=kubeconfig, input_data=input_data)


def openshift_install_cmd(args, timeout=3600, cwd=None, extra_env=None):
    """Run ``openshift-install ...``. Returns (success, stdout, stderr)."""
    env = {**os.environ}
    if extra_env:
        env.update(extra_env)
    cmd = [_resolve("openshift-install")] + list(args)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
            env=env,
        )
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"openshift-install timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", "openshift-install not found - run `sddc okd bootstrap-tools` first"
    except Exception as e:
        return False, "", str(e)


# ---------------------------------------------------------------------------
# Tool bootstrap (the oc chicken-and-egg: pinned client tarball first,
# then extract the matching installer from the pinned release digest)
# ---------------------------------------------------------------------------


def _sha256_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def download_client_tarball(url: str, dest_dir: Path, expected_sha256: str = "") -> tuple[bool, str]:
    """Download the OKD client tarball and extract oc/kubectl into dest_dir.

    Returns (ok, detail). When ``expected_sha256`` is set it is a HARD
    gate (a mismatch is a hard failure, never a warning).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    tarball = dest_dir / "openshift-client.tar.gz"
    # Resumable + retrying: the OKD client tarball is large (hundreds of MB), so a
    # plain single-shot read never finishes on a flaky link. When a digest is
    # pinned it is a hard gate inside resumable_download (mismatch deletes + fails).
    ok, detail = resumable_download(
        url,
        tarball,
        label="OKD client",
        sha256=(expected_sha256.lower() or None) if expected_sha256 else None,
        max_time=600,
    )
    if not ok:
        return False, detail

    actual = _sha256_file(tarball)
    if not expected_sha256:
        # No pin in the matrix yet - surface the digest so it can be
        # reviewed-and-committed, but do not silently trust it.
        tarball.unlink(missing_ok=True)
        return False, (
            f"no client_sha256 pinned in okd-matrix.json; downloaded artifact sha256={actual} "
            "- add this to the matrix row and re-run"
        )

    try:
        with tarfile.open(tarball, "r:gz") as tf:
            for member in tf.getmembers():
                base = os.path.basename(member.name)
                if base in ("oc", "kubectl") and member.isfile():
                    member.name = base
                    tf.extract(member, dest_dir, filter="data")
                    os.chmod(dest_dir / base, 0o755)
    except Exception as e:
        return False, f"extract failed: {e}"
    finally:
        tarball.unlink(missing_ok=True)

    if not (dest_dir / "oc").exists():
        return False, "tarball did not contain an `oc` binary"
    return True, f"oc/kubectl pinned (sha256={actual})"


def resolve_image_digest(ref: str, timeout: int = 120) -> tuple[bool, str]:
    """Resolve an image tag/ref to an immutable ``repo@sha256:...``.

    Uses ``skopeo`` then ``crane`` - whichever is on PATH. Already-pinned
    refs (containing ``@sha256:``) pass straight through. Refuses (returns
    ok=False) anything it cannot pin so the caller can hard-fail rather
    than ship a mutable tag.
    """
    if "@sha256:" in ref:
        return True, ref
    repo = ref.split("@", 1)[0].split(":", 1)[0]

    skopeo = shutil.which("skopeo")
    if skopeo:
        try:
            r = subprocess.run(
                [skopeo, "inspect", "--format", "{{.Digest}}", f"docker://{ref}"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            digest = r.stdout.strip()
            if r.returncode == 0 and digest.startswith("sha256:"):
                return True, f"{repo}@{digest}"
        except subprocess.TimeoutExpired, OSError:
            pass

    crane = shutil.which("crane")
    if crane:
        try:
            r = subprocess.run(
                [crane, "digest", ref],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            digest = r.stdout.strip()
            if r.returncode == 0 and digest.startswith("sha256:"):
                return True, f"{repo}@{digest}"
        except subprocess.TimeoutExpired, OSError:
            pass

    return False, f"cannot resolve {ref} to a digest (need skopeo or crane on PATH + registry reachable)"


def extract_installer(release_ref: str, dest_dir: Path, timeout: int = 1200) -> tuple[bool, str]:
    """`oc adm release extract --command=openshift-install` (digest-pinned).

    ``release_ref`` MUST be digest-pinned (``...@sha256:...``); a mutable
    tag is rejected so the installer always matches the exact payload.
    """
    if "@sha256:" not in release_ref:
        return False, f"release ref {release_ref} is not digest-pinned - refusing (installer⇄payload must match)"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ok, out, err = oc_adm(
        [
            "release",
            "extract",
            "--command=openshift-install",
            f"--to={dest_dir}",
            release_ref,
        ],
        timeout=timeout,
    )
    if not ok:
        return False, (err or out).strip()[:400]
    inst = dest_dir / "openshift-install"
    if inst.exists():
        os.chmod(inst, 0o755)
        return True, f"openshift-install extracted from {release_ref}"
    return False, "release extract reported success but no openshift-install binary present"
