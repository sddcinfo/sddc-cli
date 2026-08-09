"""Offline wheelhouse builders for `sddc gb10 serve`.

Split out of ``gb10_serve.py`` to keep that module under the 1000-line hard
limit. Dependency order: ``common ← wheels ← serve`` (imports only from
``gb10_serve_common`` / ``gb10_serve_manifest``, never from ``gb10_serve``).

Wheels are built NATIVELY on this host because the provisioning host and the
target are both DGX OS 7 / aarch64 / python 3.14, so a wheel built here installs
cleanly on the target offline.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import click

from sddc.commands.gb10_serve_common import _find_repo
from sddc.commands.gb10_serve_manifest import write_manifest_fields
from sddc.output import SddcError


def _project_dist_name(repo_root: Path) -> str:
    """Read [project.name] from pyproject.toml - directory basename != dist name.

    repos/auto-sre/pyproject.toml declares name = "autosre" (no hyphen), so the
    wheel is autosre-*.whl, not auto_sre-*.
    """
    import tomllib

    with (repo_root / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]["name"]


def _pip_download(args: list[str], dest: Path, timeout: int = 900) -> None:
    cmd = [sys.executable, "-m", "pip", "download", *args, "-d", str(dest)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise SddcError(f"pip download failed:\n  $ {' '.join(cmd)}\n{result.stderr[-400:]}")


def _pip_wheel(args: list[str], dest: Path, timeout: int = 1800) -> None:
    """`pip wheel` into dest - builds wheels NATIVELY on this host.

    The provisioning host and the target are both DGX OS 7 / aarch64 / python
    3.14, so a natively-built wheel installs cleanly on the target. Unlike
    `pip download --only-binary=:all:`, this also produces wheels for sdist-only
    deps (e.g. evdev, which publishes no wheels) and C-extensions, so an offline
    wheelhouse built here is complete.
    """
    cmd = [sys.executable, "-m", "pip", "wheel", *args, "-w", str(dest)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise SddcError(f"pip wheel failed:\n  $ {' '.join(cmd)}\n{result.stderr[-400:]}")


def _build_repo_wheel(repo_root: Path, wheelhouse: Path, target_py: str) -> tuple[str, str]:
    """Build a wheel for a local repo + stage its build backends. Returns (dist, filename)."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    # Build-backend wheels (hatchling + transitive) so the target never fetches.
    _pip_download(
        [
            "--platform",
            "any",
            "--python-version",
            target_py,
            "--only-binary=:all:",
            "hatchling",
            "pluggy",
            "pathspec",
            "editables",
            "packaging",
            "trove-classifiers",
        ],
        wheelhouse,
    )
    # Build the repo's own wheel on this host. Build isolation auto-provisions
    # the hatchling backend (the mise base python doesn't have it importable);
    # host == target (DGX OS 7 aarch64 py3.14) so the wheel is platform-correct.
    _pip_wheel(["--no-deps", str(repo_root)], wheelhouse, timeout=600)
    dist = _project_dist_name(repo_root)
    glob = f"{dist.replace('-', '_')}-*.whl"
    candidates = sorted(wheelhouse.glob(glob))
    if not candidates:
        raise SddcError(f"wheel build for {repo_root.name} (dist={dist}) produced no {glob} in {wheelhouse}")
    return dist, candidates[-1].name


def _stage_repo_wheels(data_path: Path, target_py: str) -> dict[str, str]:
    """Build meeting-scribe + autosre wheels + their lockfile deps. Returns name→filename."""
    wheelhouse = data_path / "wheels"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    wheels: dict[str, str] = {}
    for repo_name, aliases in (("meetingscribe", ()), ("autosre", ("auto-sre",))):
        repo = _find_repo(repo_name, dir_aliases=aliases)
        click.echo(f"  Building {repo_name} lockfile deps natively (python {target_py}, aarch64) ...")
        lock = repo / "requirements.lock"
        if lock.exists():
            _pip_wheel(["-r", str(lock)], wheelhouse)
        else:
            # No lockfile (autosre pins its deps in pyproject) - build the repo's
            # full runtime closure so the target can install the wheel WITH deps
            # offline (the onboard consumer skips --no-deps for lockless repos).
            _pip_wheel([str(repo)], wheelhouse)
        click.echo(f"  Building {repo_name} wheel ...")
        _dist, filename = _build_repo_wheel(repo, wheelhouse, target_py)
        wheels[repo_name] = filename
    write_manifest_fields(data_path, {"wheels": wheels})
    return wheels


def build_cli_wheelhouse(data_path: Path, target_py: str) -> Path:
    """Stage sddc-cli + all build/runtime deps as an offline wheelhouse.

    No prebuilt venv (venvs aren't relocatable and can't target another python).
    The fresh GB10 builds its own venv against its own python from these wheels.
    """
    src = _find_repo("sddc-cli")
    out_dir = data_path / "repos" / "sddc-cli-bundle"
    wheels = out_dir / "wheels"
    wheels.mkdir(parents=True, exist_ok=True)

    click.echo(f"  Building sddc-cli wheel + deps natively (python {target_py}, aarch64) ...")
    # sddc-cli + ALL runtime deps, built natively (host == target: DGX OS 7
    # aarch64 py3.14). One `pip wheel <src>` resolves and builds the package and
    # its full dependency tree - including any sdist-only/C-ext deps.
    _pip_wheel([str(src)], wheels)
    # Also fetch build backends: forward-compat for sdist-only deps.
    _pip_download(
        [
            "--platform",
            "any",
            "--python-version",
            target_py,
            "--only-binary=:all:",
            "hatchling",
            "pluggy",
            "pathspec",
            "editables",
            "packaging",
            "trove-classifiers",
            "pip",
            "setuptools",
            "wheel",
        ],
        wheels,
    )
    manifest_sha = _manifest_sha(wheels)
    (out_dir / "MANIFEST.sha256").write_text(manifest_sha + "\n")
    write_manifest_fields(
        data_path,
        {"sddc_cli_bundle": {"dir": str(out_dir.relative_to(data_path)), "manifest_sha256": manifest_sha}},
    )
    click.secho("  sddc-cli wheelhouse staged.", fg="green")
    return out_dir


def _manifest_sha(wheels_dir: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    for whl in sorted(wheels_dir.glob("*.whl")):
        h.update(whl.name.encode())
        h.update(str(whl.stat().st_size).encode())
    return h.hexdigest()
