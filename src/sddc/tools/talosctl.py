"""talosctl CLI wrapper."""

import json
import shutil
import subprocess
from pathlib import Path

TALOSCTL_PATH = shutil.which("talosctl") or "/usr/local/bin/talosctl"
BUILD_ROOT = Path(__file__).parent.parent.parent.parent / "build"
# Legacy/default (lab-current) paths - NEVER relocated, so the live
# cluster's existing tooling keeps working byte-for-byte.
BUILD_DIR = BUILD_ROOT / "talos-configs"
SECRETS_FILE = BUILD_ROOT / "talos-secrets.yaml"


# --- Per-cluster tooling-config isolation ----------------------------
# A `cluster` of None means "the default/legacy cluster" and resolves to
# the original single-cluster paths above - generating a parallel
# cluster's configs must NEVER overwrite lab-current's talosconfig /
# secrets / kubeconfig. Callers pass None for the default cluster and the
# explicit name for any other.


def cluster_build_dir(cluster: str | None) -> Path:
    """Talos config build dir for a cluster (None → legacy default)."""
    return BUILD_DIR if not cluster else BUILD_DIR / cluster


def cluster_secrets_file(cluster: str | None) -> Path:
    """Talos secrets file for a cluster (None → legacy default)."""
    return SECRETS_FILE if not cluster else BUILD_ROOT / f"{cluster}-talos-secrets.yaml"


def cluster_kubeconfig(cluster: str | None) -> Path:
    """kubeconfig path for a cluster (None → ~/.kube/config, the live one)."""
    if not cluster:
        return Path.home() / ".kube" / "config"
    return Path.home() / ".kube" / f"{cluster}.kubeconfig"


def cluster_talosconfig(cluster: str | None) -> str | None:
    """talosconfig path for a cluster, or None if not yet generated."""
    build_tc = cluster_build_dir(cluster) / "talosconfig"
    if build_tc.exists():
        return str(build_tc)
    if not cluster:
        default = Path.home() / ".talos" / "config"
        if default.exists():
            return str(default)
    return None


def _talosconfig_path():
    """Return the default-cluster talosconfig path (legacy helper)."""
    return cluster_talosconfig(None)


def talosctl_cmd(args, timeout=60, talosconfig=None):
    """Run a talosctl command and return (success, stdout, stderr).

    Args:
        args: List of arguments to talosctl.
        timeout: Command timeout in seconds.
        talosconfig: Optional path to talosconfig file.

    Returns:
        (success, stdout, stderr)
    """
    cmd = [TALOSCTL_PATH]
    # `gen` / `validate` are offline and don't use a talosconfig.
    is_gen = bool(args) and args[0] in ("gen", "validate")
    if not is_gen:
        tc = talosconfig or _talosconfig_path()
        if tc:
            cmd += ["--talosconfig", tc]
    cmd += args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return result.returncode == 0, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return False, "", f"talosctl timed out after {timeout}s"
    except FileNotFoundError:
        return False, "", f"talosctl not found at {TALOSCTL_PATH}"
    except OSError as e:
        # Narrower than bare Exception so KeyboardInterrupt / SystemExit
        # / programmer errors (TypeError) bubble up to surface real bugs.
        return False, "", f"OS error invoking talosctl: {e}"


def talosctl_json(args, timeout=60, talosconfig=None):
    """Run talosctl with JSON output and parse the result."""
    ok, stdout, stderr = talosctl_cmd(args + ["--output", "json"], timeout=timeout, talosconfig=talosconfig)
    if ok and stdout.strip():
        try:
            return ok, json.loads(stdout), stderr
        except json.JSONDecodeError:
            return ok, stdout, stderr
    return ok, stdout, stderr


def gen_secrets(output_file, force=False):
    """Generate Talos cluster secrets."""
    args = ["gen", "secrets", "--output-file", str(output_file)]
    if force:
        args.append("--force")
    return talosctl_cmd(args, timeout=30)


def gen_config(cluster_name, endpoint, output_dir, secrets_file, kubernetes_version=None):
    """Generate base Talos configs.

    kubernetes_version: pin the k8s version (talosctl gen config
    otherwise uses talosctl's built-in default - e.g. talosctl v1.12.x
    defaults to 1.35.0, which is OUT of DAP's supported 1.32-1.34 band).
    Accepts "1.34.3" or "v1.34.3" (the leading v is stripped).
    """
    args = [
        "gen",
        "config",
        cluster_name,
        endpoint,
        "--output-dir",
        str(output_dir),
        "--with-secrets",
        str(secrets_file),
        "--force",
    ]
    if kubernetes_version:
        args += ["--kubernetes-version", str(kubernetes_version).lstrip("v")]
    return talosctl_cmd(args, timeout=30)


