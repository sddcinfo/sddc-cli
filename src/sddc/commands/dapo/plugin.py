"""sddc dapo plugin build - cross-arch wagon build via the dap-runner VM.

Upload / list / delete live in the public dapcli (``dap plugin upload`` etc.).
This wrapper exists only because the sddcinfo lab builds wagons inside the
dap-runner Incus VM rather than directly with Docker on the operator's box.

For any non-sddcinfo deployment, use ``dap plugin build`` directly.
"""

from __future__ import annotations

import base64
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

import click

from sddc.output import SddcError

DAP_RUNNER_NAME = "dap-runner"
DAP_RUNNER_SSH_TARGET = "sysadmin@10.10.1.1"  # publish-lint:allow (internal)
DAP_BUILD_IMAGE = "quay.io/pypa/manylinux2014_x86_64"
DAP_BUILD_PYTHON = "/opt/python/cp311-cp311/bin/python"
DAP_BUILD_PIP = "/opt/python/cp311-cp311/bin/pip"
DAP_BUILD_PINS = "wagon[dist]==1.0.3 build==1.5.0 setuptools==80.9.0 click>=8"


def _ssh_exec(
    remote_cmd: str, *, timeout: int = 300, input_data: bytes | None = None, capture_stdout_to: Path | None = None
) -> tuple[bool, str, str]:
    """Run ``remote_cmd`` on the mgmt SSH driver via the autosre wrapper."""
    cmd = ["autosre", "ssh", "exec", "--timeout", str(timeout), DAP_RUNNER_SSH_TARGET, "--", "bash", "-lc", remote_cmd]
    stdout = subprocess.PIPE if capture_stdout_to is None else open(capture_stdout_to, "wb")
    try:
        proc = subprocess.run(
            cmd,
            input=input_data,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=timeout + 30,
        )
    finally:
        if capture_stdout_to is not None and stdout is not None and hasattr(stdout, "close"):
            stdout.close()
    if capture_stdout_to is not None:
        return proc.returncode == 0, "", proc.stderr.decode("utf-8", errors="replace")
    return (
        proc.returncode == 0,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _tar_source(source_dir: Path) -> Path:
    """Tar the plugin source, excluding build/VCS noise."""
    if not source_dir.is_dir():
        raise SddcError(f"plugin source dir {source_dir} does not exist")
    tmp = tempfile.NamedTemporaryFile(prefix="dap-plugin-", suffix=".tar.gz", delete=False)
    tmp.close()
    excludes = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build", ".mypy_cache"}

    def _filter(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        parts = Path(info.name).parts
        if any(p in excludes for p in parts):
            return None
        if info.name.endswith("/bin/govc") or info.name.endswith("bin/govc"):
            return None
        return info

    with tarfile.open(tmp.name, "w:gz") as tf:
        tf.add(source_dir, arcname=source_dir.name, filter=_filter)
    return Path(tmp.name)


def _build_remote_script(
    plugin_dir_name: str, stage_tag: str, python_version: str = "311", platform: str = "manylinux2014_x86_64"
) -> str:
    tar_path = f"/tmp/dap-plugin-src-{stage_tag}.tar.gz"
    build_root = f"/root/dap-plugin-build-{stage_tag}"
    plugin_dir = f"{build_root}/{plugin_dir_name}"
    wagon_invoke = (
        f"{DAP_BUILD_PYTHON} -m wagon create . "
        f"--output-directory dist/ --format tar.gz "
        f"--pyver {python_version} --supported-platform {platform} "
        f"--add-file plugin.yaml --validate --force"
    )
    return f"""
set -euo pipefail
mkdir -p "$(dirname {tar_path})"
cat > {tar_path}
incus file push {tar_path} {DAP_RUNNER_NAME}{tar_path}
incus exec {DAP_RUNNER_NAME} -- bash -lc '
    set -euo pipefail
    mkdir -p {build_root}
    tar -xzf {tar_path} -C {build_root}
    cd {plugin_dir}
    if [ -f scripts/fetch_govc.py ]; then
        docker run --rm -v {plugin_dir}:/work -w /work \\
            {DAP_BUILD_IMAGE} {DAP_BUILD_PYTHON} scripts/fetch_govc.py
    fi
    docker run --rm -v {plugin_dir}:/work -w /work \\
        {DAP_BUILD_IMAGE} bash -c "{DAP_BUILD_PIP} install --quiet --root-user-action=ignore {DAP_BUILD_PINS} && {wagon_invoke}"
'
rm -f {tar_path}
incus exec {DAP_RUNNER_NAME} -- ls {plugin_dir}/dist
""".strip()


def _ship_artifact(stage_tag: str, plugin_dir_name: str, file_name: str, local_dest: Path) -> None:
    """Pull a built artifact from the per-invocation build dir in dap-runner."""
    b64_path = local_dest.with_suffix(local_dest.suffix + ".b64")
    remote = f"/root/dap-plugin-build-{stage_tag}/{plugin_dir_name}/dist/{file_name}"
    ok, _, err = _ssh_exec(
        f"incus exec {DAP_RUNNER_NAME} -- base64 -w0 {remote}",
        timeout=300,
        capture_stdout_to=b64_path,
    )
    if not ok:
        raise SddcError(f"could not pull {remote}: {err.strip() or '<no stderr>'}")
    data = base64.b64decode(b64_path.read_bytes())
    local_dest.write_bytes(data)
    b64_path.unlink(missing_ok=True)


def _cleanup_runner_stage(stage_tag: str) -> None:
    _ssh_exec(
        f"incus exec {DAP_RUNNER_NAME} -- bash -lc "
        f'"rm -rf /root/dap-plugin-build-{stage_tag} '
        f'/tmp/dap-plugin-src-{stage_tag}.tar.gz"',
        timeout=60,
    )


def register(dapo_group: click.Group) -> None:
    @dapo_group.group()
    def plugin() -> None:
        """Cross-arch wagon build via the dap-runner Incus VM."""

    @plugin.command("build")
    @click.argument("source_dir", type=click.Path(exists=True, file_okay=False, resolve_path=True))
    @click.option(
        "--output-dir",
        "output_dir",
        default=None,
        type=click.Path(file_okay=False, resolve_path=True),
        help="Where to write the built wagon (default: <source_dir>/dist).",
    )
    @click.option("--timeout", default=900, show_default=True, help="Total timeout (seconds) for the remote build.")
    @click.option(
        "--keep-stage/--cleanup-stage",
        default=False,
        help="Leave the per-build stage dir on the runner for inspection.",
    )
    def build(source_dir: str, output_dir: str | None, timeout: int, keep_stage: bool) -> None:
        """Build a wagon (.wgn) on the amd64 dap-runner VM and pull it back."""
        src = Path(source_dir)
        dst_dir = Path(output_dir) if output_dir else src / "dist"
        dst_dir.mkdir(parents=True, exist_ok=True)
        stage_tag = uuid.uuid4().hex[:10]

        click.echo(f"tarring plugin source from {src} (stage={stage_tag}) ...")
        tar = _tar_source(src)
        try:
            click.echo(f"shipping {tar.name} -> mgmt -> {DAP_RUNNER_NAME} ...")
            ok, out, err = _ssh_exec(
                _build_remote_script(src.name, stage_tag),
                input_data=tar.read_bytes(),
                timeout=timeout,
            )
        finally:
            tar.unlink(missing_ok=True)
        if not ok:
            _cleanup_runner_stage(stage_tag)
            raise SddcError(f"remote wagon build failed:\nSTDOUT:\n{out[-2000:]}\nSTDERR:\n{err[-2000:]}")
        for line in out.strip().splitlines()[-10:]:
            click.echo(f"  {line}")

        wagon_names = [
            ln.strip()
            for ln in out.strip().splitlines()
            if ln.strip().endswith(".wgn") and "/" not in ln.strip() and " " not in ln.strip()
        ]
        if not wagon_names:
            _cleanup_runner_stage(stage_tag)
            raise SddcError(f"no .wgn file produced; output was:\n{out}\n{err}")
        wagon_name = wagon_names[0]
        local_wagon = dst_dir / wagon_name
        click.echo(f"pulling {wagon_name} -> {local_wagon} ...")
        _ship_artifact(stage_tag, src.name, wagon_name, local_wagon)
        local_yaml = dst_dir / "plugin.yaml"
        try:
            _ship_artifact(stage_tag, src.name, "plugin.yaml", local_yaml)
        except SddcError:
            click.echo("(plugin.yaml not in dist; skipping pull)", err=True)
        if not keep_stage:
            _cleanup_runner_stage(stage_tag)
        click.echo(f"wagon built: {local_wagon} ({local_wagon.stat().st_size:,} bytes)")
        click.echo(f"\nUpload with:\n  dap plugin upload {local_wagon}")
