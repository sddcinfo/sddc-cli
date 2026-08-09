"""Infra deploy commands: cert-manager, Istio, registry, Piraeus."""

import os
import subprocess
import time
from pathlib import Path

import click

from sddc.config import load_cluster_config
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.helm import (
    helm_cmd,
    release_exists,
    repo_add,
    repo_update,
)
from sddc.tools.kubectl import (
    apply_file,
    apply_kustomize,
    apply_stdin,
    create_namespace,
    kubectl_cmd,
    wait_for_pods_ready,
)

from ._core import _render_manifest
from ._group import (
    DATA_DIR,
    _cluster_arg,
    _get_cluster,
    _get_config_dir,
    _kc,
    k8s,
)


@k8s.command(name="deploy-cert-manager")
@click.pass_context
def deploy_cert_manager(ctx):
    """Deploy cert-manager + a self-signed CA ClusterIssuer (sddc-dap-ca).

    Idempotent. Exports the CA cert to ~/.sddc/dap/<cluster>-ca.crt
    (0600) - that file is what Talos `machine.registries` and the
    dap-runner are configured to trust for the in-cluster registry.
    """
    kc = _kc(ctx)
    cluster = _cluster_arg(ctx) or "lab-current"
    click.echo("--- Deploying cert-manager ---")

    repo_add("jetstack", "https://charts.jetstack.io")
    repo_update()

    if release_exists("cert-manager", "cert-manager", kubeconfig=kc):
        click.echo("cert-manager already installed")
    else:
        ok, _, stderr = helm_cmd(
            [
                "upgrade",
                "--install",
                "cert-manager",
                "jetstack/cert-manager",
                "--namespace",
                "cert-manager",
                "--create-namespace",
                "--version",
                "v1.16.2",
                "--set",
                "crds.enabled=true",
            ],
            timeout=300,
            kubeconfig=kc,
        )
        if not ok:
            raise SddcError(f"cert-manager install failed: {stderr.strip()}")

    click.echo("Waiting for cert-manager pods...")
    if not wait_for_pods_ready("cert-manager", timeout=240, kubeconfig=kc):
        click.echo("WARNING: cert-manager pods not all Ready yet")

    # Issuers (idempotent: kubectl apply). cert-manager webhook can lag
    # readiness - retry the apply briefly.
    issuers = DATA_DIR / "cert-manager-issuers.yaml"
    deadline = time.time() + 120
    while True:
        ok, _, stderr = apply_file(issuers, kubeconfig=kc)
        if ok:
            break
        if time.time() > deadline:
            raise SddcError(f"Failed to apply cert-manager issuers: {stderr.strip()}")
        click.echo("  webhook not ready, retrying issuers apply in 10s...")
        time.sleep(10)
    click.echo("cert-manager issuers applied (selfsigned-bootstrap + sddc-dap-ca)")

    # Export the CA cert for Talos / runner trust.
    ca_path = Path.home() / ".sddc" / "dap" / f"{cluster}-ca.crt"
    ca_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.time() + 120
    while time.time() < deadline:
        ok, b64, _ = kubectl_cmd(
            [
                "-n",
                "cert-manager",
                "get",
                "secret",
                "sddc-dap-ca",
                "-o",
                "jsonpath={.data.tls\\.crt}",
            ],
            timeout=10,
            kubeconfig=kc,
        )
        if ok and b64.strip():
            import base64

            ca_path.write_bytes(base64.b64decode(b64))
            os.chmod(ca_path, 0o600)
            click.echo(f"CA cert exported → {ca_path}")
            break
        time.sleep(5)
    else:
        click.echo("WARNING: CA secret not ready; re-run to export the CA cert")

    click.echo("cert-manager deployed")


