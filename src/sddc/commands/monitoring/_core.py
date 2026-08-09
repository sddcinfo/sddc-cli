"""Pure/impure helpers for the monitoring command package (Click-free).

Holds the kube-prometheus-stack service constants, the kube-apiserver
service-proxy query (no dependency on curl/wget inside vendor images),
the idempotent literal/TLS secret writers, the `monitoring` namespace
ensure, and the offline mTLS PKI generator.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from sddc.tools.kubectl import apply_stdin, create_namespace, kubectl_cmd

# kube-prometheus-stack release is named "kube-prometheus-stack" on both
# the lab-current ArgoCD Application and the non-default Helm install, so
# the chart's service names are identical across clusters.
MON_NS = "monitoring"
PROM_SVC = "kube-prometheus-stack-prometheus"
PROM_PORT = 9090
GRAFANA_SVC = "kube-prometheus-stack-grafana"
GRAFANA_PORT = 80
ALERTMANAGER_SVC = "kube-prometheus-stack-alertmanager"
ALERTMANAGER_PORT = 9093
OPERATOR_SVC = "kube-prometheus-stack-operator"

# CRDs that must be Established before any ServiceMonitor/PrometheusRule
# is applied (the readiness gate).
PROM_CRDS = [
    "prometheuses.monitoring.coreos.com",
    "servicemonitors.monitoring.coreos.com",
    "podmonitors.monitoring.coreos.com",
    "prometheusrules.monitoring.coreos.com",
    "alertmanagers.monitoring.coreos.com",
]


def ensure_monitoring_ns(kc=None) -> None:
    """Create the privileged `monitoring` namespace (idempotent).

    node-exporter needs hostNetwork/hostPID/hostPath which violate the
    baseline PSA, so the namespace is labelled privileged - mirrors the
    legacy deploy-monitoring behaviour exactly.
    """
    create_namespace(MON_NS, kubeconfig=kc)
    kubectl_cmd(
        [
            "label",
            "namespace",
            MON_NS,
            "pod-security.kubernetes.io/enforce=privileged",
            "pod-security.kubernetes.io/audit=privileged",
            "pod-security.kubernetes.io/warn=privileged",
            "--overwrite",
        ],
        timeout=15,
        kubeconfig=kc,
    )


def apply_literal_secret(name: str, namespace: str, literals: dict[str, str], kc=None):
    """Idempotently apply an Opaque secret from string literals.

    Uses the established `kubectl create secret … --dry-run=client -o
    yaml | kubectl apply -f -` idiom (create_secret() has no
    --from-literal). Returns (ok, stderr).
    """
    args = ["create", "secret", "generic", name, "-n", namespace]
    for k, v in literals.items():
        args.append(f"--from-literal={k}={v}")
    args += ["--dry-run=client", "-o", "yaml"]
    ok, yaml_out, stderr = kubectl_cmd(args, timeout=15, kubeconfig=kc)
    if not ok:
        return False, stderr
    ok, _, stderr = apply_stdin(yaml_out, timeout=20, kubeconfig=kc)
    return ok, stderr


def apply_tls_secret(name: str, namespace: str, cert: str, key: str, kc=None):
    """Idempotently apply a kubernetes.io/tls secret from PEM strings."""
    with tempfile.TemporaryDirectory() as td:
        cp = Path(td) / "tls.crt"
        kp = Path(td) / "tls.key"
        cp.write_text(cert)
        kp.write_text(key)
        ok, yaml_out, stderr = kubectl_cmd(
            [
                "create",
                "secret",
                "tls",
                name,
                "-n",
                namespace,
                f"--cert={cp}",
                f"--key={kp}",
                "--dry-run=client",
                "-o",
                "yaml",
            ],
            timeout=15,
            kubeconfig=kc,
        )
    if not ok:
        return False, stderr
    ok, _, stderr = apply_stdin(yaml_out, timeout=20, kubeconfig=kc)
    return ok, stderr


def apply_secret_from_pems(name: str, namespace: str, pems: dict[str, str], kc=None):
    """Idempotently apply an Opaque secret whose values are PEM blobs.

    Used for the etcd client cert/ca and the nginx client-auth CA
    bundle. Files (not literals) so multi-line PEMs survive intact.
    """
    with tempfile.TemporaryDirectory() as td:
        args = ["create", "secret", "generic", name, "-n", namespace]
        for fname, blob in pems.items():
            p = Path(td) / fname
            p.write_text(blob)
            args.append(f"--from-file={fname}={p}")
        args += ["--dry-run=client", "-o", "yaml"]
        ok, yaml_out, stderr = kubectl_cmd(args, timeout=15, kubeconfig=kc)
    if not ok:
        return False, stderr
    ok, _, stderr = apply_stdin(yaml_out, timeout=20, kubeconfig=kc)
    return ok, stderr


def proxy_get(service: str, port: int, subpath: str, kc=None, timeout: int = 30):
    """GET <subpath> on an in-cluster service via the kube-apiserver proxy.

    `kubectl get --raw /api/v1/namespaces/<ns>/services/<svc>:<port>/proxy/<subpath>`
    - kubectl authenticates to the apiserver for us, so this needs no
    curl/wget in the target image and no LB/DNS. Returns (ok, parsed,
    raw): parsed is JSON when decodable else None.
    """
    raw_path = f"/api/v1/namespaces/{MON_NS}/services/{service}:{port}/proxy/{subpath.lstrip('/')}"
    ok, out, err = kubectl_cmd(["get", "--raw", raw_path], timeout=timeout, kubeconfig=kc)
    if not ok:
        return False, None, err
    try:
        return True, json.loads(out), out
    except json.JSONDecodeError:
        return True, None, out


def gen_mtls_pki(server_san: str):
    """Generate an offline mTLS CA + server + client keypair via openssl.

    Returns a dict of PEM strings:
    {ca_crt, ca_key, server_crt, server_key, client_crt, client_key}.
    Self-contained (no cluster needed) so it runs on the operator
    workstation and the PEMs are persisted into the age store.
    """
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)

        def run(args):
            r = subprocess.run(args, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f"openssl {' '.join(args[1:])} failed: {r.stderr.strip()}")

        # CA
        run(["openssl", "genrsa", "-out", str(d / "ca.key"), "4096"])
        run(
            [
                "openssl",
                "req",
                "-x509",
                "-new",
                "-nodes",
                "-key",
                str(d / "ca.key"),
                "-sha256",
                "-days",
                "3650",
                "-out",
                str(d / "ca.crt"),
                "-subj",
                "/CN=sddc-observability-mtls-ca",
            ]
        )

        def leaf(name: str, cn: str, san: str | None):
            run(["openssl", "genrsa", "-out", str(d / f"{name}.key"), "2048"])
            req = [
                "openssl",
                "req",
                "-new",
                "-key",
                str(d / f"{name}.key"),
                "-out",
                str(d / f"{name}.csr"),
                "-subj",
                f"/CN={cn}",
            ]
            run(req)
            ext = d / f"{name}.ext"
            if san:
                ext.write_text(f"subjectAltName=DNS:{san}\n")
            else:
                ext.write_text("extendedKeyUsage=clientAuth\n")
            run(
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-in",
                    str(d / f"{name}.csr"),
                    "-CA",
                    str(d / "ca.crt"),
                    "-CAkey",
                    str(d / "ca.key"),
                    "-CAcreateserial",
                    "-out",
                    str(d / f"{name}.crt"),
                    "-days",
                    "825",
                    "-sha256",
                    "-extfile",
                    str(ext),
                ]
            )

        leaf("server", server_san, server_san)
        leaf("client", "sddc-grafana-client", None)

        return {
            "ca_crt": (d / "ca.crt").read_text(),
            "ca_key": (d / "ca.key").read_text(),
            "server_crt": (d / "server.crt").read_text(),
            "server_key": (d / "server.key").read_text(),
            "client_crt": (d / "client.crt").read_text(),
            "client_key": (d / "client.key").read_text(),
        }