def validate_config(config_file, mode="metal", timeout=30):
    """Run `talosctl validate` on a generated machine config.

    `gen`-style: does not need a talosconfig. Used by
    `generate-configs --validate-only` to fail the pinned Talos/k8s
    pair before any VM is created.
    """
    return talosctl_cmd(
        ["validate", "--config", str(config_file), "--mode", mode],
        timeout=timeout,
    )


def apply_config(node_ip, config_file, insecure=False, talosconfig=None):
    """Apply a machine config to a node."""
    args = ["apply-config", "--nodes", node_ip, "--file", str(config_file)]
    if insecure:
        args.append("--insecure")
    return talosctl_cmd(args, timeout=60, talosconfig=talosconfig)


def bootstrap(node_ip, talosconfig=None):
    """Bootstrap Kubernetes on a control plane node."""
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            node_ip,
            "bootstrap",
        ],
        timeout=120,
        talosconfig=talosconfig,
    )


def health(node_ips, endpoint_ips=None, wait_timeout="30s", talosconfig=None):
    """Run talosctl health check.

    The health command only supports a single node, so use the first CP node.
    """
    endpoints = endpoint_ips or node_ips
    first_node = node_ips[0] if isinstance(node_ips, list) else node_ips
    first_endpoint = endpoints[0] if isinstance(endpoints, list) else endpoints
    return talosctl_cmd(
        [
            "--nodes",
            first_node,
            "--endpoints",
            first_endpoint,
            "health",
            "--wait-timeout",
            wait_timeout,
        ],
        timeout=int(wait_timeout.rstrip("s")) + 30,
        talosconfig=talosconfig,
    )


def get_kubeconfig(node_ip, output_path, force=True, talosconfig=None):
    """Retrieve kubeconfig from a control plane node."""
    args = [
        "--nodes",
        node_ip,
        "--endpoints",
        node_ip,
        "kubeconfig",
        "-f",
        str(output_path),
    ]
    if force:
        args.append("--force")
    return talosctl_cmd(args, timeout=30, talosconfig=talosconfig)


def version(node_ip, talosconfig=None):
    """Get Talos version from a node."""
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            node_ip,
            "version",
        ],
        timeout=10,
        talosconfig=talosconfig,
    )


def service(node_ip, service_name=None, talosconfig=None):
    """Get service status on a node."""
    args = ["--nodes", node_ip, "--endpoints", node_ip, "service"]
    if service_name:
        args.append(service_name)
    return talosctl_cmd(args, timeout=10, talosconfig=talosconfig)


def config_merge(talosconfig_path, talosconfig=None):
    """Merge a talosconfig into a config location (default or per-cluster)."""
    args = ["config", "merge", str(talosconfig_path)]
    return talosctl_cmd(args, timeout=10, talosconfig=talosconfig)


def config_endpoint(ips, talosconfig=None):
    """Set talosctl config endpoints (optionally in a per-cluster file)."""
    cmd = [TALOSCTL_PATH]
    if talosconfig:
        cmd += ["--talosconfig", str(talosconfig)]
    cmd += ["config", "endpoint", *ips]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return result.returncode == 0, result.stdout, result.stderr
    except Exception as e:
        return False, "", str(e)


def config_node(ips, talosconfig=None):
    """Set talosctl config nodes (optionally in a per-cluster file)."""
    cmd = [TALOSCTL_PATH]
    if talosconfig:
        cmd += ["--talosconfig", str(talosconfig)]
    cmd += ["config", "node", *ips]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return result.returncode == 0, result.stdout, result.stderr
    except Exception as e:
        return False, "", str(e)


def patch_mc(node_ip, patch, endpoint_ip=None):
    """Patch machine config on a node using JSON6902 patch.

    Args:
        node_ip: Target node IP.
        patch: JSON6902 patch as a list of dicts or a JSON string.
        endpoint_ip: Endpoint IP (defaults to node_ip).
    """
    ep = endpoint_ip or node_ip
    if isinstance(patch, (list, dict)):
        patch_str = json.dumps(patch)
    else:
        patch_str = patch
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            ep,
            "patch",
            "mc",
            "--patch",
            patch_str,
        ],
        timeout=30,
    )


def reboot(node_ip, endpoint_ip=None, wait=False):
    """Reboot a Talos node.

    Args:
        node_ip: Target node IP.
        endpoint_ip: Endpoint IP (defaults to node_ip).
        wait: If True, wait for the node to come back (may timeout).
    """
    ep = endpoint_ip or node_ip
    args = ["--nodes", node_ip, "--endpoints", ep, "reboot"]
    if wait:
        args.append("--wait")
    # Use longer timeout since reboot takes time
    return talosctl_cmd(args, timeout=300 if wait else 30)