@k8s.command(name="deploy-istio")
@click.pass_context
def deploy_istio(ctx):
    """Deploy Istio (base + istiod + ingress gateway) for the DAP API path.

    DAP v2.0.0.0 consumes Istio (Gateway/VirtualService/EnvoyFilter) but
    does not bundle istiod - see the plan's empirical decision-point.
    Idempotent via helm upgrade --install.
    """
    kc = _kc(ctx)
    config = load_cluster_config(_get_config_dir(ctx), _get_cluster(ctx))
    istio_ip = config.get("metallb", {}).get("istio_ingress_ip")
    click.echo("--- Deploying Istio ---")

    repo_add("istio", "https://istio-release.storage.googleapis.com/charts")
    repo_update()

    # Pin a CURRENT, repo-available, coherent version across all three
    # charts. (The old 1.24.2 pin resolved a degenerate gateway chart
    # whose values is only `_internal_defaults_do_not_set`, so
    # `--set service.type` was schema-rejected.) The modern istio/gateway
    # chart already defaults the Service to LoadBalancer - no --set
    # needed; the MetalLB IP is pinned via a post-install annotation so
    # it never depends on chart values-schema quirks.
    version = "1.28.6"
    for release, chart in (
        ("istio-base", "istio/base"),
        ("istiod", "istio/istiod"),
        ("istio-ingress", "istio/gateway"),
    ):
        args = [
            "upgrade",
            "--install",
            release,
            chart,
            "--namespace",
            "istio-system",
            "--create-namespace",
            "--version",
            version,
        ]
        click.echo(f"  helm {release} ({version})...")
        ok, _, stderr = helm_cmd(args, timeout=420, kubeconfig=kc)
        if not ok:
            raise SddcError(f"Istio {release} install failed: {stderr.strip()}")
        if release == "istio-base":
            wait_for_pods_ready("istio-system", timeout=60, kubeconfig=kc)

    # Pin the ingress gateway's MetalLB IP so DAP DNS resolves correctly
    # (decoupled from chart values schema).
    if istio_ip:
        kubectl_cmd(
            [
                "-n",
                "istio-system",
                "annotate",
                "svc",
                "istio-ingress",
                f"metallb.universe.tf/loadBalancerIPs={istio_ip}",
                "--overwrite",
            ],
            timeout=15,
            kubeconfig=kc,
        )
        click.echo(f"  istio-ingress pinned to MetalLB {istio_ip}")

    click.echo("Waiting for Istio pods...")
    if not wait_for_pods_ready("istio-system", timeout=300, kubeconfig=kc):
        click.echo("WARNING: Istio pods not all Ready yet")
    click.echo("Istio deployed")


@k8s.command(name="deploy-registry")
@click.pass_context
def deploy_registry(ctx):
    """Deploy the in-cluster bootstrap image registry (Phase 3b).

    cert-manager-issued TLS (sddc-dap-ca), htpasswd auth, Linstor-backed
    PVC, MetalLB LoadBalancer at the cluster's configured registry IP.
    Idempotent. Requires `deploy-cert-manager` first.
    """
    kc = _kc(ctx)
    config = load_cluster_config(_get_config_dir(ctx), _get_cluster(ctx))
    reg_ip = config.get("metallb", {}).get("registry_ip")
    if not reg_ip:
        raise SddcError("cluster-config metallb.registry_ip is unset for this cluster")

    password = get_credential("DAP_REGISTRY_PASSWORD")
    if not password:
        raise SddcError("DAP_REGISTRY_PASSWORD not set - run `sddc creds set DAP_REGISTRY_PASSWORD`")

    click.echo(f"--- Deploying bootstrap registry (LB {reg_ip}) ---")

    # Namespace first (manifest also declares it; create up front so the
    # secret/Certificate can land before the Deployment).
    create_namespace("bootstrap-registry", kubeconfig=kc)

    # htpasswd (bcrypt) secret - registry:2 reads /auth/htpasswd.
    htpasswd_bin = subprocess.run(["which", "htpasswd"], capture_output=True, text=True)
    if htpasswd_bin.returncode != 0:
        raise SddcError("`htpasswd` not found (install apache2-utils) - needed for registry auth")
    hp = subprocess.run(
        ["htpasswd", "-nbB", "dap", password],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if hp.returncode != 0:
        raise SddcError(f"htpasswd failed: {hp.stderr.strip()}")
    # Use --from-file (not --from-literal): the bcrypt line is
    # `dap:$2y$05$...` - '$' and ':' make --from-literal value parsing
    # fragile. Build the secret manifest with --dry-run then apply, and
    # CHECK both steps (the previous unchecked two-step silently produced
    # no secret, leaving the registry pod stuck on a missing mount).
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".htpasswd", delete=False) as tf:
        tf.write(hp.stdout.strip() + "\n")
        hp_path = tf.name
    try:
        ok, secret_yaml, stderr = kubectl_cmd(
            [
                "-n",
                "bootstrap-registry",
                "create",
                "secret",
                "generic",
                "registry-htpasswd",
                f"--from-file=htpasswd={hp_path}",
                "--dry-run=client",
                "-o",
                "yaml",
            ],
            timeout=15,
            kubeconfig=kc,
        )
        if not ok or not secret_yaml.strip():
            raise SddcError(f"registry-htpasswd manifest build failed: {stderr.strip()}")
        ok, _, stderr = apply_stdin(secret_yaml, kubeconfig=kc)
        if not ok:
            raise SddcError(f"registry-htpasswd apply failed: {stderr.strip()}")
    finally:
        os.unlink(hp_path)
    # Verify it actually landed: later steps depend on it.
    ok, _, _ = kubectl_cmd(
        ["-n", "bootstrap-registry", "get", "secret", "registry-htpasswd"],
        timeout=10,
        kubeconfig=kc,
    )
    if not ok:
        raise SddcError("registry-htpasswd secret missing after apply - aborting.")
    click.echo("  registry-htpasswd secret created")

    # TLS cert from the CA ClusterIssuer.
    domain = config.get("cluster", {}).get("domain", "sddc.info")
    cert = (
        "apiVersion: cert-manager.io/v1\n"
        "kind: Certificate\n"
        "metadata:\n"
        "  name: registry-tls\n"
        "  namespace: bootstrap-registry\n"
        "spec:\n"
        "  secretName: registry-tls\n"
        f"  commonName: registry.{domain}\n"
        "  dnsNames:\n"
        f"    - registry.{domain}\n"
        "  issuerRef:\n"
        "    name: sddc-dap-ca\n"
        "    kind: ClusterIssuer\n"
        "    group: cert-manager.io\n"
    )
    ok, _, stderr = apply_stdin(cert, kubeconfig=kc)
    if not ok:
        raise SddcError(f"registry Certificate apply failed: {stderr.strip()}")

    # Deployment + PVC + LoadBalancer Service.
    manifest = (DATA_DIR / "bootstrap-registry-deploy.yaml").read_text()
    manifest = manifest.replace("${REGISTRY_LB_IP}", str(reg_ip))
    ok, _, stderr = apply_stdin(manifest, kubeconfig=kc)
    if not ok:
        raise SddcError(f"registry manifest apply failed: {stderr.strip()}")

    click.echo("Waiting for registry pod...")
    if not wait_for_pods_ready("bootstrap-registry", timeout=240, kubeconfig=kc):
        click.echo("WARNING: registry pod not Ready yet (cert/PVC may still be binding)")
    click.echo(f"Bootstrap registry deployed - registry.{domain} → {reg_ip}")


