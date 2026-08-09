"""Core platform deploy commands: CNI, MetalLB, ArgoCD, Ingress."""

import subprocess
import time

import click

from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.helm import (
    helm_cmd,
    release_exists,
    repo_add,
    repo_update,
)
from sddc.tools.kubectl import (
    apply_file,
    apply_stdin,
    create_namespace,
    kubectl_cmd,
    rollout_restart,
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


@k8s.command(name="deploy-cni")
@click.pass_context
def deploy_cni(ctx):
    """Deploy Cilium CNI (must be first -- nodes need CNI to become Ready)."""
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    k8s_vip = config["kubernetes"]["vip"]
    k8s_port = config["kubernetes"]["api_port"]
    kc = _kc(ctx)

    click.echo("--- Deploying Cilium CNI ---")

    repo_add("cilium", "https://helm.cilium.io/")
    repo_update()

    if release_exists("cilium", "kube-system", kubeconfig=kc):
        click.echo("Cilium already installed")
        return

    # k8sServiceHost/Port are required when kubeProxyReplacement=true because
    # kube-proxy is disabled and Cilium can't reach the K8s API via the cluster
    # service IP (10.96.0.1) during initial bootstrap. Must use the actual VIP.
    ok, _, stderr = helm_cmd(
        [
            "install",
            "cilium",
            "cilium/cilium",
            "--version",
            "1.17.3",
            "--namespace",
            "kube-system",
            "--set",
            "ipam.mode=kubernetes",
            "--set",
            "kubeProxyReplacement=true",
            "--set",
            f"k8sServiceHost={k8s_vip}",
            "--set",
            f"k8sServicePort={k8s_port}",
            "--set",
            "securityContext.capabilities.ciliumAgent={CHOWN,KILL,NET_ADMIN,NET_RAW,IPC_LOCK,SYS_ADMIN,SYS_RESOURCE,DAC_OVERRIDE,FOWNER,SETGID,SETUID}",
            "--set",
            "securityContext.capabilities.cleanCiliumState={NET_ADMIN,SYS_ADMIN,SYS_RESOURCE}",
            "--set",
            "cgroup.autoMount.enabled=false",
            "--set",
            "cgroup.hostRoot=/sys/fs/cgroup",
            "--set",
            "hubble.enabled=true",
            "--set",
            "hubble.relay.enabled=true",
        ],
        timeout=300,
        kubeconfig=kc,
    )

    if not ok:
        raise SddcError(f"Cilium installation failed: {stderr.strip()}")

    click.echo("Waiting for Cilium pods...")
    if wait_for_pods_ready("kube-system", timeout=300, kubeconfig=kc):
        click.echo("Cilium deployed")
    else:
        click.echo("WARNING: Cilium pods not all ready yet")

    click.echo("Waiting for nodes to become Ready...")
    time.sleep(30)
    ok, stdout, _ = kubectl_cmd(["get", "nodes"], timeout=10, kubeconfig=kc)
    if ok:
        click.echo(stdout)


@k8s.command(name="deploy-metallb")
@click.pass_context
def deploy_metallb(ctx):
    """Deploy MetalLB load balancer."""
    click.echo("--- Deploying MetalLB ---")
    kc = _kc(ctx)

    repo_add("metallb", "https://metallb.github.io/metallb")
    repo_update()

    if not release_exists("metallb", "metallb-system", kubeconfig=kc):
        ok, _, stderr = helm_cmd(
            [
                "install",
                "metallb",
                "metallb/metallb",
                "--namespace",
                "metallb-system",
                "--create-namespace",
            ],
            timeout=180,
            kubeconfig=kc,
        )
        if not ok:
            raise SddcError(f"MetalLB installation failed: {stderr.strip()}")
    else:
        click.echo("MetalLB already installed")

    # MetalLB speaker needs NET_ADMIN, SYS_ADMIN, hostNetwork which violates baseline PSA.
    # Label the namespace as privileged so speaker DaemonSet pods can schedule.
    kubectl_cmd(
        [
            "label",
            "namespace",
            "metallb-system",
            "pod-security.kubernetes.io/enforce=privileged",
            "pod-security.kubernetes.io/audit=privileged",
            "pod-security.kubernetes.io/warn=privileged",
            "--overwrite",
        ],
        kubeconfig=kc,
    )

    click.echo("Waiting for MetalLB pods...")
    if wait_for_pods_ready("metallb-system", timeout=120, kubeconfig=kc):
        click.echo("MetalLB pods ready")

    time.sleep(10)

    # Apply IP pool and L2 advertisement (rendered from config)
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    ip_pool = DATA_DIR / "metallb-ip-pool.yml"
    ok, _, stderr = apply_stdin(_render_manifest(ip_pool, config), kubeconfig=kc)
    if ok:
        click.echo("MetalLB IP pool applied")
    else:
        click.echo(f"WARNING: Failed to apply IP pool: {stderr.strip()}")

    click.echo("MetalLB deployed")


@k8s.command(name="deploy-argocd")
@click.pass_context
def deploy_argocd(ctx):
    """Deploy ArgoCD GitOps controller."""
    click.echo("--- Deploying ArgoCD ---")

    create_namespace("argocd")

    # ArgoCD v3.x CRDs exceed client-side apply annotation limits, need --server-side.
    # Also, public.ecr.aws redis image is unreachable from Japan -- download manifest
    # and replace with Docker Hub redis before applying.
    click.echo("Downloading ArgoCD manifest...")
    result = subprocess.run(
        ["curl", "-sL", "https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise SddcError("Failed to download ArgoCD manifest")

    # Replace unreachable ECR redis with Docker Hub
    manifest = result.stdout.replace("public.ecr.aws/docker/library/redis:", "redis:")

    ok, _, stderr = kubectl_cmd(
        [
            "apply",
            "-n",
            "argocd",
            "--server-side",
            "--force-conflicts",
            "-f",
            "-",
        ],
        timeout=180,
        input_data=manifest,
    )
    if not ok:
        raise SddcError(f"ArgoCD installation failed: {stderr.strip()}")

    insecure_config = DATA_DIR / "argocd-insecure-config.yml"
    apply_file(insecure_config)
    click.echo("ArgoCD insecure config applied")

    # Restart to pick up config
    rollout_restart("deployment/argocd-server", "argocd")

    click.echo("Waiting for ArgoCD pods...")
    if wait_for_pods_ready("argocd", timeout=180):
        click.echo("ArgoCD deployed")

    ingresses = DATA_DIR / "application-ingresses.yml"
    if ingresses.exists():
        config_dir = _get_config_dir(ctx)
        config = load_cluster_config(config_dir, _get_cluster(ctx))
        apply_stdin(_render_manifest(ingresses, config))
        click.echo("Application ingresses applied")


@k8s.command(name="deploy-ingress")
@click.pass_context
def deploy_ingress(ctx):
    """Deploy the NGINX Ingress Controller.

    Default/lab-current cluster: via the existing ArgoCD Application
    (GitOps-managed - unchanged). A non-default cluster (e.g.
    dap-staging) has no ArgoCD, so install the upstream
    ingress-nginx Helm chart directly - idempotent, LoadBalancer
    Service, IngressClass "nginx" (what DAP's PORTAL_INGRESS_CLASS_NAME
    expects).
    """
    click.echo("--- Deploying NGINX Ingress ---")
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)

    if cl is None:
        config_dir = _get_config_dir(ctx)
        config = load_cluster_config(config_dir, _get_cluster(ctx))
        nginx_manifest = DATA_DIR / "nginx-ingress-controller.yml"
        ok, _, stderr = apply_stdin(_render_manifest(nginx_manifest, config), kubeconfig=kc)
        if ok:
            click.echo("NGINX Ingress Controller deployed (ArgoCD Application)")
        else:
            raise SddcError(f"Failed to deploy NGINX Ingress: {stderr.strip()}")
        return

    repo_add("ingress-nginx", "https://kubernetes.github.io/ingress-nginx")
    repo_update()
    if release_exists("ingress-nginx", "ingress-nginx", kubeconfig=kc):
        click.echo("ingress-nginx already installed")
    else:
        ok, _, stderr = helm_cmd(
            [
                "upgrade",
                "--install",
                "ingress-nginx",
                "ingress-nginx/ingress-nginx",
                "--namespace",
                "ingress-nginx",
                "--create-namespace",
                "--set",
                "controller.service.type=LoadBalancer",
                "--set",
                "controller.ingressClassResource.name=nginx",
            ],
            timeout=420,
            kubeconfig=kc,
        )
        if not ok:
            raise SddcError(f"ingress-nginx Helm install failed: {stderr.strip()}")
    if not wait_for_pods_ready("ingress-nginx", timeout=240, kubeconfig=kc):
        click.echo("WARNING: ingress-nginx pods not all Ready yet")
    click.echo("NGINX Ingress Controller deployed (Helm)")


@k8s.command(name="deploy-portal-proxy")
@click.pass_context
def deploy_portal_proxy(ctx):
    """Deploy the MetalLB-fronted HAProxy PROXY-protocol front for DAP portal.

    \b
    In FQDN mode DAP renders dsp-portal-nginx:443 with `proxy_protocol`
    (chart: ip_mode=false). ingress-nginx cannot prepend PROXY protocol
    to a backend, so dap-portal.sddc.info 502s and install-upgrade.sh
    can't fetch its IAM token. This is a tiny purpose-built TCP front
    (mode tcp, TLS passthrough - portal-nginx still terminates TLS) that
    prepends PROXY v2 (`send-proxy-v2`) to dsp-portal-nginx-tls:443,
    exposed on the reserved MetalLB portal IP. Point
    dap-portal.sddc.info at that IP and DAP gets exactly the
    proxy-protocol contract it expects, without an HAProxy ingress
    controller. Idempotent (kubectl apply); namespace `dapp`.
    """
    cl = _cluster_arg(ctx)
    if cl is None:
        raise SddcError("deploy-portal-proxy is dap-cluster only (never the default/live cluster).")
    kc = _kc(ctx)
    config = load_cluster_config(_get_config_dir(ctx), _get_cluster(ctx))
    portal_ip = (config.get("metallb", {}) or {}).get("portal_ip")
    if not portal_ip:
        raise SddcError("cluster-config metallb.portal_ip is unset - required for the portal proxy LB.")
    ns = "dapp"

    haproxy_cfg = (
        "global\n"
        "  log stdout format raw local0\n"
        "defaults\n"
        "  log global\n"
        "  mode tcp\n"
        "  option tcplog\n"
        "  timeout connect 10s\n"
        "  timeout client 1h\n"
        "  timeout server 1h\n"
        "frontend ft_portal\n"
        "  bind :8443\n"
        "  default_backend bk_portal\n"
        "backend bk_portal\n"
        "  server portal dsp-portal-nginx-tls.dapp.svc.cluster.local:443 send-proxy-v2\n"
    )
    cfg_indented = "\n".join("    " + ln for ln in haproxy_cfg.splitlines())
    manifest = f"""\
apiVersion: v1
kind: ConfigMap
metadata:
  name: dap-portal-haproxy
  namespace: {ns}
data:
  haproxy.cfg: |
{cfg_indented}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: dap-portal-haproxy
  namespace: {ns}
spec:
  replicas: 2
  selector:
    matchLabels: {{app: dap-portal-haproxy}}
  template:
    metadata:
      labels: {{app: dap-portal-haproxy}}
    spec:
      containers:
        - name: haproxy
          image: haproxy:lts-alpine
          ports:
            - {{containerPort: 8443}}
          volumeMounts:
            - {{name: cfg, mountPath: /usr/local/etc/haproxy}}
          readinessProbe:
            tcpSocket: {{port: 8443}}
            initialDelaySeconds: 5
      volumes:
        - name: cfg
          configMap: {{name: dap-portal-haproxy}}
---
apiVersion: v1
kind: Service
metadata:
  name: dap-portal-haproxy
  namespace: {ns}
  annotations:
    metallb.universe.tf/loadBalancerIPs: "{portal_ip}"
spec:
  type: LoadBalancer
  externalTrafficPolicy: Local
  selector: {{app: dap-portal-haproxy}}
  ports:
    - {{name: https, port: 443, targetPort: 8443}}
"""
    ok, _, stderr = apply_stdin(manifest, kubeconfig=kc)
    if not ok:
        raise SddcError(f"Failed to apply dap-portal-haproxy: {stderr.strip()[:300]}")
    rok, _, rerr = kubectl_cmd(
        ["-n", ns, "rollout", "status", "deploy/dap-portal-haproxy", "--timeout=180s"],
        timeout=200,
        kubeconfig=kc,
    )
    if not rok:
        click.echo(f"WARNING: dap-portal-haproxy not Ready yet: {rerr.strip()[:200]}")
    click.echo(f"dap-portal-haproxy deployed - point dap-portal.sddc.info at {portal_ip}")
