"""Shared helpers for the ``sddc aigw`` group.

``aigw`` stands up a LiteLLM proxy in front of the local coding vLLM engine so
every request from an external connector is captured and shipped to Langfuse for
observability. It is an operator-only tool, kept separate from the customer
install path (like ``imagegen``).

The CODE here is generic and publish-safe: the deployment manifests live in
``data/k8s/ai-gateway/`` and reference only the fleet's standard vLLM service.
Every environment-specific value (the Langfuse host, its API key pair, and the
internal CA that signs its TLS cert) is sourced at run time from the state repo
and the age credential store, never hard-coded here.

  * Langfuse host + key pair: ``LANGFUSE_HOST`` / ``LANGFUSE_PUBLIC_KEY`` /
    ``LANGFUSE_SECRET_KEY`` from the age store (``creds.get_credential``).
  * Langfuse CA (only needed when it uses an internal cert): a PEM at
    ``<state_root>/provisioning/ai-gateway/langfuse-ca.pem`` (or the path in
    ``LANGFUSE_CA_BUNDLE``). Optional: skipped when Langfuse uses a public cert.

The gateway is keyless (no LiteLLM master key): it fronts a keyless vLLM engine
and must stay a drop-in for existing connectors and dashboard health probes.
vLLM stays ClusterIP-only, so the gateway is still the only LAN entry point.
"""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path

import click

from sddc import creds
from sddc.commands.k3s._core import _sudo_if_needed

NS = "ai-gateway"
APP = "litellm"
SECRET = "litellm-secrets"  # noqa: S105 - k8s Secret resource NAME, not a credential
CONFIG_CM = "litellm-config"
CA_CM = "langfuse-ca"
LAN_PORT = 8010  # host port the gateway is published on (hostPort in deploy.yaml)
CONTAINER_PORT = 4000

# The credential keys the gateway needs from the age store.
LANGFUSE_KEYS = ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")


def data_dir() -> Path:
    """Directory holding the gateway's k8s manifests (config.yaml, deploy.yaml)."""
    # _core.py is at src/sddc/commands/aigw/_core.py; data/ lives under src/sddc/.
    return Path(__file__).resolve().parents[2] / "data" / "k8s" / "ai-gateway"


def kubectl(*args: str, timeout: int = 120, stdin: str | None = None) -> tuple[int, str]:
    """Run kubectl (sudo-wrapped when the operator kubeconfig needs it)."""
    p = subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def required_creds() -> dict[str, str]:
    """Return the Langfuse host + key pair, or raise with what is missing."""
    found = {k: creds.get_credential(k) for k in LANGFUSE_KEYS}
    missing = [k for k, v in found.items() if not v]
    if missing:
        raise click.ClickException(
            "Missing Langfuse credentials: "
            + ", ".join(missing)
            + ".\nAdd them to the age store (./scripts/encrypt-creds.sh) so the gateway "
            "can ship traces. LANGFUSE_HOST is the full URL, e.g. https://host:8443"
        )
    return {k: v for k, v in found.items() if v}


def ca_pem() -> str | None:
    """Return the internal-CA PEM that signs the Langfuse cert, if present.

    Looks at ``LANGFUSE_CA_BUNDLE`` (a path) first, then the state-repo default.
    Returns None when neither exists: the gateway still deploys and works for a
    Langfuse fronted by a publicly trusted cert.
    """
    override = creds.get_credential("LANGFUSE_CA_BUNDLE")
    candidates = []
    if override:
        candidates.append(Path(override))
    try:
        candidates.append(creds.state_root() / "provisioning" / "ai-gateway" / "langfuse-ca.pem")
    except creds.CredsError:
        pass
    for p in candidates:
        if p.is_file():
            return p.read_text()
    return None


def apply_file(path: Path) -> None:
    rc, out = kubectl("apply", "-f", str(path), timeout=120)
    if rc != 0:
        raise click.ClickException(f"kubectl apply {path.name} failed: {out[:400]}")


def apply_stdin(manifest: str, what: str) -> None:
    rc, out = kubectl("apply", "-f", "-", stdin=manifest, timeout=120)
    if rc != 0:
        raise click.ClickException(f"kubectl apply {what} failed: {out[:400]}")


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def apply_secret(values: dict[str, str]) -> None:
    """Apply the litellm Secret from a stdin manifest (values never hit argv)."""
    data = "\n".join(f"  {k}: {_b64(v)}" for k, v in values.items())
    apply_stdin(
        f"apiVersion: v1\nkind: Secret\nmetadata:\n  name: {SECRET}\n  namespace: {NS}\ntype: Opaque\ndata:\n{data}\n",
        "secret",
    )


def apply_configmap_from_file(name: str, filename: str, content: str) -> None:
    rc, out = kubectl(
        "create",
        "configmap",
        name,
        "-n",
        NS,
        f"--from-file={filename}=/dev/stdin",
        "--dry-run=client",
        "-o",
        "yaml",
        stdin=content,
        timeout=60,
    )
    if rc != 0:
        raise click.ClickException(f"render configmap {name} failed: {out[:300]}")
    apply_stdin(out, f"configmap/{name}")


def apply_configmap_from_files(name: str, files: dict[str, str]) -> None:
    """Apply a ConfigMap carrying several named files, rendered from memory.

    Uses binaryData (base64) like apply_secret, so multi-line file contents need
    no YAML escaping and cannot collide on a single /dev/stdin. kubectl decodes
    binaryData back to the named files on mount, so /etc/litellm/<filename> is
    byte-for-byte the input content.
    """
    data = "\n".join(f"  {fn}: {_b64(content)}" for fn, content in files.items())
    apply_stdin(
        f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {name}\n  namespace: {NS}\nbinaryData:\n{data}\n",
        f"configmap/{name}",
    )


def deployment_exists() -> bool:
    rc, _ = kubectl("get", "deploy", APP, "-n", NS, "-o", "name", timeout=30)
    return rc == 0


def pod_ready() -> bool:
    rc, out = kubectl(
        "get",
        "deploy",
        APP,
        "-n",
        NS,
        "-o",
        "jsonpath={.status.readyReplicas}",
        timeout=30,
    )
    return rc == 0 and out.strip().isdigit() and int(out.strip()) >= 1


def wait_rollout(timeout: int = 180) -> bool:
    rc, _ = kubectl("-n", NS, "rollout", "status", f"deploy/{APP}", f"--timeout={timeout}s", timeout=timeout + 30)
    return rc == 0


def lan_ip() -> str:
    """The node's LAN IP, where the gateway's hostPort is reachable."""
    rc, out = kubectl(
        "get",
        "node",
        "-o",
        'jsonpath={.items[0].status.addresses[?(@.type=="InternalIP")].address}',
        timeout=30,
    )
    return out.strip() if rc == 0 and out.strip() else "<node-ip>"