@k8s.command(name="deploy-piraeus")
@click.pass_context
def deploy_piraeus(ctx):
    """Deploy Piraeus Operator + Linstor CSI for Kubernetes storage."""
    click.echo("--- Deploying Piraeus Storage ---")
    kc = _kc(ctx)

    # Step 1: Create namespace with privileged PSA
    piraeus_ns = DATA_DIR / "piraeus-operator.yml"
    apply_file(piraeus_ns, kubeconfig=kc)
    click.echo("Piraeus namespace created")

    # Step 2: Install Piraeus Operator
    # Pinned to v2.10.5 (released 2026-03-10): bundles LINSTOR 1.33.1,
    # CSI 1.10.6, DRBD 9.3.1. The previous floating ?ref=v2 silently
    # tracked the v2 branch HEAD and risked LinstorSatelliteConfiguration
    # / LinstorCluster schema drift between operator releases. Bump
    # this string after re-validating CRDs.
    click.echo("Installing Piraeus Operator...")
    ok, _, stderr = apply_kustomize(
        "https://github.com/piraeusdatastore/piraeus-operator//config/default?ref=v2.10.5",
        server_side=True,
        timeout=180,
        kubeconfig=kc,
    )
    if not ok:
        raise SddcError(f"Piraeus Operator installation failed: {stderr.strip()}")

    click.echo("Waiting for Piraeus Operator to be ready...")
    if not wait_for_pods_ready("piraeus-datastore", timeout=180, kubeconfig=kc):
        click.echo("WARNING: Piraeus Operator pods not ready")

    time.sleep(10)

    # Step 3: Apply LinstorCluster CR
    click.echo("Applying LinstorCluster CR (external controller)...")
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    linstor_cluster = DATA_DIR / "piraeus-linstor-cluster.yml"
    apply_stdin(_render_manifest(linstor_cluster, config), kubeconfig=kc)

    # Step 4: Apply Talos satellite configuration
    click.echo("Applying Talos satellite configuration...")
    talos_satellite = DATA_DIR / "piraeus-talos-satellite-config.yml"
    if talos_satellite.exists():
        apply_file(talos_satellite, kubeconfig=kc)

    time.sleep(15)

    # Step 5: Create StorageClass with per-cluster placementCount.
    # cluster-config.linstor.replica_count → __LINSTOR_PLACEMENT_COUNT__
    # substitution. Without this, the SC was hard-coded to 2 replicas,
    # which on a cluster whose K8s worker nodes don't have local
    # nvme-pool means EVERY write traverses network + DRBD-sync → slow
    # for big-data PVCs like bootstrap-registry's 200Gi image cache.
    click.echo("Creating default StorageClass (placementCount from cluster-config)...")
    storage_class = DATA_DIR / "storage-class.yml"
    apply_stdin(_render_manifest(storage_class, config), kubeconfig=kc)

    click.echo("Waiting for Linstor satellites to connect in K8s...")
    time.sleep(30)

    # Verify
    click.echo("\nVerification:")
    ok, stdout, _ = kubectl_cmd(["get", "pods", "-n", "piraeus-datastore", "-o", "wide"], timeout=10, kubeconfig=kc)
    if ok:
        click.echo(stdout)

    ok, stdout, _ = kubectl_cmd(["get", "linstorcluster"], timeout=10, kubeconfig=kc)
    if ok:
        click.echo(stdout)

    ok, stdout, _ = kubectl_cmd(["get", "sc"], timeout=10, kubeconfig=kc)
    if ok:
        click.echo(stdout)

    click.echo("Piraeus storage deployment complete")