def etcd_snapshot(node_ip, out_path, endpoint_ip=None, timeout=300):
    """Take an etcd snapshot of a control-plane node.

    Wraps ``talosctl -n <ip> etcd snapshot <path>``. Used by the DAP
    pre-build safety snapshot so a parallel-cluster cutover is
    reversible.

    Returns:
        (success, stdout, stderr)
    """
    ep = endpoint_ip or node_ip
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            ep,
            "etcd",
            "snapshot",
            str(out_path),
        ],
        timeout=timeout,
    )


def etcd_members(node_ip, endpoint_ip=None):
    """List etcd cluster members.

    Returns:
        (success, stdout, stderr) - stdout contains member list.
    """
    ep = endpoint_ip or node_ip
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            ep,
            "etcd",
            "members",
        ],
        timeout=10,
    )


def image_list(node_ip, endpoint_ip=None, namespace=None):
    """List container images on a node.

    Args:
        node_ip: Target node IP.
        endpoint_ip: Endpoint IP (defaults to node_ip).
        namespace: Optional ``system`` or ``cri`` (Talos 1.13+ split).

    Returns:
        (success, stdout, stderr) - stdout contains image list.
    """
    ep = endpoint_ip or node_ip
    args = [
        "--nodes",
        node_ip,
        "--endpoints",
        ep,
        "image",
        "list",
    ]
    if namespace:
        args += ["--namespace", namespace]
    return talosctl_cmd(args, timeout=15)


def image_pull(node_ip, image_ref, endpoint_ip=None, namespace="system", timeout=600):
    """Pull a container image into a node's content store (Talos 1.13+).

    The new node-side image API replaces the old "ensure the registry
    mirror has it before kubelet wants it" workflow: images go straight
    into ``/var/lib/containers`` on the node, no registry round-trip
    required at runtime.

    Args:
        node_ip: Target node IP.
        image_ref: Image reference, e.g.
            ``ghcr.io/siderolabs/drbd@sha256:…`` or ``docker.io/library/redis:8.2.3-alpine``.
        endpoint_ip: Endpoint IP (defaults to node_ip).
        namespace: ``system`` for Talos's own components, ``cri`` for
            Kubernetes workload images. Default ``system``.
        timeout: Pull timeout in seconds.

    Returns:
        (success, stdout, stderr)
    """
    ep = endpoint_ip or node_ip
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            ep,
            "image",
            "pull",
            "--namespace",
            namespace,
            image_ref,
        ],
        timeout=timeout,
    )


def image_import(node_ip, tarball_path, endpoint_ip=None, namespace="system", timeout=600):
    """Import a tarball of pre-pulled images into a node's content store.

    Used by the airgap path: bundle generated on the mgmt host with
    ``talosctl images talos-bundle`` is shipped to each node and
    imported here without any registry round-trip.

    Args:
        node_ip: Target node IP.
        tarball_path: Path to a docker-format tar.
        endpoint_ip: Endpoint IP (defaults to node_ip).
        namespace: ``system`` or ``cri``.
        timeout: Import timeout in seconds.

    Returns:
        (success, stdout, stderr)
    """
    ep = endpoint_ip or node_ip
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            ep,
            "image",
            "import",
            "--namespace",
            namespace,
            str(tarball_path),
        ],
        timeout=timeout,
    )


def images_talos_bundle(out_path, *, extensions=None, overlays=None, version=None, timeout=600):
    """Run ``talosctl images talos-bundle`` to produce an offline image bundle.

    Talos 1.13's bundle generator can run *fully offline* when --extensions
    and --overlays are explicitly set: the tool then does not reach out to
    container registries during bundle generation. We make the flags
    explicit-required so callers commit to a documented schematic.

    Args:
        out_path: Output bundle path (.tar.gz).
        extensions: list[str] of extension image refs (DRBD etc.) to include,
            or False to skip extensions entirely.
        overlays: list[str] of overlay image refs, or False to skip.
        version: Talos version override (default: talosctl's own version).
        timeout: Bundle generation timeout.

    Returns:
        (success, stdout, stderr)
    """
    args = ["images", "talos-bundle", "--output", str(out_path)]
    if version:
        args += ["--talos-version", version]
    if extensions is False:
        args += ["--extensions=false"]
    elif extensions:
        for ext in extensions:
            args += ["--extension", ext]
    if overlays is False:
        args += ["--overlays=false"]
    elif overlays:
        for ov in overlays:
            args += ["--overlay", ov]
    return talosctl_cmd(args, timeout=timeout)


def get_resource(node_ip, resource_type, endpoint_ip=None):
    """Get a Talos resource (e.g., TimeStatus, EtcdMembers).

    Returns:
        (success, stdout, stderr)
    """
    ep = endpoint_ip or node_ip
    return talosctl_cmd(
        [
            "--nodes",
            node_ip,
            "--endpoints",
            ep,
            "get",
            resource_type,
        ],
        timeout=10,
    )
